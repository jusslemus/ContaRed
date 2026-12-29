import hashlib
import json
import re
import shutil
import unicodedata
from zipfile import BadZipFile
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4
from xml.etree.ElementTree import ParseError
from xml.sax.saxutils import escape

from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.http import FileResponse, HttpResponse
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from reportlab.lib.pagesizes import letter
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.platypus import Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from contared_api import cheque_custody
from contared_api.banking import CUENTAS_GT_CONFIRMADAS, CUENTAS_SV_CONFIRMADAS, scope_from_request
from contared_api.imports import (
    MAX_COLUMNS, MAX_DATA_ROWS, _normalize_xls, _normalized_header,
    parse_decimal, recognize_workbook, validate_workbook,
)
from contared_api.reconciliation import Movement, propose_reconciliation, suggest_same_day_groups
from contared_api.session_access import DatabaseUnavailable
from contared_api.reconciliation_findings import build_findings, review_finding
from contared_api.movement_rules import cheque_reference, is_bank_cheque, is_internal_transfer, is_transfer_exception, reference as _reference_key, reversal_references, same_cash_scope


def _storage_root():
    return Path(getattr(settings, "DIRECT_RECONCILIATION_STORAGE_DIR", settings.BASE_DIR / "private_storage" / "direct_reconciliation"))


def _json_default(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    previous = path.read_bytes() if path.exists() else None
    temporary.write_text(json.dumps(value, ensure_ascii=False, default=_json_default), encoding="utf-8")
    temporary.replace(path)
    from contared_api.job_storage import persist_for_file
    try:
        persist_for_file(path)
    except Exception:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            temporary.write_bytes(previous)
            temporary.replace(path)
        raise


def _read_json(path):
    if not path.exists():
        raise NotFound("El trabajo de conciliación no existe.")
    return json.loads(path.read_text(encoding="utf-8"))


def _access(request):
    return scope_from_request(request)


def _writer_access(request):
    scope = _access(request)
    if scope["role"] not in ("administrador", "auxiliar"):
        raise PermissionDenied("Esta operación requiere el rol administrador o auxiliar.", code="writer_required")
    return scope


def _safe_scope_path(scope):
    root = _storage_root()
    return root / scope["country_code"] / scope["company_id"] / scope["user_id"]


def _scope_jobs_path(scope):
    return _storage_root() / scope["country_code"] / scope["company_id"]


def _job_path(scope, job_id, *, restore_remote=True):
    root = _scope_jobs_path(scope)
    for metadata in root.glob(f"*/{job_id}/metadata.json"):
        try:
            job = json.loads(metadata.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if (
            job.get("empresa_id") == scope["company_id"]
            and job.get("pais_codigo") == scope["country_code"]
        ):
            return metadata.parent
    destination = _safe_scope_path(scope) / str(job_id)
    from contared_api.job_storage import restore
    if restore_remote:
        restore(scope, job_id, destination)
    return destination


def _parse_decimal(value):
    if value is None:
        return None
    try:
        number = Decimal(str(value).replace(",", "").replace(" ", "").strip())
        return number if number.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _apply_closure_resolution(result, *, method, confirmed_balance, reason, scope, resolved_at):
    summary = result.get("resumen")
    if not isinstance(summary, dict):
        raise ValidationError({"cierre": "El análisis no tiene un resumen disponible para resolver el cierre bancario."})
    confirmed = _parse_decimal(confirmed_balance)
    detected = _parse_decimal(
        summary.get("saldo_final_banco_detectado", summary.get("saldo_final_banco"))
    )
    if confirmed is None or detected is None:
        raise ValidationError({"saldo_confirmado": "El saldo confirmado debe ser un importe numérico y debe existir un saldo detectado."})
    ledger = _parse_decimal(summary.get("saldo_final_contabilidad"))
    if ledger is None:
        raise ValidationError({"cierre": "No se puede recalcular el cierre sin saldo final de Contabilidad."})
    original_difference = (confirmed - ledger).quantize(Decimal("0.01"))
    source = summary.get("saldo_final_banco_fuente")
    if not isinstance(source, dict):
        source = (
            result.get("banco", {})
            .get("reconocimiento", {})
            .get("contexto", {})
            .get("saldo_final_observado_evidencia")
        )
    resolution = {
        "estado": "resuelto",
        "tipo": method,
        "saldo_detectado": str(detected),
        "saldo_confirmado": str(confirmed),
        "origen": source or {},
        "motivo": reason or None,
        "usuario_id": scope["user_id"],
        "usuario_nombre": scope.get("user_name"),
        "resuelto_en": resolved_at,
    }
    summary["saldo_final_banco_detectado"] = str(detected)
    summary["saldo_final_banco_fuente"] = source or {}
    summary["saldo_final_banco"] = str(confirmed)
    summary["diferencia_original"] = str(original_difference)
    summary["cierre_bancario"] = resolution
    summary["cobertura_periodo_bancario"] = "verificada"
    for diagnostic in result.get("diagnosticos", []):
        if diagnostic.get("codigo") == "cobertura_bancaria_incierta":
            diagnostic["estado"] = "resuelto"
            diagnostic["resuelto"] = True
            diagnostic["resolucion"] = resolution
    _difference_explanation(result)
    return resolution


def _account_digits(value):
    return re.sub(r"\D", "", str(value or ""))


def _bank_key(value):
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    text = "".join(character for character in text if not unicodedata.combining(character))
    normalized = re.sub(r"[^a-z0-9]", "", text)
    if "bac" in normalized or "americacentral" in normalized:
        return "bac"
    return normalized


def _is_cuscatlan_account(account):
    identity = f"{account.get('banco', '')} {account.get('alias', '')}".casefold()
    return "cuscat" in identity or "cusca 2509" in identity


def _period_dates(period):
    if isinstance(period, date):
        start = period.replace(day=1)
    else:
        match = re.fullmatch(r"(\d{4})-(\d{2})", str(period or "").strip())
        if not match:
            raise ValidationError({"periodo": "Selecciona un mes y año válidos para conciliar."})
        try:
            start = date(int(match.group(1)), int(match.group(2)), 1)
        except ValueError as exc:
            raise ValidationError({"periodo": "Selecciona un mes y año válidos para conciliar."}) from exc
    end = date(start.year, start.month, monthrange(start.year, start.month)[1])
    previous_end = start - timedelta(days=1)
    previous_start = previous_end.replace(day=1)
    return start, end, previous_start, previous_end


def _resolve_cuscatlan_opening_balance(movements, recognition, period):
    start, end, previous_start, previous_end = _period_dates(period)
    previous_month = [
        movement for movement in movements
        if previous_start.isoformat() <= str(movement.get("fecha") or "") <= previous_end.isoformat()
    ]
    if previous_month:
        latest_date = max(movement["fecha"] for movement in previous_month)
        last_day_movements = sorted(
            (movement for movement in previous_month if movement["fecha"] == latest_date),
            key=lambda item: int(item.get("fila_origen") or 0),
        )
        sequence_verified = True
        for earlier, later in zip(last_day_movements, last_day_movements[1:]):
            earlier_balance = _parse_decimal(earlier.get("saldo_origen"))
            later_balance = _parse_decimal(later.get("saldo_origen"))
            later_amount = _parse_decimal(later.get("monto"))
            if (
                earlier_balance is None or later_balance is None or later_amount is None
                or (earlier_balance + later_amount).quantize(Decimal("0.01"))
                != later_balance.quantize(Decimal("0.01"))
            ):
                sequence_verified = False
                break
        latest = last_day_movements[-1]
        balance = _parse_decimal(latest.get("saldo_origen")) if sequence_verified else None
        if balance is not None:
            source = latest.get("datos_originales") or {}
            return {
                "saldo": str(balance),
                "fecha": latest.get("fecha"),
                "archivo": source.get("archivo"),
                "hoja": source.get("hoja"),
                "fila": latest.get("fila_origen"),
                "metodo": "ultimo_movimiento_mes_anterior",
                "secuencia_verificada": True,
            }, None
        if len(last_day_movements) > 1:
            return None, "No se pudo comprobar la secuencia de movimientos con la misma fecha; revise el orden y el Saldo Real."

    context = recognition.get("contexto") or {}
    if context.get("periodo_declarado") == start.strftime("%Y-%m") and context.get("saldo_inicial") is not None:
        return {
            **(context.get("saldo_inicial_evidencia") or {}),
            "saldo": str(context["saldo_inicial"]),
            "archivo": (context.get("saldo_inicial_evidencia") or {}).get("archivo"),
            "hoja": (context.get("saldo_inicial_evidencia") or {}).get("hoja") or recognition.get("hoja"),
            "metodo": "saldo_inicial_explicito",
            "secuencia_verificada": True,
        }, None
    return None, "Falta el saldo inicial bancario. Descargue el estado con un rango que incluya el último movimiento del mes anterior"


def _account_row(row):
    return {
        "id": row[0],
        "banco_id": row[1],
        "banco": row[2],
        "numero": row[3],
        "alias": row[4],
        "moneda_codigo": row[5],
        "numero_terminacion": row[6],
        "numero_completo_verificado": row[7],
        "incorporacion_provisional": row[8],
    }


def _authorized_account(cursor, scope, account_id):
    cursor.execute(
        """
        SELECT c.id::text,c.banco_id::text,b.nombre,c.numero,c.alias,c.moneda_codigo,
               c.numero_terminacion,c.numero_completo_verificado,c.incorporacion_provisional
        FROM contared.cuentas_bancarias c
        JOIN contared.bancos b ON b.id=c.banco_id
        WHERE c.id=%s AND c.empresa_id=%s AND c.pais_codigo=%s
          AND c.activa IS TRUE AND b.activo IS TRUE
        """,
        [account_id, scope["company_id"], scope["country_code"]],
    )
    row = cursor.fetchone()
    if row is None:
        raise ValidationError({
            "cuenta_id": "La cuenta seleccionada no está activa o no pertenece a la empresa y país autorizados."
        })
    account = _account_row(row)
    if not account["moneda_codigo"]:
        raise ValidationError({"cuenta_id": "La cuenta seleccionada no tiene una moneda configurada."})
    return account


def _authorized_accounts(cursor, scope):
    cursor.execute(
        """
        SELECT c.id::text,c.banco_id::text,b.nombre,c.numero,c.alias,c.moneda_codigo,
               c.numero_terminacion,c.numero_completo_verificado,c.incorporacion_provisional
        FROM contared.cuentas_bancarias c
        JOIN contared.bancos b ON b.id=c.banco_id
        WHERE c.empresa_id=%s AND c.pais_codigo=%s
          AND c.activa IS TRUE AND b.activo IS TRUE
        """,
        [scope["company_id"], scope["country_code"]],
    )
    return [_account_row(row) for row in cursor.fetchall()]


def _authorized_accounts_for_scope(scope):
    try:
        with connection.cursor() as cursor:
            return _authorized_accounts(cursor, scope)
    except DatabaseError as exc:
        raise DatabaseUnavailable() from exc


def _document_contexts(result, origin):
    contexts = []
    for document in result.get("archivos", []):
        recognition = document.get("reconocimiento") or {}
        if recognition.get("origen_sugerido") == origin:
            context = recognition.get("contexto") or {}
            if isinstance(context, dict):
                contexts.append(context)
    section = result.get("banco" if origin == "banco" else "libros") or {}
    recognition = section.get("reconocimiento") or {}
    section_context = recognition.get("contexto") or {}
    if isinstance(section_context, dict) and section_context not in contexts:
        contexts.append(section_context)
    return contexts


def _validate_account_result(account, available_accounts, result, country_code):
    diagnostics = []
    suggestion = None
    expected_bank = _bank_key(account.get("banco"))
    expected_currency = str(account.get("moneda_codigo") or "").strip().upper()
    selected_number = _account_digits(account.get("numero"))
    selected_ending = _account_digits(account.get("numero_terminacion")) or (
        selected_number if len(selected_number) == 4 else selected_number[-4:]
    )
    bank_contexts = _document_contexts(result, "banco")
    ledger_contexts = _document_contexts(result, "libros")
    bank_identities = []

    def report(code, message):
        item = {"codigo": code, "mensaje": message}
        if item not in diagnostics:
            diagnostics.append(item)

    for context in bank_contexts:
        detected_bank = _bank_key(context.get("banco"))
        detected_currency = str(context.get("moneda_codigo") or context.get("moneda") or "").strip().upper()
        if detected_bank and expected_bank and detected_bank != expected_bank:
            report("cuenta_banco_incompatible", "El banco identificado en el estado no coincide con la cuenta seleccionada.")
        if detected_currency and expected_currency and detected_currency != expected_currency:
            report("cuenta_moneda_incompatible", "La moneda identificada en el estado no coincide con la cuenta seleccionada.")

        full_number = _account_digits(
            context.get("cuenta_bancaria") or context.get("numero_cuenta") or context.get("cuenta")
        )
        ending = _account_digits(context.get("terminacion"))
        if full_number:
            if len(full_number) > 4:
                bank_identities.append((detected_bank or expected_bank, detected_currency or expected_currency, full_number))
            exact = selected_number == full_number
            suffix_match = (
                country_code == "SV"
                and len(selected_ending) == 4
                and full_number.endswith(selected_ending)
            )
            matching_accounts = [
                candidate for candidate in available_accounts
                if _bank_key(candidate.get("banco")) == (detected_bank or expected_bank)
                and str(candidate.get("moneda_codigo") or "").strip().upper() == (detected_currency or expected_currency)
                and (
                    _account_digits(candidate.get("numero")) == full_number
                    or (
                        country_code == "SV"
                        and len(_account_digits(candidate.get("numero_terminacion")) or _account_digits(candidate.get("numero"))) == 4
                        and full_number.endswith(_account_digits(candidate.get("numero_terminacion")) or _account_digits(candidate.get("numero")))
                    )
                )
            ]
            if not (exact or suffix_match) or not matching_accounts or account["id"] not in {item["id"] for item in matching_accounts}:
                report("cuenta_numero_incompatible", "El número completo del documento no coincide con la cuenta seleccionada.")
            elif suffix_match and selected_number != full_number and len(matching_accounts) == 1:
                suggestion = {
                    "numero_completo": full_number,
                    "terminacion": selected_ending,
                    "cuenta_id": account["id"],
                    "requiere_confirmacion": True,
                }
            elif len(matching_accounts) != 1:
                report("cuenta_coincidencia_ambigua", "El número del documento coincide con más de una cuenta del mismo banco y moneda. Selecciona o vincula una cuenta única.")
        elif ending:
            if country_code != "SV":
                report("cuenta_numero_incompatible", "El documento solo proporciona una terminación y no se puede validar con seguridad para este país.")
                continue
            if not detected_bank or not detected_currency:
                report("cuenta_datos_insuficientes", "Para validar una terminación de cuenta se requieren banco y moneda identificados en el documento.")
                continue
            bank_identities.append((detected_bank, detected_currency, ending[-4:]))
            matching_accounts = [
                candidate for candidate in available_accounts
                if _bank_key(candidate.get("banco")) == detected_bank
                and str(candidate.get("moneda_codigo") or "").strip().upper() == detected_currency
                and (_account_digits(candidate.get("numero_terminacion")) or _account_digits(candidate.get("numero"))).endswith(ending[-4:])
            ]
            if len(matching_accounts) != 1 or matching_accounts[0]["id"] != account["id"]:
                report("cuenta_coincidencia_ambigua", "La terminación no identifica de forma única la cuenta seleccionada para ese banco y moneda.")

    for context in ledger_contexts:
        ledger_bank = _bank_key(context.get("banco"))
        detected_currency = str(context.get("moneda_codigo") or context.get("moneda") or "").strip().upper()
        if detected_currency and expected_currency and detected_currency != expected_currency:
            report("cuenta_moneda_incompatible", "La moneda identificada en el mayor no coincide con la cuenta seleccionada.")
        full_number = _account_digits(
            context.get("cuenta_bancaria") or context.get("numero_cuenta") or context.get("cuenta")
        )
        ending = _account_digits(context.get("terminacion"))
        if full_number:
            exact = selected_number == full_number
            suffix_match = country_code == "SV" and len(selected_ending) == 4 and full_number.endswith(selected_ending)
            matching_accounts = [
                candidate for candidate in available_accounts
                if _bank_key(candidate.get("banco")) == (ledger_bank or expected_bank)
                and str(candidate.get("moneda_codigo") or "").strip().upper() == (detected_currency or expected_currency)
                and (
                    _account_digits(candidate.get("numero")) == full_number
                    or (
                        country_code == "SV"
                        and len(_account_digits(candidate.get("numero_terminacion")) or _account_digits(candidate.get("numero"))) == 4
                        and full_number.endswith(_account_digits(candidate.get("numero_terminacion")) or _account_digits(candidate.get("numero")))
                    )
                )
            ]
            if not (exact or suffix_match) or not matching_accounts or account["id"] not in {item["id"] for item in matching_accounts}:
                report("cuenta_numero_incompatible", "El número de cuenta indicado en el mayor contradice la cuenta seleccionada.")
            elif len(matching_accounts) != 1:
                report("cuenta_coincidencia_ambigua", "El número indicado en el mayor coincide con más de una cuenta del mismo banco y moneda.")
        elif ending:
            document_bank = ledger_bank or next((_bank_key(item.get("banco")) for item in bank_contexts if item.get("banco")), "")
            if country_code != "SV" or not document_bank or not detected_currency:
                report("cuenta_datos_insuficientes", "La terminación del mayor requiere banco y moneda verificables antes de vincularse.")
            else:
                matching_accounts = [
                    candidate for candidate in available_accounts
                    if _bank_key(candidate.get("banco")) == document_bank
                    and str(candidate.get("moneda_codigo") or "").strip().upper() == detected_currency
                    and (_account_digits(candidate.get("numero_terminacion")) or _account_digits(candidate.get("numero"))).endswith(ending[-4:])
                ]
                if len(matching_accounts) != 1 or matching_accounts[0]["id"] != account["id"]:
                    report("cuenta_coincidencia_ambigua", "La terminación del mayor no identifica de forma única la cuenta seleccionada.")

    has_multiple_accounts = any(
        left[0] != right[0]
        or left[1] != right[1]
        or (
            left[2] != right[2]
            and not (
                len(left[2]) == 4 and right[2].endswith(left[2])
                or len(right[2]) == 4 and left[2].endswith(right[2])
            )
        )
        for index, left in enumerate(bank_identities)
        for right in bank_identities[index + 1:]
    )
    if has_multiple_accounts:
        report("documentos_cuentas_multiples", "Los estados bancarios recibidos identifican más de una cuenta; no se mezclarán en este análisis.")
    return diagnostics, suggestion


def _movement_reference(movement):
    for key in ("referencia", "numero_transaccion", "numero_cheque"):
        value = movement.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return None


def _movement_references(movement):
    references = set()
    primary = _movement_reference(movement)
    if primary:
        references.add(primary)
    original = movement.get("datos_originales")
    if isinstance(original, dict):
        for key, value in original.items():
            normalized = _normalized_text(key)
            if value not in (None, "") and (
                "referencia" in normalized
                or "numero de origen" in normalized
                or "numero de pago" in normalized
            ):
                references.add(str(value).strip())
    return references


def _normalized_text(value):
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(character for character in text if not unicodedata.combining(character))


def _has_explicit_cancellation(movement):
    descriptions = [movement.get("descripcion"), movement.get("codigo_tt")]
    original = movement.get("datos_originales")
    if isinstance(original, dict):
        descriptions.extend(
            value for key, value in original.items()
            if any(word in _normalized_text(key) for word in ("descripcion", "transaccion", "tipo"))
        )
    return any(
        re.search(r"\b(cancel\w*|anul\w*|revers\w*|extorn\w*|void|reversal)\b", _normalized_text(value))
        and not re.search(r"\b(?:no|sin)\s+(?:anul\w*|cancel\w*|revers\w*)\b", _normalized_text(value))
        for value in descriptions
        if value not in (None, "")
    )


def _pending_reversal_groups(items):
    candidates = []
    for left_index, left in enumerate(items):
        left_movement = left.get("movimiento", {})
        left_amount = _parse_decimal(left_movement.get("monto"))
        left_references = reversal_references(left_movement)
        if left_amount is None or left_amount == 0 or not left_references:
            continue
        for right_index in range(left_index + 1, len(items)):
            right = items[right_index]
            right_movement = right.get("movimiento", {})
            right_amount = _parse_decimal(right_movement.get("monto"))
            if right_amount != -left_amount:
                continue
            if not same_cash_scope(left_movement, right_movement):
                continue
            shared_references = left_references & reversal_references(right_movement)
            cancellation_pair = (
                _has_explicit_cancellation(left_movement)
                != _has_explicit_cancellation(right_movement)
            )
            cancelled = left_movement if _has_explicit_cancellation(left_movement) else right_movement
            issued = right_movement if cancelled is left_movement else left_movement
            cancelled_date, issued_date = str(cancelled.get("fecha") or ""), str(issued.get("fecha") or "")
            try:
                cancelled_day, issued_day = date.fromisoformat(cancelled_date), date.fromisoformat(issued_date)
                valid_dates = cancelled_date[:7] == issued_date[:7] and cancelled_day >= issued_day
            except ValueError:
                valid_dates = False
            if shared_references and cancellation_pair and valid_dates:
                candidates.append((left_index, right_index, sorted(shared_references)[0]))

    partners = {}
    for left_index, right_index, reference in candidates:
        partners.setdefault(left_index, []).append((right_index, reference))
        partners.setdefault(right_index, []).append((left_index, reference))

    groups = []
    grouped_indexes = set()
    for left_index, right_index, reference in candidates:
        if (
            left_index in grouped_indexes
            or right_index in grouped_indexes
            or len(partners.get(left_index, [])) != 1
            or len(partners.get(right_index, [])) != 1
        ):
            continue
        left, right = items[left_index], items[right_index]
        left_movement, right_movement = left["movimiento"], right["movimiento"]
        pair = [left, right]
        pair.sort(key=lambda item: (
            str(item.get("fecha") or ""),
            int(item.get("evidencia", {}).get("fila") or item.get("movimiento", {}).get("fila_origen") or 0),
        ))
        group_id = f"reversion:{reference}:{left.get('id')}:{right.get('id')}"
        groups.append({
            "id": group_id,
            "referencia": reference,
            "neto": "0.00",
            "fecha": min(str(left_movement.get("fecha") or ""), str(right_movement.get("fecha") or "")),
            "movimientos": pair,
            "motivo": "Cancelación identificada por referencia de pago, importe opuesto y descripción explícita.",
        })
        left["grupo_reversion_id"] = group_id
        right["grupo_reversion_id"] = group_id
        grouped_indexes.update((left_index, right_index))

    ambiguous_adjacency = {}
    ambiguous_references = {}
    for left_index, right_index, reference in candidates:
        if left_index in grouped_indexes and right_index in grouped_indexes:
            continue
        ambiguous_adjacency.setdefault(left_index, set()).add(right_index)
        ambiguous_adjacency.setdefault(right_index, set()).add(left_index)
        ambiguous_references.setdefault(left_index, set()).add(reference)
        ambiguous_references.setdefault(right_index, set()).add(reference)
    ambiguous = []
    visited = set()
    for start_index in sorted(ambiguous_adjacency):
        if start_index in visited:
            continue
        component = set()
        stack = [start_index]
        while stack:
            index = stack.pop()
            if index in visited:
                continue
            visited.add(index)
            component.add(index)
            stack.extend(ambiguous_adjacency.get(index, set()) - visited)
        references = sorted({
            reference
            for index in component
            for reference in ambiguous_references.get(index, set())
        })
        ambiguous.append({
            "id": f"reversion_pendiente:{':'.join(references)}:{':'.join(str(items[index].get('id')) for index in sorted(component))}",
            "referencia": ", ".join(references),
            "movimientos": [items[index] for index in sorted(component)],
            "motivo": "Hay varias contrapartes posibles para esta referencia; requiere revisión.",
        })
    return groups, ambiguous, grouped_indexes


def _pending_date_groups(items, grouped_indexes):
    dates = {}
    for index, item in enumerate(items):
        movement = item.get("movimiento", {})
        day = str(movement.get("fecha") or "Sin fecha")
        group = dates.setdefault(day, {
            "fecha": day,
            "neto": Decimal("0.00"),
            "cantidad": 0,
            "cantidad_reversiones": 0,
            "movimientos": [],
        })
        amount = _parse_decimal(item.get("importe_con_signo"))
        if amount is not None:
            group["neto"] += amount
        if index not in grouped_indexes:
            group["cantidad"] += 1
            group["movimientos"].append(item)
        else:
            group["cantidad_reversiones"] += 1
    return [
        {
            **group,
            "neto": str(group["neto"].quantize(Decimal("0.01"))),
        }
        for _, group in sorted(dates.items())
    ]


def _dashboard_sections(result):
    bank_movements = result.get("movimientos_banco", [])
    book_movements = result.get("movimientos_libros", [])
    def evidence_of(movement):
        origin = movement.get("datos_originales", {}) if isinstance(movement.get("datos_originales"), dict) else {}
        return {
            "archivo": origin.get("archivo"),
            "hoja": origin.get("hoja"),
            "fila": movement.get("fila_origen"),
            "valor_original": movement.get("datos_originales"),
        }

    neutral = {"banco": set(), "contabilidad": set()}
    reversals = {}
    reversal_reviews = {}
    for side, prefix, movements in (("banco", "bank", bank_movements), ("contabilidad", "books", book_movements)):
        items = [{"id": f"{prefix}:{index}", "movimiento": movement, "fecha": movement.get("fecha"),
                  "evidencia": evidence_of(movement)} for index, movement in enumerate(movements)]
        groups, reviews, indexes = _pending_reversal_groups(items)
        neutral[side] = indexes
        reversals[side] = groups
        reversal_reviews[side] = reviews

    def alternatives(movement):
        values = set()
        primary = _movement_reference(movement)
        if primary:
            values.add(primary)
        original = movement.get("datos_originales")
        if isinstance(original, dict):
            for key, value in original.items():
                if value not in (None, "") and (
                    str(key).strip().casefold().startswith("referencia")
                    or str(key).strip().casefold() in ("no. doc.", "numero de documento", "numero_transaccion")
                ):
                    values.add(str(value).strip())
        return {_reference_key(value) for value in values if _reference_key(value)}

    bank_alts = [alternatives(movement) for movement in bank_movements]
    book_alts = [alternatives(movement) for movement in book_movements]
    canonical = {}
    for book_index, book_values in enumerate(book_alts):
        if book_index in neutral["contabilidad"]:
            continue
        book_amount = _parse_decimal(book_movements[book_index].get("monto"))
        candidate_refs = set()
        candidate_banks = []
        for shared in book_values:
            matched = []
            for bank_index, bank_values in enumerate(bank_alts):
                if bank_index in neutral["banco"]:
                    continue
                bank_amount = _parse_decimal(bank_movements[bank_index].get("monto"))
                if shared in bank_values and bank_amount is not None and bank_amount == book_amount:
                    matched.append(bank_index)
            if len(matched) == 1:
                candidate_refs.add(shared)
                candidate_banks.append(matched[0])
        if len(candidate_refs) == 1 and len(candidate_banks) == 1:
            bank_index = candidate_banks[0]
            shared = next(iter(candidate_refs))
            if ("bank", bank_index) in canonical or ("books", book_index) in canonical:
                continue
            canonical[("bank", bank_index)] = f"ALT:{shared}"
            canonical[("books", book_index)] = f"ALT:{shared}"

    # A shared reference also identifies a split entry, even when no individual
    # line equals the total. Exact grouping is validated by the engine below.
    for book_index, book_values in enumerate(book_alts):
        if book_index in neutral["contabilidad"] or ("books", book_index) in canonical:
            continue
        shared = {value for value in book_values for index, bank_values in enumerate(bank_alts)
                  if index not in neutral["banco"] and value in bank_values}
        if len(shared) != 1:
            continue
        token = f"ALT:{next(iter(shared))}"
        bank_indexes = [index for index, values in enumerate(bank_alts)
                        if index not in neutral["banco"] and next(iter(shared)) in values]
        if any(canonical.get(("bank", index), token) != token for index in bank_indexes):
            continue
        canonical[("books", book_index)] = token
        for index in bank_indexes:
            canonical[("bank", index)] = token

    engine_bank = []
    engine_books = []
    for side, movements, side_name in (("bank", bank_movements, "bank"), ("books", book_movements, "books")):
        target = engine_bank if side == "bank" else engine_books
        for index, movement in enumerate(movements):
            if index in neutral["banco" if side == "bank" else "contabilidad"]:
                continue
            if side == "books" and is_transfer_exception(result, movement):
                continue
            amount = _parse_decimal(movement.get("monto"))
            if amount is None:
                continue
            date_text = movement.get("fecha")
            try:
                transaction_date = date.fromisoformat(str(date_text))
            except (TypeError, ValueError):
                continue
            reference = canonical.get((side_name, index)) or _movement_reference(movement)
            target.append(Movement(
                id=f"{side_name}:{index}",
                account_id="direct",
                side=side_name,
                transaction_date=transaction_date,
                amount=amount,
                reference=reference,
            ))

    proposals = propose_reconciliation(engine_bank, engine_books, max_group_size=12, allow_date_groups=True)
    matches = []
    confirmed_groups = []
    ambiguities = []
    mismatches = []
    claimed_bank = set(neutral["banco"])
    claimed_books = set(neutral["contabilidad"])
    for proposal in proposals:
        bank_ids = proposal.bank_ids
        book_ids = proposal.book_ids
        if proposal.rule in ("reference_amount", "amount_date", "reference_date_group") and len(bank_ids) == len(book_ids) == 1:
            bank_index = int(bank_ids[0].split(":", 1)[1])
            book_index = int(book_ids[0].split(":", 1)[1])
            bank = bank_movements[bank_index]
            book = book_movements[book_index]
            book_number = cheque_reference(book, "contabilidad")
            bank_number = cheque_reference(bank, "banco")
            if is_bank_cheque(bank) and (not book_number or not bank_number or book_number != bank_number):
                ambiguities.append({"criterio": "cheque_numero_distinto", "resultado": "Número de cheque distinto; requiere revisión",
                    "banco_indices": [bank_index], "contabilidad_indices": [book_index],
                    "banco_ids": [f"bank:{bank_index}"], "contabilidad_ids": [f"books:{book_index}"],
                    "banco": [bank], "contabilidad": [book],
                    "explicacion": "Fecha e importe no bastan para confirmar cheques con números distintos."})
                continue
            rule_labels = {
                "reference_amount": "Referencia e importe coincidentes",
                "amount_date": "Fecha e importe coincidentes",
                "reference_date_group": "Agrupación por referencia y fecha",
            }
            bank_amount = _parse_decimal(bank.get("monto"))
            book_amount = _parse_decimal(book.get("monto"))
            difference = (book_amount - bank_amount) if bank_amount is not None and book_amount is not None else None
            matches.append({
                "criterio": rule_labels.get(proposal.rule, proposal.rule),
                "resultado": "Confirmado inequívocamente",
                "referencia": _movement_reference(bank) or _movement_reference(book),
                "referencias_alternativas": sorted(bank_alts[bank_index] | book_alts[book_index]),
                "monto_banco": bank.get("monto"),
                "monto_contabilidad": book.get("monto"),
                "monto": bank.get("monto"),
                "diferencia": str(difference) if difference is not None else "0" if bank_amount == book_amount else None,
                "fecha_banco": bank.get("fecha"),
                "fecha_contabilidad": book.get("fecha"),
                "descripcion_banco": bank.get("descripcion"),
                "descripcion_contabilidad": book.get("descripcion"),
                "descripcion": bank.get("descripcion") or book.get("descripcion"),
                "banco": bank,
                "contabilidad": book,
                "evidencia_banco": evidence_of(bank),
                "evidencia_contabilidad": evidence_of(book),
                "explicacion": proposal.explanation,
                "naturaleza": "traslado_fondos" if is_internal_transfer(book) else None,
            })
            claimed_bank.add(bank_index)
            claimed_books.add(book_index)
        elif proposal.rule in ("reference_date_group", "date_amount_group"):
            bank_indexes = [int(item.split(":", 1)[1]) for item in bank_ids]
            book_indexes = [int(item.split(":", 1)[1]) for item in book_ids]
            group = {"criterio": "Fecha, signo y suma exactas · agrupación única" if proposal.rule == "date_amount_group" else "Referencia, fecha y suma exactas", "explicacion": proposal.explanation,
                "banco_indices": bank_indexes, "contabilidad_indices": book_indexes,
                "banco_ids": list(bank_ids), "contabilidad_ids": list(book_ids),
                "banco": [bank_movements[index] for index in bank_indexes],
                "contabilidad": [book_movements[index] for index in book_indexes],
                "verificado": True}
            if proposal.rule == "date_amount_group" and any(
                is_bank_cheque(movement) or movement.get("numero_cheque") or re.search(r"\b(?:cheques?|chq|chk)\b", str(movement.get("descripcion") or ""), re.I)
                for movement in [*group["banco"], *group["contabilidad"]]
            ):
                group["verificado"] = False
                group["explicacion"] = "Los cheques requieren identificar su número; una suma y una fecha no confirman el cobro."
                ambiguities.append(group)
                continue
            check_numbers = {cheque_reference(bank_movements[index], "banco") for index in bank_indexes if is_bank_cheque(bank_movements[index])}
            if check_numbers and ('' in check_numbers or any(cheque_reference(book_movements[index], "contabilidad") not in check_numbers for index in book_indexes)):
                group["verificado"] = False
                group["explicacion"] = "La suma coincide, pero los números de cheque no son inequívocos; requiere revisión."
                ambiguities.append(group)
                continue
            confirmed_groups.append(group)
            claimed_bank.update(bank_indexes)
            claimed_books.update(book_indexes)
        elif proposal.rule in ("reference_amount", "amount_date", "ambiguous") and (bank_ids or book_ids):
            ambiguities.append({
                "criterio": proposal.rule,
                "resultado": "Ambiguo; requiere revisión",
                "banco_indices": [int(item.split(":", 1)[1]) for item in bank_ids],
                "contabilidad_indices": [int(item.split(":", 1)[1]) for item in book_ids],
                "banco_ids": list(bank_ids),
                "contabilidad_ids": list(book_ids),
                "banco": [bank_movements[int(item.split(":", 1)[1])] for item in bank_ids],
                "contabilidad": [book_movements[int(item.split(":", 1)[1])] for item in book_ids],
                "explicacion": proposal.explanation,
            })
            for item in bank_ids:
                claimed_bank.add(int(item.split(":", 1)[1]))
            for item in book_ids:
                claimed_books.add(int(item.split(":", 1)[1]))
        elif proposal.rule == "reference_amount_mismatch":
            mismatches.append({
                "criterio": proposal.rule,
                "resultado": "Diferencia de importe; no confirmado",
                "banco_indices": [int(item.split(":", 1)[1]) for item in bank_ids],
                "contabilidad_indices": [int(item.split(":", 1)[1]) for item in book_ids],
                "banco_ids": list(bank_ids),
                "contabilidad_ids": list(book_ids),
                "banco": [bank_movements[int(item.split(":", 1)[1])] for item in bank_ids],
                "contabilidad": [book_movements[int(item.split(":", 1)[1])] for item in book_ids],
                "explicacion": proposal.explanation,
            })

    unmatched_bank = [
        {"indice": index, "movimiento_id": f"bank:{index}", "movimiento": movement, "situacion": "Sin contraparte inequívoca en Contabilidad", "evidencia": evidence_of(movement)}
        for index, movement in enumerate(bank_movements) if index not in claimed_bank
    ]
    unmatched_books = [
        {"indice": index, "movimiento_id": f"books:{index}", "movimiento": movement, "situacion": "Sin contraparte inequívoca en Banco", "evidencia": evidence_of(movement)}
        for index, movement in enumerate(book_movements) if index not in claimed_books
    ]

    # Transit only exists on the unreflected Books side; a positive or negative
    # bank movement alone is not sufficient evidence of a deposit in transit.
    book_income_transit = [
        item for item in unmatched_books
        if (_parse_decimal(item["movimiento"].get("monto")) or Decimal("0")) > 0
        and not is_internal_transfer(item["movimiento"])
    ]
    bank_income_pending = [
        item for item in unmatched_bank
        if (_parse_decimal(item["movimiento"].get("monto")) or Decimal("0")) > 0
    ]
    bank_outflows = [
        item for item in unmatched_bank
        if (_parse_decimal(item["movimiento"].get("monto")) or Decimal("0")) < 0
    ]

    result["proceso_conciliacion"] = {
        "version_motor": 2,
        "coincidencias_confirmadas": matches,
        "agrupaciones_confirmadas": confirmed_groups,
        "anulaciones_identificadas": reversals,
        "anulaciones_por_revisar": reversal_reviews,
        "alternativas_ambiguas": ambiguities,
        "diferencias_importe": mismatches,
        "movimientos_sin_contraparte": {"banco": unmatched_bank, "contabilidad": unmatched_books},
        "conteos": {
            "cruces_confirmados": len(matches) + len(confirmed_groups),
            "movimientos_banco_consumidos": len(claimed_bank - neutral["banco"]),
            "movimientos_contabilidad_consumidos": len(claimed_books - neutral["contabilidad"]),
            "anulaciones_banco": len(reversals["banco"]),
            "anulaciones_contabilidad": len(reversals["contabilidad"]),
            "alternativas_ambiguas": len(ambiguities),
            "pendientes_banco": len([item for item in unmatched_bank]),
            "pendientes_contabilidad": len([item for item in unmatched_books]),
        },
    }
    result["depositos"] = {
        "en_transito": book_income_transit,
        "ingresos_bancarios_sin_naturaleza_confirmada": bank_income_pending,
        "salidas_pendientes": bank_outflows,
        "diferencias_importe": mismatches,
        "sin_contraparte": bank_income_pending,
        "casos_investigar": unmatched_books,
    }


def _cutoff_from_recognition(recognition):
    context = recognition.get("contexto", {})
    coverage = context.get("cobertura_declarada") or {}
    end = coverage.get("hasta")
    start = coverage.get("desde")
    period = context.get("periodo_declarado")
    if end:
        return date.fromisoformat(end), period or end[:7]
    if period:
        year, month = (int(part) for part in period.split("-", 1))
        return date(year, month, monthrange(year, month)[1]), period
    return None, None


def _historical_cheques(path):
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        records = []
        declared_period = None
        for sheet in workbook.worksheets:
            for row_number, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                values = [str(value).strip() if value is not None else "" for value in row[:4]]
                text = " ".join(values).upper()
                cutoff_match = re.search(r"\bAL\s+(\d{1,2})/(\d{1,2})/(\d{4})\b", text)
                if cutoff_match:
                    cutoff = date(*(int(value) for value in (cutoff_match[3], cutoff_match[2], cutoff_match[1])))
                    declared_period = cutoff.strftime("%Y-%m")
                elif re.search(r"CHEQUES.*CIRCULA|MES DE ", text):
                    for year in range(2020, 2031):
                        for month_name, month in (
                            ("ENERO", 1), ("FEBRERO", 2), ("MARZO", 3), ("ABRIL", 4),
                            ("MAYO", 5), ("JUNIO", 6), ("JULIO", 7), ("AGOSTO", 8),
                            ("SEPTIEMBRE", 9), ("OCTUBRE", 10), ("NOVIEMBRE", 11), ("DICIEMBRE", 12),
                        ):
                            if month_name in text and str(year) in text:
                                declared_period = f"{year}-{month:02d}"
                                break
            headers_row = None
            column_indexes = None
            for row_number, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                normalized = [_normalized_text(value).strip().upper() if value is not None else "" for value in row]
                date_index = next((i for i, value in enumerate(normalized) if value == "FECHA"), None)
                document_index = next((
                    i for i, value in enumerate(normalized)
                    if value in {"NO. DOC.", "NO. DOC", "NO. REFERENCIA", "REFERENCIA", "NUMERO DE DOCUMENTO", "CHEQUE"}
                ), None)
                amount_index = next((i for i, value in enumerate(normalized) if value in {"MONTO", "MONTO Q", "IMPORTE", "IMPORTE Q"}), None)
                if date_index is not None and document_index is not None and amount_index is not None:
                    headers_row = row_number
                    description_index = next((i for i, value in enumerate(normalized) if value == "DESCRIPCION"), 1)
                    column_indexes = (date_index, document_index, amount_index, description_index)
                    break
            if headers_row is None:
                continue
            date_index, document_index, amount_index, description_index = column_indexes
            for row_number, row in enumerate(
                sheet.iter_rows(min_row=headers_row + 1, max_row=sheet.max_row, values_only=True),
                start=headers_row + 1,
            ):
                if all(value is None for value in row):
                    continue
                if any(
                    str(value).strip().upper().startswith(("TOTAL", "TTAL"))
                    for value in row if value is not None
                ):
                    continue
                description = row[description_index] if len(row) > description_index else None
                document = str(row[document_index]).strip() if row[document_index] is not None else ""
                amount = _parse_decimal(row[amount_index])
                if amount is None:
                    raise ValueError(f"Fila {row_number}: el monto del cheque no es numérico.")
                records.append({
                    "fecha": str(row[date_index]).strip() if row[date_index] is not None else None,
                    "descripcion": description,
                    "numero_documento": document,
                    "numero_cero": document in ("", "0"),
                    "monto": str(-abs(amount)),
                    "hoja": sheet.title,
                    "fila": row_number,
                    "valor_original": list(row),
                    "archivo": path.name,
                })
        return {"periodo_corte": declared_period, "registros": records}
    finally:
        workbook.close()


def _analyze_files(job_dir, country_code, period=None, reading_overrides=None):
    result = {
        "archivos": [],
        "banco": None,
        "libros": None,
        "cheques": [],
        "diagnosticos": [],
        "movimientos_banco": [],
        "movimientos_libros": [],
    }
    period_hint = None
    cutoff_hint = None
    requested_period = None
    if period not in (None, ""):
        requested_period, _, _, _ = _period_dates(period)
    for source in sorted(job_dir.glob("originales/*")):
        path = Path(source)
        normalized_path = None
        synthetic_header = False
        is_cheque_file = "cheque" in source.name.casefold()
        try:
            if path.suffix.lower() == ".xls":
                normalized_dir = job_dir / "normalizados"
                normalized_dir.mkdir(parents=True, exist_ok=True)
                normalized_path = normalized_dir / f"{path.stem}.xlsx"
                synthetic_header = _normalize_xls(path, normalized_path)
                path = normalized_path
            recognition = recognize_workbook(path)
        except (BadZipFile, InvalidFileException, OSError, ParseError, ValueError, KeyError, IndexError, ValidationError) as exc:
            if not is_cheque_file:
                raise
            reason = (
                "; ".join(str(value) for value in exc.detail.values())
                if isinstance(exc, ValidationError) and isinstance(exc.detail, dict)
                else str(exc).strip()
            ) or exc.__class__.__name__
            result["diagnosticos"].append({
                "archivo": source.name,
                "codigo": "error_importacion_cheques",
                "mensaje": f"No se pudo leer el archivo de cheques: {reason}",
            })
            result["archivos"].append({
                "nombre": source.name,
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "tamano_bytes": source.stat().st_size,
                "reconocimiento": {"reconocido": False, "motivo": reason},
            })
            continue
        if synthetic_header:
            recognition["encabezado_sintetico"] = True
        reading_override = (reading_overrides or {}).get(source.name)
        if reading_override:
            # Only server-validated proposals reach this internal hook. Originals stay intact.
            recognition = {**recognition, **{key: reading_override[key] for key in ("hoja", "fila_encabezados", "mapping", "date_format", "origen_sugerido") if key in reading_override},
                           "reconocido": True, "ajuste_lectura_ia": reading_override, "archivo_original": source.name}
        original_name = str(source.name).upper()
        recognition_context = recognition.setdefault("contexto", {})
        if "PROMERICA" in original_name:
            recognition_context["banco"] = recognition_context.get("banco") or "Promerica"
            recognition_context["pais_codigo"] = "SV"
            recognition_context["moneda_codigo"] = "USD"
            if not recognition_context.get("terminacion"):
                recognition_context["terminacion"] = "0049"
        elif "BAC 386" in original_name:
            recognition_context["banco"] = recognition_context.get("banco") or "BAC"
            recognition_context["pais_codigo"] = "SV"
            recognition_context["moneda_codigo"] = "USD"
            if not recognition_context.get("terminacion"):
                recognition_context["terminacion"] = "0386"
        elif recognition.get("perfil_sugerido") == "banco_cuscatlan_movimientos":
            account_digits = re.sub(r"\D", "", re.sub(r"\(\d+\)", "", source.stem))
            recognition_context.update({
                "banco": "Banco Cuscatlán",
                "pais_codigo": "SV",
                "moneda_codigo": recognition_context.get("moneda_codigo") or "USD",
            })
            if account_digits:
                recognition_context["cuenta_bancaria"] = account_digits
                recognition_context["terminacion"] = account_digits[-4:]
        recognition_origin = recognition.get("origen_sugerido") if recognition.get("reconocido") else None
        document_key = {"banco": "banco", "libros": "libros"}.get(recognition_origin)
        if document_key and result.get(document_key) is not None:
            previous_name = result[document_key]["nombre"]
            kind = "mayor contable" if document_key == "libros" else "estado bancario"
            raise ValidationError({"files": (
                f"Se detectó más de un {kind}: {previous_name} y {source.name}. "
                "Cada conciliación debe contener un estado bancario y un mayor contable de la misma cuenta. "
                "Conciliá las cuentas por separado; no se combinaron sus saldos."
            )})
        evidence = {
            "nombre": source.name,
            "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "tamano_bytes": path.stat().st_size,
            "reconocimiento": recognition,
        }
        if recognition_origin == "banco":
            recognition_period = recognition.get("contexto", {}).get("periodo_declarado")
            period_hint = (
                requested_period.strftime("%Y-%m")
                if requested_period else recognition_period or period_hint
            )
            cutoff_hint, _ = _cutoff_from_recognition(recognition)
            validation_period = cutoff_hint.replace(day=1) if cutoff_hint else None
            validation_cutoff = cutoff_hint
            if (
                requested_period
                and recognition.get("perfil_sugerido") == "banco_cuscatlan_movimientos"
            ):
                selected_start, selected_end, previous_start, _ = _period_dates(requested_period)
                validation_period = previous_start
                validation_cutoff = selected_end
            validated = validate_workbook(
                path,
                sheet_name=recognition["hoja"],
                header_row=recognition["fila_encabezados"],
                mapping=recognition["mapping"],
                date_format=recognition.get("date_format"),
                origin="banco",
                period=validation_period,
                cutoff=validation_cutoff,
                confirm_date_proposals=False,
            )
            if validated.propuestas_normalizacion_fecha:
                # Reapply only proposals produced and verified by the existing
                # Banco Industrial date-normalization profile.
                verified_profile = (
                    recognition.get("perfil_sugerido") == "banco_extracto_debe_haber"
                    and recognition.get("contexto", {}).get("pais_codigo") == "GT"
                )
                if verified_profile:
                    validated = validate_workbook(
                        path,
                        sheet_name=recognition["hoja"],
                        header_row=recognition["fila_encabezados"],
                        mapping=recognition["mapping"],
                        date_format=recognition.get("date_format"),
                        origin="banco",
                        period=validation_period,
                        cutoff=validation_cutoff,
                        confirm_date_proposals=True,
                    )
                else:
                    result["diagnosticos"].append({
                        "codigo": "propuestas_normalizacion_fecha",
                        "mensaje": "Hay propuestas de fecha pendientes de confirmación; se conservarán las filas como excluidas hasta resolverlas.",
                        "detalle": validated.propuestas_normalizacion_fecha,
                    })
            bank_movements = validated.movimientos
            is_cuscatlan = recognition.get("perfil_sugerido") == "banco_cuscatlan_movimientos"
            bank_exclusions = validated.exclusiones_requeridas
            if is_cuscatlan:
                for movement in validated.movimientos:
                    origin_data = movement.setdefault("datos_originales", {})
                    origin_data["archivo"] = source.name
                    origin_data["hoja"] = recognition["hoja"]
                    if recognition.get("encabezado_sintetico"):
                        movement["fila_origen"] = max(1, movement["fila_origen"] - 1)
                target_period = requested_period or (
                    date.fromisoformat(f"{recognition_period}-01") if recognition_period else None
                )
                if target_period is None:
                    result["diagnosticos"].append({
                        "archivo": source.name,
                        "codigo": "periodo_cuscatlan_faltante",
                        "mensaje": "Selecciona el mes y año que deseas conciliar.",
                    })
                else:
                    bank_exclusions = []
                    opening, opening_error = _resolve_cuscatlan_opening_balance(
                        validated.movimientos, recognition, target_period
                    )
                    if opening and not opening.get("archivo"):
                        opening["archivo"] = source.name
                    selected_start, selected_end, _, _ = _period_dates(target_period)
                    current_movements = [
                        movement for movement in validated.movimientos
                        if selected_start.isoformat() <= movement["fecha"] <= selected_end.isoformat()
                    ]
                    current_movements.sort(
                        key=lambda movement: (
                            movement.get("fecha") or "",
                            int(movement.get("fila_origen") or 0),
                        )
                    )
                    bank_movements = current_movements
                    context = recognition["contexto"]
                    context["periodo_declarado"] = selected_start.strftime("%Y-%m")
                    context["periodo_seleccionado"] = selected_start.strftime("%Y-%m")
                    current_dates = [movement["fecha"] for movement in current_movements]
                    context["cobertura_periodo_observada"] = (
                        {"desde": min(current_dates), "hasta": max(current_dates)}
                        if current_dates else None
                    )
                    declared_coverage = context.get("cobertura_declarada") or {}
                    context["cobertura_periodo_estado"] = (
                        "completa"
                        if context.get("tipo_cobertura") == "declarada"
                        and declared_coverage
                        and declared_coverage.get("desde", "") <= selected_start.isoformat()
                        and declared_coverage.get("hasta", "") >= selected_end.isoformat()
                        else "incierta"
                    )
                    context["saldo_inicial"] = opening.get("saldo") if opening else None
                    context["saldo_inicial_evidencia"] = opening
                    if opening_error:
                        result["diagnosticos"].append({
                            "archivo": source.name,
                            "codigo": "saldo_inicial_bancario_faltante",
                            "mensaje": opening_error,
                        })
                    if not context["cobertura_periodo_estado"] == "completa":
                        result["diagnosticos"].append({
                            "archivo": source.name,
                            "codigo": "cobertura_bancaria_incierta",
                            "mensaje": (
                                "La cobertura del estado no confirma el cierre del mes seleccionado; "
                                "el saldo final mostrado es el último Saldo Real observado."
                            ),
                        })
                    if current_movements:
                        context["saldo_final_observado"] = current_movements[-1].get("saldo_origen")
                        context["saldo_final_observado_evidencia"] = {
                            "archivo": source.name,
                            "hoja": recognition["hoja"],
                            "fila": current_movements[-1].get("fila_origen"),
                            "fecha": current_movements[-1].get("fecha"),
                        }
                        cutoff_hint = date.fromisoformat(current_movements[-1]["fecha"])
            for movement in validated.movimientos:
                origin_data = movement.setdefault("datos_originales", {})
                origin_data["archivo"] = source.name
                origin_data["hoja"] = recognition["hoja"]
            result["banco"] = {
                "nombre": path.name,
                "reconocimiento": recognition,
                "movimientos": bank_movements,
                "saldo_inicial": recognition.get("contexto", {}).get("saldo_inicial"),
                "saldo_inicial_evidencia": recognition.get("contexto", {}).get("saldo_inicial_evidencia"),
                "filas_analizadas": validated.filas_analizadas,
                "errores": validated.errores,
                "advertencias": validated.advertencias,
                "exclusiones_requeridas": bank_exclusions,
                "propuestas_normalizacion_fecha": validated.propuestas_normalizacion_fecha,
                "normalizaciones_fecha_aplicadas": validated.normalizaciones_fecha_aplicadas,
            }
            result["movimientos_banco"] = bank_movements
        elif recognition_origin == "libros":
            period_hint = recognition.get("contexto", {}).get("periodo_declarado") or period_hint
            cutoff_hint, _ = _cutoff_from_recognition(recognition)
            period = requested_period or (cutoff_hint.replace(day=1) if cutoff_hint else None)
            ledger_cutoff = (
                date(period.year, period.month, monthrange(period.year, period.month)[1])
                if period else cutoff_hint
            )
            validated = validate_workbook(
                path,
                sheet_name=recognition["hoja"],
                header_row=recognition["fila_encabezados"],
                mapping=recognition["mapping"],
                date_format=recognition.get("date_format"),
                origin="libros",
                period=period,
                cutoff=ledger_cutoff,
            )
            for movement in validated.movimientos:
                origin_data = movement.setdefault("datos_originales", {})
                origin_data["archivo"] = source.name
                origin_data["hoja"] = recognition["hoja"]
            ledger_context = recognition.get("contexto") or {}
            opening_evidence = ledger_context.get("saldo_inicial_evidencia")
            if isinstance(opening_evidence, dict):
                opening_evidence["archivo"] = source.name
                opening_evidence["hoja"] = opening_evidence.get("hoja") or recognition["hoja"]
            result["libros"] = {
                "nombre": path.name,
                "reconocimiento": recognition,
                "movimientos": validated.movimientos,
                "filas_analizadas": validated.filas_analizadas,
                "errores": validated.errores,
                "advertencias": validated.advertencias,
                "exclusiones_requeridas": validated.exclusiones_requeridas,
                "propuestas_normalizacion_fecha": validated.propuestas_normalizacion_fecha,
                "normalizaciones_fecha_aplicadas": validated.normalizaciones_fecha_aplicadas,
            }
            result["movimientos_libros"] = validated.movimientos
        else:
            try:
                historical = _historical_cheques(path)
            except (BadZipFile, InvalidFileException, OSError, ParseError, ValueError, KeyError, IndexError, ValidationError) as exc:
                reason = (
                    "; ".join(str(value) for value in exc.detail.values())
                    if isinstance(exc, ValidationError) and isinstance(exc.detail, dict)
                    else str(exc).strip()
                ) or exc.__class__.__name__
                result["diagnosticos"].append({
                    "archivo": source.name,
                    "codigo": "error_importacion_cheques",
                    "mensaje": f"No se pudo importar el archivo de cheques: {reason}",
                })
                historical = None
            if historical is None:
                result["archivos"].append(evidence)
                continue
            if historical["registros"]:
                result["cheques"].append({"nombre": path.name, **historical})
            else:
                result["diagnosticos"].append({
                    "archivo": source.name,
                    "codigo": "formato_no_reconocido",
                    "mensaje": recognition.get("motivo") or "No se identificaron encabezados compatibles.",
                })
        result["archivos"].append(evidence)
    bank = result["banco"]
    ledger = result["libros"]
    if bank is None:
        result["diagnosticos"].append({"codigo": "falta_estado_bancario", "mensaje": "No se recibió un estado bancario reconocible."})
    if ledger is None:
        result["diagnosticos"].append({"codigo": "falta_mayor_contable", "mensaje": "No se recibió un mayor o saldo contable reconocible."})
    if bank and bank["errores"]:
        result["diagnosticos"].append({"codigo": "errores_estado_bancario", "mensaje": "El estado bancario contiene filas inválidas.", "detalle": bank["errores"]})
    if ledger and ledger["errores"]:
        result["diagnosticos"].append({"codigo": "errores_mayor_contable", "mensaje": "El mayor contable contiene filas inválidas.", "detalle": ledger["errores"]})
    for document_key, label in (("banco", "estado bancario"), ("libros", "mayor contable")):
        document = result.get(document_key)
        if not document:
            continue
        exclusions = document.get("exclusiones_requeridas", [])
        pending_dates = document.get("propuestas_normalizacion_fecha", [])
        applied_dates = document.get("normalizaciones_fecha_aplicadas", [])
        if applied_dates:
            applied_rows = {item.get("fila") for item in applied_dates}
            pending_dates = [item for item in pending_dates if item.get("fila") not in applied_rows]
        if exclusions:
            result["diagnosticos"].append({
                "codigo": "exclusiones_requeridas",
                "mensaje": f"El {label} excluyó filas por período o corte; requieren revisión.",
                "origen": document.get("nombre"),
                "detalle": exclusions,
            })
        if pending_dates and not document.get("normalizaciones_fecha_aplicadas"):
            result["diagnosticos"].append({
                "codigo": "propuestas_normalizacion_fecha",
                "mensaje": f"El {label} tiene propuestas de normalización de fecha pendientes.",
                "origen": document.get("nombre"),
                "detalle": pending_dates,
            })

    if country_code == "GT" and period_hint and cutoff_hint:
        try:
            target_date = cutoff_hint
            previous_cuts = [
                cut for cut in result["cheques"]
                if cut.get("periodo_corte")
                and date.fromisoformat(cut["periodo_corte"] + "-01") < date(target_date.year, target_date.month, 1)
            ]
            if previous_cuts:
                latest_period = max(cut["periodo_corte"] for cut in previous_cuts)
                latest_cuts = [cut for cut in previous_cuts if cut["periodo_corte"] == latest_period]
                result["cheques_historial"] = result["cheques"]
                result["cheques"] = latest_cuts
                result["cheques_pendientes_al_corte"] = latest_cuts
                result["evidencia_cortes"] = [{
                    "codigo": "corte_historico_aplicable",
                    "mensaje": f"Se aplicó el último corte anterior disponible ({latest_period}); los demás cortes se conservan como historial sin duplicarlos.",
                }]
        except (TypeError, ValueError):
            result["evidencia_cortes"] = [{
                "codigo": "corte_historico_no_confirmado",
                "mensaje": "No fue posible resolver inequívocamente el último corte anterior.",
            }]

    _identify_historical_cheque_collections(result)

    _dashboard_sections(result)
    final_bank = None
    bank_context = bank["reconocimiento"]["contexto"] if bank else {}
    final_bank_source = bank_context.get("saldo_final_observado_evidencia")
    if bank and bank["movimientos"]:
        closing_movement = bank["movimientos"][-1]
        if country_code == "GT" and bank["reconocimiento"].get("perfil_sugerido") == "banco_gt_banrural":
            # Banrural reports the available balance separately from the running ledger balance.
            available = next(
                (value for header, value in closing_movement["datos_originales"].items()
                 if _normalized_header(header) == "saldo disponible"),
                None,
            )
            final_bank_source = {
                "archivo": closing_movement["datos_originales"]["archivo"],
                "hoja": closing_movement["datos_originales"]["hoja"],
                "fila": closing_movement["fila_origen"],
                "fecha": closing_movement["fecha"],
                "columna": "Saldo disponible",
            }
            try:
                final_bank = parse_decimal(available, "saldo disponible")
            except ValueError:
                final_bank = None
            if final_bank is None:
                result["diagnosticos"].append({
                    "codigo": "saldo_disponible_bancario_faltante",
                    "archivo": final_bank_source["archivo"],
                    "mensaje": f"No se pudo leer el Saldo disponible de Banrural en la fila {final_bank_source['fila']}.",
                })
        else:
            final_bank = _parse_decimal(closing_movement.get("saldo_origen"))
    final_ledger = None
    if ledger and ledger["movimientos"]:
        final_ledger = _parse_decimal(ledger["movimientos"][-1].get("saldo_origen"))
    for document, side in ((bank, "banco"), (ledger, "libros")):
        override = ((document or {}).get("reconocimiento") or {}).get("ajuste_lectura_ia") or {}
        if "saldo_cierre" in override:
            corrected = _parse_decimal(override["saldo_cierre"])
            if corrected is None:
                raise ValidationError({"propuesta": "La celda de saldo no tiene un importe válido."})
            if side == "banco":
                final_bank = corrected
                final_bank_source = override["saldo_cierre_evidencia"]
            else:
                final_ledger = corrected
    original_difference = None
    if final_bank is not None and final_ledger is not None:
        original_difference = final_bank - final_ledger

    movements_bank = len(bank["movimientos"]) if bank else 0
    bank_rows = bank["filas_analizadas"] if bank else 0
    movements_ledger = len(ledger["movimientos"]) if ledger else 0
    partidas = []
    for cut in result.get("cheques", []):
        for record in cut.get("registros", []):
            cobros = record.get("cobro_identificado", [])
            if len(cobros) == 1:
                cobro = cobros[0]
                bank_amount = _parse_decimal(cobro.get("monto"))
                partidas.append({
                    "id": cobro.get("movimiento_id"),
                    "movimiento_id": cobro.get("movimiento_id"),
                    "tipo": "cheque_historico_cobrado",
                    "concepto": f"Cobro identificado del cheque histórico {record.get('numero_documento')}",
                    "importe": cobro.get("monto"),
                    "importe_con_signo": str(bank_amount) if bank_amount is not None else None,
                    "lado": "Banco",
                    "signo": "salida" if bank_amount is not None and bank_amount < 0 else "pendiente",
                    "diferencia_signo": "0.00",
                    "afecta_residual": False,
                    "motivo": "Cargo bancario CQ identificado por referencia e importe exactos. Su importe ya figura en el saldo bancario.",
                    "evidencia_banco": cobro.get("evidencia"),
                    "evidencia_historico": {
                        "archivo": record.get("archivo"),
                        "hoja": record.get("hoja"),
                        "fila": record.get("fila"),
                        "valor_original": record.get("valor_original"),
                    },
                    "verificado": True,
                })
    residual = original_difference
    if residual is not None:
        residual = residual.quantize(Decimal("0.01"))
    # Partidas are populated after the real comparison; preserve the original
    # balance values and explain only verified differences between both sides.
    proceso = result.get("proceso_conciliacion", {})
    result["resumen"] = {
        "saldo_final_banco": str(final_bank) if final_bank is not None else None,
        "saldo_final_banco_detectado": str(final_bank) if final_bank is not None else None,
        "saldo_final_banco_fuente": final_bank_source,
        "saldo_inicial_banco": (
            bank.get("saldo_inicial") if bank and bank.get("saldo_inicial") is not None else None
        ),
        "saldo_inicial_banco_evidencia": (
            bank.get("saldo_inicial_evidencia") if bank else None
        ),
        "cobertura_periodo_bancario": (
            bank.get("reconocimiento", {}).get("contexto", {}).get("cobertura_periodo_estado")
            if bank else None
        ),
        "saldo_final_contabilidad": str(final_ledger) if final_ledger is not None else None,
        "diferencia_original": str(original_difference) if original_difference is not None else None,
        "partidas_conciliatorias": partidas,
        "diferencia_residual_pendiente": str(residual) if residual is not None else None,
        "cierre_bancario": None,
        "controles": {
            "movimientos_banco": movements_bank,
            "movimientos_contabilidad": movements_ledger,
            "filas_leidas_banco": bank_rows if bank else 0,
            "movimientos_validos_banco": movements_bank,
            "excluidos_banco": len(bank["exclusiones_requeridas"]) if bank else 0,
            "pendientes_banco": max(0, len(bank["propuestas_normalizacion_fecha"]) - len(bank["normalizaciones_fecha_aplicadas"])) if bank else 0,
            "filas_leidas_contabilidad": ledger["filas_analizadas"] if ledger else 0,
            "movimientos_validos_contabilidad": movements_ledger,
            "excluidos_contabilidad": len(ledger["exclusiones_requeridas"]) if ledger else 0,
            "pendientes_contabilidad": max(0, len(ledger["propuestas_normalizacion_fecha"]) - len(ledger["normalizaciones_fecha_aplicadas"])) if ledger else 0,
        },
    }
    _difference_explanation(result)
    bank_context = (result["banco"]["reconocimiento"]["contexto"] if result["banco"] else {})
    ledger_context = (result["libros"]["reconocimiento"]["contexto"] if result["libros"] else {})
    detected_account = bank_context.get("cuenta_bancaria") or ledger_context.get("cuenta_bancaria")
    detected_currency = bank_context.get("moneda_codigo") or ledger_context.get("moneda_codigo")
    canonical_gt = CUENTAS_GT_CONFIRMADAS.get(str(detected_account).strip()) if country_code == "GT" else None
    if canonical_gt:
        detected_bank = canonical_gt[0]
        detected_currency = canonical_gt[2]
    if not detected_currency and country_code == "GT":
        detected_currency = "GTQ"
    detected_bank = canonical_gt[0] if canonical_gt else bank_context.get("banco")
    detected_period = period_hint or bank_context.get("periodo_declarado") or ledger_context.get("periodo_declarado")
    result["contexto_resultado"] = {
        "banco": detected_bank,
        "cuenta": detected_account,
        "moneda": detected_currency,
        "periodo": detected_period,
        "fecha_corte": cutoff_hint.isoformat() if cutoff_hint else None,
        "codigo_contable": ledger_context.get("codigo_contable"),
    }
    return result


def _same_day_group_candidates(bank_pending, books_pending, excluded_ids):
    items_by_id = {}
    sides = {"bank": [], "books": []}
    for side, pending in (("bank", bank_pending), ("books", books_pending)):
        for item in pending["movimientos"]:
            identifier = item.get("id")
            amount = _parse_decimal(item.get("importe_con_signo"))
            if not identifier or identifier in excluded_ids or item.get("grupo_reversion_id") or amount is None:
                continue
            try:
                movement_date = date.fromisoformat(str(item.get("fecha")))
            except ValueError:
                continue
            sides[side].append(Movement(identifier, "direct", side, movement_date, amount))
            items_by_id[identifier] = item

    return [
        {
            "tipo": "agrupacion_ambigua" if ambiguous else "agrupacion_fecha_suma",
            "criterio": "Misma fecha y suma exacta",
            "explicacion": (
                "Hay varias combinaciones posibles o el volumen supera el límite de búsqueda. Requiere revisión."
                if ambiguous else
                "Estas filas del mismo día suman el mismo importe en ambos lados. Revisa las referencias antes de confirmar."
            ),
            "banco": [items_by_id[item_id] for item_id in bank_ids],
            "contabilidad": [items_by_id[item_id] for item_id in book_ids],
        }
        for (bank_ids, book_ids), ambiguous in suggest_same_day_groups(sides["bank"], sides["books"])
    ]


def _cheque_identifier(value):
    text = str(value or "").strip()
    if re.fullmatch(r"[0-9]+(?:\.0+)?", text):
        return text.split(".")[0].lstrip("0")
    return ""


def _identify_historical_cheque_collections(result):
    """Match a full payment by cheque number AND amount, never by amount alone."""
    current = (result.get("contexto_resultado") or {}).get("periodo") or (
        ((result.get("banco") or {}).get("reconocimiento") or {}).get("contexto") or {}
    ).get("periodo_declarado")
    sources = [(f"bank:{index}", movement, None) for index, movement in enumerate(result.get("movimientos_banco", []))]
    sources += [(item["id"], item["movimiento"], item.get("trabajo_id")) for item in result.get("cobros_bancarios_anteriores", [])]
    claimed = set()
    for cut in result.get("cheques", []):
        for record in cut.get("registros", []):
            number = _cheque_identifier(record.get("numero_documento"))
            amount = _parse_decimal(record.get("monto"))
            candidates = []
            issue_date = None
            for pattern in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
                try:
                    issue_date = datetime.strptime(str(record.get("fecha") or "")[:10], pattern).strftime("%Y-%m-%d")
                    break
                except ValueError:
                    pass
            for movement_id, movement, source_job in sources:
                if not number or amount is None or amount >= 0 or movement_id in claimed:
                    continue
                if str(movement.get("codigo_tt") or "").strip().upper() != "CQ":
                    continue
                if current and str(movement.get("fecha") or "")[:7] > current:
                    continue
                if issue_date and str(movement.get("fecha") or "")[:10] < issue_date:
                    continue
                values = [movement.get(key) for key in ("referencia", "numero_transaccion", "numero_cheque")]
                values += list(_movement_references(movement))
                references = {_cheque_identifier(value) for value in values}
                if number in references and _parse_decimal(movement.get("monto")) == amount:
                    candidates.append((movement_id, movement, source_job, sorted(references - {""})))
            record["cobro_identificado"] = []
            record["estado_al_corte"] = "pendiente_cobro_o_identificacion" if number else "pendiente_identificacion"
            if len(candidates) != 1:
                continue
            movement_id, movement, source_job, matched_references = candidates[0]
            claimed.add(movement_id)
            original = movement.get("datos_originales") or {}
            record["estado_al_corte"] = "cobrado_identificado_en_banco"
            record["cobro_identificado"] = [{
                "fecha": movement.get("fecha"), "tipo_movimiento": "CQ", "referencia": number,
                "referencias_banco": matched_references,
                "monto": movement.get("monto"), "movimiento_id": movement_id,
                "trabajo_id": source_job,
                "evidencia": {"archivo": original.get("archivo"), "hoja": original.get("hoja"),
                              "fila": movement.get("fila_origen"), "valor_original": original},
            }]


def _apply_reviewed_cheque_exclusions(result):
    context = ((result.get("banco") or {}).get("reconocimiento") or {}).get("contexto") or {}
    period = (result.get("contexto_resultado") or {}).get("periodo") or context.get("periodo_declarado")
    account = str(context.get("cuenta_bancaria") or "")
    reviews = [review for review in result.get("revisiones_cheques", [])
               if review.get("periodo") == period and str(review.get("cuenta")) == account
               and review.get("resolucion") == "excluir_del_listado" and review.get("motivo")]
    for cut in result.get("cheques", []):
        for record in cut.get("registros", []):
            record.pop("exclusion_revision", None)
            for review in reviews:
                if (_cheque_identifier(record.get("numero_documento")) == _cheque_identifier(review.get("numero"))
                    and _parse_decimal(record.get("monto")) == -abs(_parse_decimal(review.get("importe")) or Decimal("0"))
                    and str(record.get("archivo")) == str(review.get("archivo"))
                    and str(record.get("hoja")) == str(review.get("hoja"))
                    and str(record.get("fila")) == str(review.get("fila"))):
                    record["exclusion_revision"] = review
                    break


BANK_ONLY_DEPOSIT_COMMENT = "comentario_depositos_solo_banco"
BANK_ONLY_DEPOSIT_COMMENT_MAX = 1000
CHEQUE_INTEGRATION_NOTE = (
    "El listado integra los cheques pendientes del mes y del corte anterior. "
    "Cada partida incluye su origen. Los cobros bancarios sin cruce aparecen arriba como cheques sin contraparte."
)
CHEQUE_PENDING_NOTE = (
    "Los cheques pendientes incluyen el corte histórico reconocido y los candidatos de este período. "
    "Los cobros bancarios sin cruce aparecen arriba como cheques sin contraparte."
)


def _bank_only_deposits(result):
    return [finding for finding in result.get("hallazgos_conciliacion") or []
            if finding.get("tipo") == "deposito_solo_banco"]


def _bank_only_deposit_comment(result):
    text = result.get(BANK_ONLY_DEPOSIT_COMMENT)
    return text.strip() if isinstance(text, str) else ""


def _set_bank_only_deposit_comment(result, text, actor, now):
    if not isinstance(text, str):
        raise ValueError("El comentario debe ser texto de hasta 1,000 caracteres.")
    cleaned = text.strip()
    if len(cleaned) > BANK_ONLY_DEPOSIT_COMMENT_MAX:
        raise ValueError("El comentario debe ser texto de hasta 1,000 caracteres.")
    if cleaned:
        result[BANK_ONLY_DEPOSIT_COMMENT] = cleaned
        result["comentario_depositos_solo_banco_meta"] = {
            "usuario_id": actor.get("user_id"),
            "usuario_nombre": actor.get("user_name"),
            "fecha": now,
        }
        return
    result.pop(BANK_ONLY_DEPOSIT_COMMENT, None)
    result.pop("comentario_depositos_solo_banco_meta", None)


def _carry_bank_only_deposit_comment(previous, current):
    text = _bank_only_deposit_comment(previous)
    if not text:
        return
    current[BANK_ONLY_DEPOSIT_COMMENT] = text
    meta = previous.get("comentario_depositos_solo_banco_meta")
    if isinstance(meta, dict):
        current["comentario_depositos_solo_banco_meta"] = dict(meta)


def _reconciliation_adjustments(result):
    groups = [
        {"concepto": "Depósitos en circulación aplicados", "tipos": ("deposito_transito", "deposito_en_circulacion")},
        {"concepto": "Cheques en circulación aplicados", "tipos": ("cheque_en_circulacion", "cheque_circulacion")},
        {"concepto": "Depósitos mal operados y centavos aplicados", "tipos": ("deposito_mal_operado", "diferencia_por_centavos")},
        {"concepto": "Otros movimientos verificados para el cuadre", "tipos": ()},
    ]
    for group in groups:
        group.update(banco=Decimal("0.00"), contabilidad=Decimal("0.00"))
    summary = result.get("resumen") or {}
    for item in (summary.get("explicacion_diferencia") or {}).get("residual", {}).get("partidas_aplicadas", []):
        if item.get("tipo") == "cheque_historico_cobrado":
            continue
        side = str(item.get("lado") or "").casefold()
        effect = _parse_decimal(item.get("impacto_residual"))
        if side not in ("banco", "contabilidad") or effect is None:
            continue
        group = next((group for group in groups if item.get("tipo") in group["tipos"]), groups[-1])
        group[side] += effect if side == "banco" else -effect
    pending_findings = [finding for finding in result.get("hallazgos_conciliacion", [])
                        if finding.get("estado") == "por_revisar" and finding.get("importe") is not None]
    explained = sum((group["contabilidad"] - group["banco"] for group in groups), Decimal("0.00"))
    original = _parse_decimal(summary.get("diferencia_original"))
    pending_deposit_comparison = False
    excluded = [record for cut in result.get("cheques", []) for record in cut.get("registros", []) if record.get("exclusion_revision")]
    if excluded and not any(group["banco"] or group["contabilidad"] for group in (groups[0], groups[2], groups[3])):
        unmatched = (result.get("proceso_conciliacion") or {}).get("movimientos_sin_contraparte") or {}
        deposit_net = Decimal("0.00")
        for side in ("banco", "contabilidad"):
            for item in unmatched.get(side, []):
                movement = item.get("movimiento") or {}
                amount = _parse_decimal(movement.get("monto"))
                code = str(movement.get("codigo_tt") or "").upper()
                if amount is not None and ((side == "banco" and code != "CQ") or (side == "contabilidad" and code != "PP")):
                    deposit_net += amount if side == "banco" else -amount
        if deposit_net:
            groups[2]["contabilidad"] += deposit_net
            groups[2]["concepto"] = "Diferencias por depósitos y centavos por revisar"
            explained += deposit_net
            pending_deposit_comparison = True
    def serialized(items):
        return [{"concepto": group["concepto"], "banco": str(group["banco"].quantize(Decimal("0.01"))),
                 "contabilidad": str(group["contabilidad"].quantize(Decimal("0.01")))} for group in items]
    proposed = [dict(group) for group in groups]
    for finding in pending_findings:
        group = proposed[2] if finding["tipo"] == "diferencia_por_centavos" else proposed[0]
        group[str(finding["lado_ajuste"]).casefold()] += Decimal(finding["importe"])
        group["concepto"] = "Diferencias por centavos por revisar" if finding["tipo"] == "diferencia_por_centavos" else "Ingresos sin contraparte por revisar"
    proposed_total = sum((group["contabilidad"] - group["banco"] for group in proposed), Decimal("0.00"))
    return {
        "grupos": serialized(groups),
        "diferencia_explicada": str(explained.quantize(Decimal("0.01"))),
        "importe_sin_explicar": str((original - explained).quantize(Decimal("0.01"))) if original is not None else None,
        "coincide_con_diferencia_original": original is not None and original == explained,
        "incluye_partidas_por_revisar": pending_deposit_comparison,
        "cantidad_hallazgos_pendientes": sum(finding.get("estado") == "por_revisar" for finding in result.get("hallazgos_conciliacion", [])),
        "diferencia_pendiente_verificada": summary.get("diferencia_residual_pendiente"),
        "comparacion_propuesta": {
            "grupos": serialized(proposed), "incluye_partidas_por_revisar": True,
            "importe_sin_explicar": str((original - proposed_total).quantize(Decimal("0.01"))) if original is not None else None,
            "diferencia_explicada": str(proposed_total.quantize(Decimal("0.01"))),
        } if any(Decimal(f["importe"]) for f in pending_findings) else None,
    }


def _biq_cheques_en_circulacion(result):
    bank = (result.get("banco") or {}).get("reconocimiento", {}).get("contexto", {})
    books = (result.get("libros") or {}).get("reconocimiento", {}).get("contexto", {})
    if (bank.get("pais_codigo"), bank.get("cuenta_bancaria"), books.get("codigo_contable")) != (
        "GT", "0040040592", "1101030103",
    ):
        return None
    period = bank.get("periodo_declarado") or books.get("periodo_declarado")
    if not period or books.get("periodo_declarado") not in (None, period):
        return None

    def identifier(value):
        return _cheque_identifier(value)

    def payment(movement):
        source = movement.get("datos_originales") or {}
        return (
            identifier(source.get("Referencia 1")),
            identifier(source.get("Referencia 2")),
            str(source.get("Cuenta de contrapartida") or "").strip().upper(),
        )

    unmatched = result.get("proceso_conciliacion", {}).get("movimientos_sin_contraparte", {})
    entries = {
        item["movimiento_id"]: item
        for item in unmatched.get("contabilidad", [])
        if item["movimiento"].get("codigo_tt") == "PP"
        and str(item["movimiento"].get("fecha") or "")[:7] == period
    }
    for group in (result.get("proceso_conciliacion", {}).get("anulaciones_identificadas") or {}).get("contabilidad", []):
        for item in group["movimientos"]:
            movement = item["movimiento"]
            if movement.get("codigo_tt") == "PP" and str(movement.get("fecha") or "")[:7] == period:
                entries.setdefault(item["id"], {"movimiento_id": item["id"], "movimiento": movement, "evidencia": item.get("evidencia")})
    issues = {}
    cancellations = {}
    for movement_id, item in entries.items():
        movement = item["movimiento"]
        ref, number, payee = payment(movement)
        amount = _parse_decimal(movement.get("monto"))
        if not ref or not payee or not amount:
            continue
        if amount < 0 and not _has_explicit_cancellation(movement):
            issues[movement_id] = (ref, number, payee, -amount)
        elif amount > 0 and _has_explicit_cancellation(movement):
            cancellations[movement_id] = (ref, number, payee, amount)

    bank_numbers = {
        (identifier(movement.get("numero_cheque") or movement.get("referencia")), _parse_decimal(movement.get("monto")))
        for movement in result.get("movimientos_banco", [])
        if movement.get("codigo_tt") == "CQ"
    }
    cuts = [cut for cut in result.get("cheques", []) if cut.get("periodo_corte") and cut["periodo_corte"] < period]
    latest = max((cut["periodo_corte"] for cut in cuts), default=None)
    historical = [
        record for cut in cuts if cut["periodo_corte"] == latest
        for record in cut.get("registros", []) if not record.get("exclusion_revision")
    ]
    used_bank_ids = {
        cobro.get("movimiento_id") for record in historical for cobro in record.get("cobro_identificado", [])
    }
    unresolved_bank_amounts = {
        _parse_decimal(item["movimiento"].get("monto"))
        for item in unmatched.get("banco", [])
        if item["movimiento"].get("codigo_tt") == "CQ" and item.get("movimiento_id") not in used_bank_ids
    }
    historical_numbers = {identifier(record.get("numero_documento")) for record in historical}
    numbered_issues = {}
    for ref, number, payee, amount in issues.values():
        if number:
            numbered_issues[number] = numbered_issues.get(number, 0) + 1

    def book_row(movement_id, number=""):
        item = entries[movement_id]
        return {
            "lado": "Contabilidad",
            "id": movement_id,
            "movimiento": {**item["movimiento"], "numero_cheque": number or None},
            "evidencia": item.get("evidencia"),
        }

    def history_row(record, number):
        return {
            "lado": "Corte histórico",
            "movimiento": {**record, "referencia": number or "Sin número"},
            "evidencia": {key: record.get(key) for key in ("archivo", "hoja", "fila", "valor_original")},
        }

    integrated = []

    def add(amount, number, rows, note):
        evidence = rows[0].get("evidencia") or {}
        movement = rows[0]["movimiento"]
        integrated.append({
            "id": rows[0].get("id") or f"cheque:{evidence.get('archivo')}:{evidence.get('hoja')}:{evidence.get('fila')}",
            "numero": number or None,
            "referencia": movement.get("referencia"),
            "importe": str(amount),
            "motivo": note,
            "filas": rows,
        })

    def position(movement_id):
        movement = entries[movement_id]["movimiento"]
        return str(movement.get("fecha") or ""), int(movement.get("fila_origen") or 0)

    # A payment with a cancellation may have been replaced under a new SAP
    # reference. The reference of the cancelled cheque does not carry over.
    for movement_id, (ref, number, payee, amount) in issues.items():
        if number:
            if (number, -amount) in bank_numbers or number in historical_numbers or numbered_issues[number] != 1:
                continue
            if any(cancel_ref == ref for cancel_ref, *_ in cancellations.values()):
                continue
            add(amount, number, [book_row(movement_id, number)], "Número de cheque en Referencia 2 del mayor, sin cobro identificado en Banco.")

    historical_counts = {}
    for record in historical:
        number = identifier(record.get("numero_documento"))
        match = re.search(r"\bPL[0-9]+\b", str(record.get("descripcion") or "").upper())
        key = (number, match.group() if match and not number else "", _parse_decimal(record.get("monto")))
        historical_counts.setdefault(key, []).append(record)

    used_replacements = set()
    for (number, payee, signed), records in historical_counts.items():
        if len(records) != 1 or signed is None or signed >= 0:
            continue
        record = records[0]
        if record.get("cobro_identificado") or (number and (number, signed) in bank_numbers):
            continue
        history_id = f"cheque:{record.get('archivo')}:{record.get('hoja')}:{record.get('fila')}"
        review = next((finding for finding in result.get("hallazgos_conciliacion", [])
                       if finding["tipo"] == "cheque_historico_por_revisar"
                       and any(row.get("id") == history_id for row in finding["filas"])), None)
        if not number and signed in unresolved_bank_amounts and not (review and review["estado"] == "descartado"):
            continue
        matching_cancellations = [
            cancel_id for cancel_id, (_, cancel_number, cancel_payee, amount) in cancellations.items()
            if amount == -signed and (
                (number and number == cancel_number) or (not number and payee == cancel_payee and not cancel_number)
            )
        ]
        historical_row = history_row(record, number)
        if matching_cancellations:
            if len(matching_cancellations) != 1:
                continue
            cancel_id = matching_cancellations[0]
            cancel_ref, _, cancel_payee, _ = cancellations[cancel_id]
            replacements = [
                movement_id for movement_id, (ref, current_number, current_payee, amount) in issues.items()
                if ref != cancel_ref and not current_number and current_payee == cancel_payee
                and amount == -signed and position(movement_id) > position(cancel_id)
            ]
            if len(replacements) == 1 and replacements[0] not in used_replacements:
                replacement = replacements[0]
                used_replacements.add(replacement)
                add(-signed, "", [book_row(replacement), historical_row, book_row(cancel_id)],
                    "Pago registrado nuevamente después de cancelar el anterior. Se cuenta una vez y queda pendiente el número de cheque.")
        else:
            add(-signed, number, [historical_row], "Pendiente según el corte anterior, sin cobro identificado en Banco.")

    for cancel_id, (cancel_ref, cancel_number, payee, amount) in cancellations.items():
        if not cancel_number or -amount in unresolved_bank_amounts:
            continue
        cancelled = [
            movement_id for movement_id, info in issues.items()
            if info == (cancel_ref, cancel_number, payee, amount) and position(movement_id) < position(cancel_id)
        ]
        replacements = [
            movement_id for movement_id, (ref, number, current_payee, current_amount) in issues.items()
            if ref != cancel_ref and not number and current_payee == payee and current_amount == amount
            and position(movement_id)[0] == position(cancel_id)[0] and position(movement_id) > position(cancel_id)
        ]
        if len(cancelled) == 1 and len(replacements) == 1 and replacements[0] not in used_replacements:
            replacement = replacements[0]
            used_replacements.add(replacement)
            add(amount, "", [book_row(replacement), book_row(cancelled[0], cancel_number), book_row(cancel_id)],
                "Pago registrado nuevamente el día de la anulación. Se cuenta el pago nuevo, cuyo número de cheque queda pendiente.")
    return integrated


def _difference_explanation(result):
    summary = result.get("resumen", {})
    if ((result.get("proceso_conciliacion") or {}).get("version_motor", 0) < 2
            and "movimientos_banco" in result and "movimientos_libros" in result):
        _dashboard_sections(result)
    proceso = result.get("proceso_conciliacion", {})
    original = _parse_decimal(summary.get("diferencia_original"))
    explanatory = []
    applied = []
    applied_effect = Decimal("0.00")
    _apply_reviewed_cheque_exclusions(result)
    result["hallazgos_conciliacion"] = build_findings(result)
    result["movimientos_revisados_ids"] = sorted({row["id"]
        for finding in result["hallazgos_conciliacion"] if finding["estado"] == "confirmado"
        for row in finding["filas"] if not finding["tipo"].startswith("cheque_")
        or row["lado"] != "Banco" or row["id"] == finding["revision"].get("banco_id")})
    integration = _biq_cheques_en_circulacion(result)
    if integration is not None:
        review_ids = {row.get("id") for finding in result["hallazgos_conciliacion"]
                      if finding["tipo"] == "cheque_por_revisar" and finding["estado"] != "descartado" for row in finding["filas"]
                      if row["lado"] == "Contabilidad"}
        integration = [item for item in integration if item.get("id") not in review_ids]
        result["integracion_cheques"] = integration
        summary["partidas_conciliatorias"] = [
            item for item in summary.get("partidas_conciliatorias", []) if not item.get("integracion_biq")
        ] + [{
            "id": item["id"],
            "tipo": "cheque_en_circulacion",
            "concepto": f"Cheque en circulación · {item['numero'] or item['referencia'] or 'Sin número'}",
            "importe_con_signo": item["importe"],
            "lado": "Contabilidad",
            "diferencia_signo": str(-Decimal(item["importe"])),
            "motivo": item["motivo"],
            "evidencia_contabilidad": item["filas"][0]["evidencia"] if item["filas"][0]["lado"] == "Contabilidad" else None,
            "evidencia_historico": next((row["evidencia"] for row in item["filas"] if row["lado"] == "Corte histórico"), None),
            "verificado": True,
            "afecta_residual": True,
            "integracion_biq": True,
        } for item in integration]
    summary["partidas_conciliatorias"] = [item for item in summary.get("partidas_conciliatorias", []) if not item.get("hallazgo_confirmado")]
    for finding in result["hallazgos_conciliacion"]:
        if finding["estado"] != "confirmado" or finding.get("importe") is None:
            continue
        value = Decimal(finding["importe"])
        evidence = {row["lado"]: row["evidencia"] for row in finding["filas"]}
        summary["partidas_conciliatorias"].append({"id": finding["id"],
            "tipo": "diferencia_por_centavos" if finding["tipo"] == "diferencia_por_centavos" else "deposito_transito",
            "concepto": finding["explicacion"], "importe_con_signo": str(value), "lado": finding["lado_ajuste"],
            "diferencia_signo": str(value if finding["lado_ajuste"] == "Banco" else -value),
            "motivo": finding["revision"]["motivo"], "verificado": True, "afecta_residual": True,
            "hallazgo_confirmado": True, "evidencia_banco": evidence.get("Banco"), "evidencia_contabilidad": evidence.get("Contabilidad")})
    for partida in summary.get("partidas_conciliatorias", []):
        amount = _parse_decimal(partida.get("importe_con_signo", partida.get("importe")))
        affects = bool(partida.get("afecta_residual")) and partida.get("tipo") != "cheque_historico_cobrado"
        effect = _parse_decimal(partida.get("diferencia_signo")) if affects else Decimal("0.00")
        if effect is None:
            effect = Decimal("0.00")
        item = {
            "id": partida.get("movimiento_id", partida.get("id")),
            "tipo": partida.get("tipo"),
            "concepto": partida.get("concepto") or partida.get("tipo") or "Partida",
            "importe_con_signo": str(amount) if amount is not None else None,
            "lado": partida.get("lado") or "No identificado",
            "motivo": partida.get("motivo") or "No hay evidencia registrada.",
            "evidencia": {
                "banco": partida.get("evidencia_banco"),
                "contabilidad": partida.get("evidencia_contabilidad"),
                "historico": partida.get("evidencia_historico"),
            },
            "verificada": bool(partida.get("verificado")),
            "afecta_residual": affects,
            "impacto_residual": str(effect),
        }
        explanatory.append(item)
        if affects and item["verificada"]:
            applied.append(item)
            applied_effect += effect

    residual = (original + applied_effect).quantize(Decimal("0.01")) if original is not None else None
    summary["diferencia_residual_pendiente"] = str(residual) if residual is not None else None
    unmatched = proceso.get("movimientos_sin_contraparte", {})
    identified_historical_bank_ids = {
        partida.get("movimiento_id")
        for partida in summary.get("partidas_conciliatorias", [])
        if partida.get("tipo") == "cheque_historico_cobrado" and partida.get("verificado")
    }
    identified_historical_bank_ids.update(
        payment.get("movimiento_id")
        for cut in result.get("cheques", []) for record in cut.get("registros", [])
        for payment in record.get("cobro_identificado", [])
    )

    def pending(side):
        total = Decimal("0")
        items = []
        for item in unmatched.get(side, []):
            if item.get("movimiento_id") in result["movimientos_revisados_ids"]:
                continue
            if side == "banco" and item.get("movimiento_id") in identified_historical_bank_ids:
                continue
            movement = item.get("movimiento", {})
            amount = _parse_decimal(movement.get("monto"))
            if amount is not None:
                total += amount
            items.append({
                "id": item.get("movimiento_id"),
                "fecha": movement.get("fecha"),
                "referencia": _movement_reference(movement),
                "descripcion": movement.get("descripcion"),
                "importe_con_signo": str(amount) if amount is not None else None,
                "movimiento": movement,
                "evidencia": item.get("evidencia"),
                "estado_al_cierre": item.get("situacion") or "Sin contraparte inequívoca al cierre",
            })
        return {"neto": str(total.quantize(Decimal("0.01"))), "movimientos": items}

    bank_pending = pending("banco")
    books_pending = pending("contabilidad")
    bank_pending["grupos_fecha"] = _pending_date_groups(bank_pending["movimientos"], set())
    reversal_groups, reversal_review, grouped_book_indexes = _pending_reversal_groups(
        books_pending["movimientos"]
    )
    books_pending["grupos_fecha"] = _pending_date_groups(
        books_pending["movimientos"], grouped_book_indexes
    )
    books_pending["reversiones_identificadas"] = reversal_groups
    books_pending["reversiones_por_revisar"] = reversal_review
    candidates = []
    candidates.extend({
        "tipo": "reversion_ambigua",
        "criterio": f"Referencia de pago {group['referencia']}",
        "explicacion": group["motivo"],
        "contabilidad": [
            {
                "id": item.get("id"),
                "movimiento": item.get("movimiento", {}),
                "evidencia": item.get("evidencia"),
            }
            for item in group["movimientos"]
        ],
        "banco": [],
    } for group in reversal_review)
    for category, groups in (
        ("agrupacion_ambigua", proceso.get("alternativas_ambiguas", [])),
        ("diferencia_de_importe", proceso.get("diferencias_importe", [])),
    ):
        for group in groups:
            candidates.append({
                "tipo": category,
                "criterio": group.get("criterio"),
                "explicacion": group.get("explicacion"),
                "banco": [
                    {
                        "id": f"bank:{index}",
                        "movimiento": movement,
                        "evidencia": {
                            "archivo": (movement.get("datos_originales") or {}).get("archivo"),
                            "hoja": (movement.get("datos_originales") or {}).get("hoja"),
                            "fila": movement.get("fila_origen"),
                        },
                    }
                    for index, movement in zip(group.get("banco_indices", []), group.get("banco", []))
                ],
                "contabilidad": [
                    {
                        "id": f"books:{index}",
                        "movimiento": movement,
                        "evidencia": {
                            "archivo": (movement.get("datos_originales") or {}).get("archivo"),
                            "hoja": (movement.get("datos_originales") or {}).get("hoja"),
                            "fila": movement.get("fila_origen"),
                        },
                    }
                    for index, movement in zip(group.get("contabilidad_indices", []), group.get("contabilidad", []))
                ],
            })

    excluded_ids = {
        item["id"]
        for candidate in candidates
        for side in ("banco", "contabilidad")
        for item in candidate.get(side, [])
        if item.get("id")
    }
    candidates.extend(_same_day_group_candidates(bank_pending, books_pending, excluded_ids))

    bank_context = ((result.get("banco") or {}).get("reconocimiento") or {}).get("contexto") or {}
    ledger_context = ((result.get("libros") or {}).get("reconocimiento") or {}).get("contexto") or {}
    direction = "banco_mayor" if original is not None and original > 0 else (
        "banco_menor" if original is not None and original < 0 else "iguales" if original == 0 else "indeterminada"
    )
    currency = str(bank_context.get("moneda_codigo") or ledger_context.get("moneda_codigo") or "").upper()
    currency_prefix = "$" if currency == "USD" else "Q " if currency == "GTQ" else ""
    if residual is None:
        formatted_residual = "No disponible"
    else:
        residual_amount = Decimal(str(residual)).quantize(Decimal("0.01"))
        signed_amount = f"{abs(residual_amount):,.2f}"
        formatted_residual = f"-{currency_prefix}{signed_amount}" if residual_amount < 0 else f"{currency_prefix}{signed_amount}"
    bank_opening = _parse_decimal(bank_context.get("saldo_inicial"))
    books_opening = _parse_decimal(ledger_context.get("saldo_inicial"))
    bank_opening_evidence = bank_context.get("saldo_inicial_evidencia")
    books_opening_evidence = ledger_context.get("saldo_inicial_evidencia")

    def has_opening_evidence(evidence):
        return isinstance(evidence, dict) and any(
            evidence.get(key) not in (None, "")
            for key in ("archivo", "hoja", "fila", "fecha", "metodo")
        )

    opening_difference = (
        (bank_opening - books_opening).quantize(Decimal("0.01"))
        if bank_opening is not None
        and books_opening is not None
        and has_opening_evidence(bank_opening_evidence)
        and has_opening_evidence(books_opening_evidence)
        else None
    )
    movement_difference = (
        Decimal(bank_pending["neto"]) - Decimal(books_pending["neto"])
    ).quantize(Decimal("0.01"))
    breakdown_total = (
        (opening_difference + movement_difference).quantize(Decimal("0.01"))
        if opening_difference is not None else None
    )
    summary["explicacion_diferencia"] = {
        "version": 1,
        "diferencia_original": {
            "saldo_banco": summary.get("saldo_final_banco"),
            "saldo_contabilidad": summary.get("saldo_final_contabilidad"),
            "importe": summary.get("diferencia_original"),
            "importe_absoluto": str(abs(original)) if original is not None else None,
            "formula": "saldo_banco - saldo_contabilidad",
            "direccion": direction,
        },
        "residual": {
            "partidas_aplicadas": applied,
            "impacto_total_aplicado": str(applied_effect.quantize(Decimal("0.01"))),
            "importe": summary.get("diferencia_residual_pendiente"),
            "mensaje_sin_partidas": (
                f"No hay partidas explicativas aplicadas; la diferencia residual sigue siendo {formatted_residual}."
                if not applied and summary.get("diferencia_residual_pendiente") is not None else None
            ),
        },
        "partidas_explicativas": explanatory,
        "pendientes": {
            "banco": bank_pending,
            "contabilidad": books_pending,
            "diferencia_neta_movimientos": str(movement_difference),
        },
        "candidatos": candidates,
        "cobertura_y_saldos_iniciales": {
            "banco": {
                "cobertura": bank_context.get("cobertura_declarada"),
                "saldo_inicial": bank_context.get("saldo_inicial"),
                "evidencia": bank_context.get("saldo_inicial_evidencia"),
            },
            "contabilidad": {
                "cobertura": ledger_context.get("cobertura_declarada"),
                "saldo_inicial": ledger_context.get("saldo_inicial"),
                "evidencia": ledger_context.get("saldo_inicial_evidencia"),
            },
        },
        "diferencia_inicial": {
            "saldo_banco": str(bank_opening) if bank_opening is not None else None,
            "saldo_contabilidad": str(books_opening) if books_opening is not None else None,
            "importe": str(opening_difference) if opening_difference is not None else None,
            "evidencia_banco": bank_opening_evidence,
            "evidencia_contabilidad": books_opening_evidence,
            "origen_pendiente": (
                "Origen pendiente de revisar en el cierre anterior"
                if opening_difference is not None else None
            ),
        },
        "desglose_diferencia": {
            "diferencia_inicial": str(opening_difference) if opening_difference is not None else None,
            "diferencia_neta_movimientos": str(movement_difference),
            "total": str(breakdown_total) if breakdown_total is not None else None,
            "coincide_con_diferencia_original": (
                breakdown_total == original.quantize(Decimal("0.01"))
                if breakdown_total is not None and original is not None else False
            ),
        },
        "causa_determinada": bool(applied) and residual == 0 and not any(f["estado"] == "por_revisar" for f in result["hallazgos_conciliacion"]),
    }
    summary["cuadro_conciliacion"] = _reconciliation_adjustments(result)


def _job_period(job):
    value = job.get("periodo_sugerido")
    if not value:
        value = (job.get("resultado") or {}).get("contexto_resultado", {}).get("periodo")
    match = re.match(r"^(\d{4}-\d{2})", str(value or ""))
    return match.group(1) if match else None


def _historical_difference_evidence(result, scope, account, current_job_id=None):
    summary = result.get("resumen") or {}
    explanation = summary.get("explicacion_diferencia") or {}
    context = result.get("contexto_resultado") or {}
    current_period = _job_period({"periodo_sugerido": context.get("periodo")})
    if not current_period:
        return
    try:
        current_start, _, _, _ = _period_dates(current_period)
    except ValidationError:
        return
    previous_period = (current_start - timedelta(days=1)).strftime("%Y-%m")
    selected_account_id = str(account.get("id") or "")
    selected_currency = str(account.get("moneda_codigo") or "").upper()
    history_root = _scope_jobs_path(scope)
    review_path = history_root / "revisiones_cheques.json"
    if review_path.exists():
        review_document = _read_json(review_path)
        result["revisiones_cheques"] = [review for review in review_document.get("revisiones", [])
            if str(review.get("empresa_id")) == str(scope["company_id"])
            and review.get("pais_codigo") == scope["country_code"]
            and review.get("periodo") == current_period]
    related_jobs = []
    if history_root.exists():
        for metadata_path in history_root.glob("*/*/metadata.json"):
            try:
                saved_job = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if (
                saved_job.get("id") == current_job_id
                or saved_job.get("empresa_id") != scope.get("company_id")
                or saved_job.get("pais_codigo") != scope.get("country_code")
                or str(saved_job.get("cuenta_id") or "") != selected_account_id
                or str(saved_job.get("moneda_codigo") or "").upper() != selected_currency
                or saved_job.get("sustituido_por")
            ):
                continue
            saved_result = saved_job.get("resultado") or {}
            saved_bank_context = (
                ((saved_result.get("banco") or {}).get("reconocimiento") or {}).get("contexto") or {}
            )
            if str(saved_bank_context.get("moneda_codigo") or "").upper() != selected_currency:
                continue
            related_jobs.append((saved_job, saved_result, _job_period(saved_job)))

    # A stale consolidated list may still contain cheques already collected in
    # an earlier statement. Keep the exact, scoped bank evidence at the cutoff.
    result["cobros_bancarios_anteriores"] = []
    seen_collections = set()
    current_account = str((((result.get("banco") or {}).get("reconocimiento") or {}).get("contexto") or {}).get("cuenta_bancaria") or "")
    for saved_job, saved_result, period in sorted(related_jobs, key=lambda entry: str(entry[0].get("actualizado_en") or ""), reverse=True):
        saved_context = ((saved_result.get("banco") or {}).get("reconocimiento") or {}).get("contexto") or {}
        if not period or period >= current_period or not current_account or str(saved_context.get("cuenta_bancaria") or "") != current_account:
            continue
        for movement in saved_result.get("movimientos_banco", []):
            number = _cheque_identifier(movement.get("numero_cheque") or movement.get("referencia"))
            amount = _parse_decimal(movement.get("monto"))
            if movement.get("codigo_tt") != "CQ" or not number or amount is None or amount >= 0:
                continue
            source = movement.get("datos_originales") or {}
            key = (str(movement.get("fecha")), number, str(amount), source.get("archivo"), source.get("hoja"), movement.get("fila_origen"))
            if key in seen_collections:
                continue
            seen_collections.add(key)
            result["cobros_bancarios_anteriores"].append({"id": f"prior:{saved_job['id']}:{movement.get('fila_origen')}", "trabajo_id": saved_job["id"], "movimiento": movement})
    if result.get("movimientos_banco") is not None:
        _identify_historical_cheque_collections(result)
        _difference_explanation(result)
        summary = result.get("resumen") or {}
        explanation = summary.get("explicacion_diferencia") or {}

    previous_jobs = [
        saved_job for saved_job, _, period in related_jobs
        if period == previous_period
        and saved_job.get("estado") in ("finalizado_con_pendientes", "finalizado", "aprobado")
    ]
    previous_jobs.sort(
        key=lambda job: (str(job.get("finalizado_en") or job.get("actualizado_en") or ""), str(job.get("id") or "")),
        reverse=True,
    )
    previous = previous_jobs[0] if previous_jobs else None
    explanation["conciliacion_anterior"] = ({
        "id": previous.get("id"),
        "periodo": previous_period,
        "titulo": previous.get("titulo") or f"Conciliación de {previous_period}",
    } if previous else None)
    opening_difference = explanation.get("diferencia_inicial") or {}
    if opening_difference.get("importe") is not None:
        opening_difference["origen_pendiente"] = (
            None if previous else "Origen pendiente de revisar en el cierre anterior"
        )

    later_bank_movements = []
    seen_sources = set()
    for saved_job, saved_result, period in related_jobs:
        if not period or period <= current_period:
            continue
        bank = saved_result.get("banco") or {}
        for movement in bank.get("movimientos", []):
            movement_date = str(movement.get("fecha") or "")
            if movement_date[:7] <= current_period:
                continue
            references = _movement_references(movement)
            amount = _parse_decimal(movement.get("monto"))
            if not references or amount is None:
                continue
            original = movement.get("datos_originales") or {}
            source = (
                movement_date,
                tuple(sorted(references)),
                str(amount),
                original.get("archivo"),
                original.get("hoja"),
                movement.get("fila_origen"),
            )
            if source in seen_sources:
                continue
            seen_sources.add(source)
            later_bank_movements.append({
                "fecha": movement_date,
                "referencias": references,
                "monto": amount,
                "periodo": period,
                "evidencia": {
                    "archivo": original.get("archivo"),
                    "hoja": original.get("hoja"),
                    "fila": movement.get("fila_origen"),
                },
                "movimiento": movement,
            })

    pending_books = explanation.get("pendientes", {}).get("contabilidad", {}).get("movimientos", [])
    for item in pending_books:
        movement = item.get("movimiento") or {}
        item["reflejado_en_periodo_posterior"] = None
        references = _movement_references(movement)
        amount = _parse_decimal(movement.get("monto"))
        if not references or amount is None:
            continue
        matches = [
            bank_item for bank_item in later_bank_movements
            if references & bank_item["referencias"] and amount == bank_item["monto"]
        ]
        matching_books = [
            candidate for candidate in pending_books
            if _parse_decimal((candidate.get("movimiento") or {}).get("monto")) == amount
            and references & _movement_references(candidate.get("movimiento") or {})
        ]
        if len(matches) == 1 and len(matching_books) == 1:
            bank_item = matches[0]
            item["reflejado_en_periodo_posterior"] = {
                "estado": "Reflejado en el banco en un período posterior",
                "fecha": bank_item["fecha"],
                "periodo": bank_item["periodo"],
                "referencia": sorted(references & bank_item["referencias"])[0],
                "importe_con_signo": str(bank_item["monto"]),
                "evidencia": bank_item["evidencia"],
            }


def _validate_job_account(scope, job, requested_account_id=None, validate_result=True):
    account_id = str(job.get("cuenta_id") or "").strip()
    if not account_id:
        raise ValidationError({"cuenta_id": "El trabajo no tiene una cuenta elegida. Conserva los documentos y vuelve a analizarlos después de seleccionarla."})
    if requested_account_id and str(requested_account_id).strip() != account_id:
        raise ValidationError({"cuenta_id": "No se puede reasignar un resultado calculado a otra cuenta. Selecciona la cuenta original o inicia un análisis nuevo."})
    try:
        UUID(account_id)
    except ValueError as exc:
        raise ValidationError({"cuenta_id": "El identificador de cuenta del trabajo no es válido."}) from exc

    try:
        with connection.cursor() as cursor:
            account = _authorized_account(cursor, scope, account_id)
            available_accounts = _authorized_accounts(cursor, scope)
    except DatabaseError as exc:
        raise DatabaseUnavailable() from exc
    diagnostics = []
    suggestion = job.get("vinculacion_cuenta")
    if validate_result:
        diagnostics, suggestion = _validate_account_result(
            account,
            available_accounts,
            job.get("resultado") or {},
            scope["country_code"],
        )
        if diagnostics:
            raise ValidationError({
                "cuenta_id": diagnostics[0]["mensaje"],
                "diagnosticos": diagnostics,
            })
    return account, suggestion


def _normalize_job_identity(job):
    result = job.setdefault("resultado", {})
    context = dict(result.get("contexto_resultado") or {})
    selected = job.get("cuenta_seleccionada") or {}
    bank_context = ((result.get("banco") or {}).get("reconocimiento") or {}).get("contexto") or {}
    period = bank_context.get("periodo_declarado") or context.get("periodo") or job.get("periodo_sugerido")
    if selected.get("banco"):
        context["banco"] = selected["banco"]
    if selected.get("numero"):
        context["cuenta"] = str(selected["numero"])
        context["cuenta_operativa"] = str(selected["numero"])
    if selected.get("moneda_codigo"):
        context["moneda"] = selected["moneda_codigo"]
    if period:
        context["periodo"] = str(period)[:7]
    name = job.get("nombre") or context.get("nombre_conciliacion") or ""
    period_text = str(context.get("periodo") or "Período por confirmar")
    if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period_text):
        months = ("Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre")
        period_text = f"{months[int(period_text[5:7]) - 1]} {period_text[:4]}"
    job["titulo"] = name or " · ".join((context.get("banco") or "Banco por confirmar", context.get("cuenta") or "Cuenta por confirmar", period_text))
    result["contexto_resultado"] = context
    return context


def _job_response(job_dir, job, *, summary_only=False):
    _normalize_job_identity(job)
    result = job.get("resultado") or {}
    summary = result.get("resumen") or {}
    applied = (summary.get("explicacion_diferencia") or {}).get("residual", {}).get("partidas_aplicadas", [])
    if not summary_only and any(item.get("tipo") == "cheque_historico_cobrado" for item in applied):
        # Older results included cleared cheques in the balance adjustment.
        # Rebuild the displayed breakdown from the saved movement evidence.
        _difference_explanation(result)
    if not summary_only:
        physical_controls = cheque_custody.controls(result)
        if physical_controls:
            result["control_cheques_fisicos"] = physical_controls
        else:
            result.pop("control_cheques_fisicos", None)
    result_context = result.get("contexto_resultado", {})
    if not isinstance(result_context, dict):
        result_context = {}
    normalized_context = dict(result_context)
    country = job.get("pais_codigo")
    account = normalized_context.get("cuenta") or normalized_context.get("numero_cuenta")
    currency = normalized_context.get("moneda") or normalized_context.get("moneda_codigo")
    canonical_gt = CUENTAS_GT_CONFIRMADAS.get(str(account).strip()) if country == "GT" else None
    if canonical_gt:
        normalized_context["banco"] = canonical_gt[0]
        normalized_context["cuenta"] = str(account).strip()
        normalized_context["moneda"] = canonical_gt[2]
    if country == "GT" and account == "0040040592":
        normalized_context["banco"] = "Banco Industrial"
        normalized_context["cuenta"] = "0040040592"
        normalized_context["moneda"] = "GTQ"
    elif currency == "GTQ":
        normalized_context["moneda"] = "GTQ"
    response = {
        "id": job["id"],
        "estado": job["estado"],
        "progreso": job["progreso"],
        "periodo_sugerido": normalized_context.get("periodo") or job.get("periodo_sugerido"),
        "cuenta_sugerida": job.get("cuenta_sugerida"),
        "cuenta_id": job.get("cuenta_id"),
        "cuenta_seleccionada": job.get("cuenta_seleccionada"),
        "vinculacion_cuenta": job.get("vinculacion_cuenta"),
        "banco_id": job.get("banco_id"),
        "pais_codigo": job.get("pais_codigo"),
        "empresa_id": job.get("empresa_id"),
        "contexto": normalized_context,
        "titulo": job.get("titulo"),
        "nombre": job.get("nombre") or normalized_context.get("nombre_conciliacion") or "",
        "originales_disponibles": (job_dir / "originales").exists() and any((job_dir / "originales").iterdir()),
        "version": job.get("version", 1),
        "version_de": job.get("version_de"),
        "sustituido_por": job.get("sustituido_por"),
        "finalizado_en": job.get("finalizado_en"),
        "responsable": job.get("responsable"),
        "responsable_nombre": job.get("responsable_nombre"),
        "es_borrador": job["estado"] in ("analizando", "recibiendo", "fallido", "preparado", "requiere_aclaraciones"),
        "archivos": job["archivos"],
        "resultado": result,
        "diagnosticos": result.get("diagnosticos", []),
        "creado_en": job["creado_en"],
        "actualizado_en": job["actualizado_en"],
    }


    if summary_only:
        response.pop("resultado", None)
        response.pop("diagnosticos", None)
    return response


def _database_saved_jobs(scope, account_id="", bank_id="", job_id="", *, summary_only=False):
    query = """
        SELECT t.id::text, t.empresa_id::text, t.pais_codigo, t.usuario_creador_id::text,
               t.banco_id::text, t.cuenta_id::text, t.moneda_codigo,
               to_char(t.periodo_sugerido, 'YYYY-MM'), t.estado, t.responsable_nombre,
               t.version, t.progreso, t.resultado, t.creado_en, t.actualizado_en,
               (SELECT jsonb_build_object('id', c.id::text, 'banco_id', c.banco_id::text,
                   'banco', b.nombre, 'numero', c.numero, 'alias', c.alias, 'moneda_codigo', c.moneda_codigo)
                FROM contared.cuentas_bancarias c JOIN contared.bancos b ON b.id=c.banco_id
                WHERE c.id=t.cuenta_id AND c.empresa_id=t.empresa_id AND c.pais_codigo=t.pais_codigo)
        FROM contared.trabajos_conciliacion_directa t
        WHERE t.empresa_id::text=%s AND t.pais_codigo=%s
          AND estado IN ('finalizado','finalizado_con_pendientes','aprobado')
    """
    if summary_only:
        lightweight_result = "jsonb_build_object('contexto_resultado', t.resultado->'contexto_resultado', 'banco', jsonb_build_object('reconocimiento', jsonb_build_object('contexto', t.resultado#>'{banco,reconocimiento,contexto}')))"
        query = query.replace("t.version, t.progreso, t.resultado, t.creado_en", f"t.version, t.progreso, {lightweight_result}, t.creado_en")
    params = [str(scope["company_id"]), scope["country_code"]]
    for column, value in (("cuenta_id", account_id), ("banco_id", bank_id), ("id", job_id)):
        if value:
            query += f" AND t.{column}::text=%s"
            params.append(str(value))
    query += " ORDER BY actualizado_en DESC, id DESC"
    try:
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            rows = cursor.fetchall()
    except DatabaseError as exc:
        raise DatabaseUnavailable() from exc
    jobs = []
    for row in rows:
        result = row[12] or {}
        if isinstance(result, str):
            result = json.loads(result)
        selected = row[15] if len(row) > 15 else None
        if isinstance(selected, str):
            selected = json.loads(selected)
        context = result.get("contexto_resultado") or {}
        created = row[13].isoformat() if hasattr(row[13], "isoformat") else str(row[13] or "")
        updated = row[14].isoformat() if hasattr(row[14], "isoformat") else str(row[14] or "")
        jobs.append({
            "id": row[0], "empresa_id": row[1], "pais_codigo": row[2], "usuario_creador_id": row[3],
            "banco_id": row[4], "cuenta_id": row[5], "moneda_codigo": row[6], "periodo_sugerido": row[7],
            "estado": row[8], "responsable_nombre": row[9], "version": row[10], "progreso": row[11] or [],
            "resultado": result, "creado_en": created, "actualizado_en": updated, "finalizado_en": updated,
            "archivos": [], "nombre": context.get("nombre_conciliacion") or "",
            "titulo": context.get("nombre_conciliacion") or " · ".join(str(value) for value in (context.get("banco"), context.get("cuenta"), row[7]) if value),
            "recuperado_de_base": True,
            "cuenta_seleccionada": selected,
        })
    return jobs


def _load_persisted_job(scope, job_id):
    job_dir = _job_path(scope, job_id)
    metadata = job_dir / "metadata.json"
    if metadata.exists():
        return job_dir, _read_json(metadata)
    matches = _database_saved_jobs(scope, job_id=str(job_id))
    if not matches:
        raise NotFound("La conciliación no existe en el ámbito seleccionado.")
    job = matches[0]
    job_dir.mkdir(parents=True, exist_ok=True)
    _write_json(metadata, job)
    return job_dir, job


class DirectReconciliationListCreateView(APIView):
    parser_classes = [MultiPartParser, FormParser]

    def get(self, request):
        scope = _access(request)
        root = _scope_jobs_path(scope)
        cuenta_id = request.query_params.get("cuenta_id", "").strip()
        banco_id = request.query_params.get("banco_id", "").strip()
        jobs = []
        compact = request.query_params.get("resumen") == "true"
        if root.exists():
            for metadata in sorted(root.glob("*/*/metadata.json"), reverse=True):
                try:
                    job = json.loads(metadata.read_text(encoding="utf-8"))
                    if (
                        job.get("empresa_id") != scope["company_id"]
                        or job.get("pais_codigo") != scope["country_code"]
                    ):
                        continue
                    if cuenta_id and job.get("cuenta_id") != cuenta_id:
                        continue
                    if banco_id and job.get("banco_id") != banco_id:
                        continue
                    if request.query_params.get("historial") == "true":
                        if job.get("estado") not in ("finalizado_con_pendientes", "finalizado", "aprobado"):
                            continue
                    jobs.append(_job_response(metadata.parent, job, summary_only=compact))
                except (json.JSONDecodeError, OSError):
                    continue
        if request.query_params.get("historial") == "true":
            local_ids = {str(item["id"]) for item in jobs}
            database_jobs = _database_saved_jobs(scope, account_id=cuenta_id, bank_id=banco_id, **({"summary_only": True} if compact else {}))
            for saved_job in database_jobs:
                if str(saved_job["id"]) not in local_ids:
                    jobs.append(_job_response(_job_path(scope, saved_job["id"], restore_remote=False), saved_job, summary_only=compact))
        jobs.sort(key=lambda item: str(item.get("finalizado_en") or item.get("creado_en") or ""), reverse=True)
        return Response({"trabajos": jobs})

    def post(self, request):
        scope = _writer_access(request)
        country = request.data.get("pais_codigo", scope["country_code"])
        if country != scope["country_code"] or country not in ("GT", "SV"):
            raise ValidationError({"pais_codigo": "El país seleccionado no está autorizado para la sesión."})
        account_id = str(request.data.get("cuenta_id") or "").strip()
        if not account_id:
            raise ValidationError({"cuenta_id": "Elige una cuenta autorizada antes de iniciar el análisis."})
        try:
            UUID(account_id)
        except ValueError as exc:
            raise ValidationError({"cuenta_id": "El identificador de cuenta no es válido."}) from exc
        try:
            with connection.cursor() as cursor:
                selected_account = _authorized_account(cursor, scope, account_id)
                available_accounts = _authorized_accounts(cursor, scope)
        except DatabaseError as exc:
            raise DatabaseUnavailable() from exc
        requested_period = request.data.get("periodo")
        if _is_cuscatlan_account(selected_account):
            if not requested_period:
                raise ValidationError({"periodo": "Selecciona el mes y año a conciliar para Banco Cuscatlán."})
            _period_dates(requested_period)
        else:
            requested_period = None
        uploads = request.FILES.getlist("files")
        if not uploads:
            raise ValidationError({"files": "Adjunta al menos un documento."})
        if len(uploads) > 20:
            raise ValidationError({"files": "Máximo 20 documentos por trabajo."})
        job_id = str(uuid4())
        job_dir = _job_path(scope, job_id)
        originals = job_dir / "originales"
        originals.mkdir(parents=True)
        uploaded = []
        try:
            for upload in uploads:
                if not upload.name.lower().endswith((".xlsx", ".xls")):
                    raise ValidationError({"files": "Todos los documentos deben ser .xlsx o .xls."})
                if upload.size > 10 * 1024 * 1024:
                    raise ValidationError({"files": "Cada documento debe pesar máximo 10 MiB."})
                content = upload.read()
                destination = originals / Path(upload.name).name
                destination.write_bytes(content)
                uploaded.append({
                    "nombre": upload.name,
                    "tamano_bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "estado": "recibido",
                })
        except Exception:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        job = {
            "id": job_id,
            "empresa_id": scope["company_id"],
            "pais_codigo": country,
            "usuario_creador_id": scope["user_id"],
            "cuenta_id": selected_account["id"],
            "banco_id": selected_account["banco_id"],
            "moneda_codigo": selected_account["moneda_codigo"],
            "cuenta_seleccionada": selected_account,
            "estado": "analizando",
            "progreso": [
                {"etapa": "recibiendo", "estado": "completo"},
                {"etapa": "leyendo", "estado": "en_curso"},
                {"etapa": "identificando", "estado": "pendiente"},
                {"etapa": "comparando", "estado": "pendiente"},
                {"etapa": "preparando_informe", "estado": "pendiente"},
            ],
            "archivos": uploaded,
            "creado_en": now,
            "actualizado_en": now,
        }
        try:
            resultado = _analyze_files(job_dir, country, period=requested_period)
            account_diagnostics, account_link = _validate_account_result(
                selected_account,
                available_accounts,
                resultado,
                country,
            )
            resultado["diagnosticos"].extend(account_diagnostics)
            _historical_difference_evidence(
                resultado, scope, selected_account, current_job_id=job_id
            )
            estado = "preparado" if resultado["banco"] and resultado["libros"] and not resultado["diagnosticos"] else "requiere_aclaraciones"
            context = resultado["banco"]["reconocimiento"]["contexto"] if resultado["banco"] else {}
            job["estado"] = estado
            job["periodo_sugerido"] = (
                str(requested_period) if requested_period else context.get("periodo_declarado")
            )
            job["resultado"] = resultado
            job["vinculacion_cuenta"] = account_link
            job["progreso"] = [
                {"etapa": "recibiendo", "estado": "completo"},
                {"etapa": "leyendo", "estado": "completo"},
                {"etapa": "identificando", "estado": "completo"},
                {"etapa": "comparando", "estado": "completo"},
                {"etapa": "preparando_informe", "estado": "completo"},
            ]
        except Exception as exc:
            job["estado"] = "fallido"
            job["resultado"] = {"diagnosticos": [{"codigo": "analisis_fallido", "mensaje": str(exc)}]}
            job["progreso"] = [
                {"etapa": "recibiendo", "estado": "completo"},
                {"etapa": "leyendo", "estado": "fallido"},
                {"etapa": "identificando", "estado": "pendiente"},
                {"etapa": "comparando", "estado": "pendiente"},
                {"etapa": "preparando_informe", "estado": "pendiente"},
            ]
        job["actualizado_en"] = now
        _write_json(job_dir / "metadata.json", job)
        return Response(_job_response(job_dir, job), status=201)


class DirectReconciliationDetailView(APIView):
    def get(self, request, job_id):
        scope = _access(request)
        job_dir, job = _load_persisted_job(scope, job_id)
        requested_account_id = request.query_params.get("cuenta_id")
        if requested_account_id and requested_account_id != job.get("cuenta_id"):
            raise ValidationError({"cuenta_id": "El trabajo no pertenece a la cuenta solicitada."})
        result = job.get("resultado") or {}
        if result.get("resumen") and result.get("proceso_conciliacion"):
            result_context = result.setdefault("contexto_resultado", {})
            if isinstance(result_context, dict):
                result_context.setdefault("periodo", job.get("periodo_sugerido"))
            _difference_explanation(result)
            account = job.get("cuenta_seleccionada") or {
                "id": job.get("cuenta_id"),
                "moneda_codigo": job.get("moneda_codigo"),
            }
            _historical_difference_evidence(result, scope, account, current_job_id=job_id)
        return Response(_job_response(job_dir, job))

    def post(self, request, job_id):
        scope = _writer_access(request)
        job_dir = _job_path(scope, job_id)
        if request.data.get("accion") in ("ubicacion_cheque", "comentario_depositos_solo_banco"):
            job_dir, _ = _load_persisted_job(scope, job_id)
        if not job_dir.exists():
            raise NotFound("El trabajo de conciliación no existe.")
        job = _read_json(job_dir / "metadata.json")
        action = str(request.data.get("accion", "")).strip()
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()

        if action == "ubicacion_cheque":
            metadata = job_dir / "metadata.json"
            original_job = None
            written = False
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [str(job_id)])
                    job = _read_json(metadata)
                    if not job.get("cuenta_id") or str(request.data.get("cuenta_id")) != str(job["cuenta_id"]):
                        raise ValidationError({"cuenta_id": "El trabajo no pertenece a la cuenta solicitada."})
                    original_job = json.loads(json.dumps(job, ensure_ascii=False))
                    result = job.get("resultado") or {}
                    try:
                        cheque_custody.update(result, request.data.get("cheque_id"), request.data.get("ubicacion"), scope["country_code"], scope, now)
                    except ValueError as exc:
                        raise ValidationError({"ubicacion": str(exc)}) from exc
                    job["resultado"] = result
                    job["actualizado_en"] = now
                    cursor.execute("SELECT set_config('contared.actor_id', %s, true)", [scope["user_id"]])
                    cursor.execute("""UPDATE contared.trabajos_conciliacion_directa
                        SET resultado=%s::jsonb, actualizado_en=NOW()
                        WHERE id=%s AND empresa_id=%s AND pais_codigo=%s AND cuenta_id=%s""",
                        [json.dumps(result, ensure_ascii=False), job_id, scope["company_id"], scope["country_code"], job["cuenta_id"]])
                    _write_json(metadata, job)
                    written = True
            except DatabaseError as exc:
                if written:
                    _write_json(metadata, original_job)
                raise DatabaseUnavailable() from exc
            except OSError as exc:
                raise ValidationError({"detail": "No se pudo guardar la ubicación del cheque."}) from exc
            return Response(_job_response(job_dir, job))

        if action == "comentario_depositos_solo_banco":
            metadata = job_dir / "metadata.json"
            original_job = None
            written = False
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [str(job_id)])
                    job = _read_json(metadata)
                    if not job.get("cuenta_id") or str(request.data.get("cuenta_id")) != str(job["cuenta_id"]):
                        raise ValidationError({"cuenta_id": "El trabajo no pertenece a la cuenta solicitada."})
                    original_job = json.loads(json.dumps(job, ensure_ascii=False))
                    result = job.get("resultado") or {}
                    try:
                        _set_bank_only_deposit_comment(result, request.data.get("comentario", ""), scope, now)
                    except ValueError as exc:
                        raise ValidationError({"comentario": str(exc)}) from exc
                    job["resultado"] = result
                    job["actualizado_en"] = now
                    cursor.execute("SELECT set_config('contared.actor_id', %s, true)", [scope["user_id"]])
                    cursor.execute("""UPDATE contared.trabajos_conciliacion_directa
                        SET resultado=%s::jsonb, actualizado_en=NOW()
                        WHERE id=%s AND empresa_id=%s AND pais_codigo=%s AND cuenta_id=%s""",
                        [json.dumps(result, ensure_ascii=False), job_id, scope["company_id"], scope["country_code"], job["cuenta_id"]])
                    _write_json(metadata, job)
                    written = True
            except DatabaseError as exc:
                if written:
                    _write_json(metadata, original_job)
                raise DatabaseUnavailable() from exc
            except OSError as exc:
                raise ValidationError({"detail": "No se pudo guardar el comentario."}) from exc
            return Response(_job_response(job_dir, job))

        if action == "vincular_numero":
            if scope.get("role") != "administrador":
                raise PermissionDenied("Solo un administrador puede confirmar el vínculo del número completo.")
            account, suggestion = _validate_job_account(
                scope,
                job,
                request.data.get("cuenta_id"),
            )
            if not suggestion:
                if account.get("numero_completo_verificado"):
                    return Response(_job_response(job_dir, job))
                raise ValidationError({"cuenta_id": "No hay una coincidencia única de número completo para confirmar."})
            full_number = suggestion["numero_completo"]
            ending = suggestion["terminacion"]
            if scope["country_code"] != "SV" or len(full_number) <= 4 or not full_number.endswith(ending):
                raise ValidationError({"cuenta_id": "El número detectado no puede vincularse con seguridad a esta terminación."})
            original_job = json.loads(json.dumps(job, ensure_ascii=False))
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT set_config('contared.actor_id', %s, true)", [scope["user_id"]])
                        cursor.execute(
                            """
                            SELECT id::text,banco_id::text,numero,alias,moneda_codigo,numero_terminacion
                            FROM contared.cuentas_bancarias
                            WHERE id=%s AND empresa_id=%s AND pais_codigo='SV' AND activa IS TRUE
                            FOR UPDATE
                            """,
                            [account["id"], scope["company_id"]],
                        )
                        current = cursor.fetchone()
                        if current is None:
                            raise ValidationError({"cuenta_id": "La cuenta dejó de estar activa o ya no pertenece al ámbito autorizado."})
                        current_ending = _account_digits(current[5]) or _account_digits(current[2])
                        if len(current_ending) != 4 or not full_number.endswith(current_ending):
                            raise ValidationError({"cuenta_id": "La terminación operativa ya no coincide con el número detectado."})
                        cursor.execute(
                            """
                            SELECT id::text FROM contared.cuentas_bancarias
                            WHERE empresa_id=%s AND pais_codigo='SV' AND banco_id=%s
                              AND moneda_codigo=%s AND btrim(numero)=btrim(%s) AND id<>%s
                            LIMIT 1
                            """,
                            [scope["company_id"], current[1], current[4], full_number, account["id"]],
                        )
                        duplicate = cursor.fetchone()
                        if duplicate:
                            raise ValidationError({
                                "cuenta_id": "Ya existe otra cuenta operativa con ese número completo. No se creó un duplicado; selecciona la cuenta existente e inicia un análisis nuevo."
                            })
                        cursor.execute(
                            """
                            UPDATE contared.cuentas_bancarias
                            SET numero=%s,numero_terminacion=%s,numero_completo_verificado=true,
                                incorporacion_provisional=false
                            WHERE id=%s AND empresa_id=%s AND pais_codigo='SV'
                            """,
                            [full_number, current_ending, account["id"], scope["company_id"]],
                        )
                    account["numero"] = full_number
                    account["numero_terminacion"] = current_ending
                    account["numero_completo_verificado"] = True
                    account["incorporacion_provisional"] = False
                    job["cuenta_seleccionada"] = account
                    job["vinculacion_cuenta"] = None
                    job["resultado"]["contexto_resultado"]["cuenta_operativa"] = full_number
                    job["actualizado_en"] = now
                    _write_json(job_dir / "metadata.json", job)
            except DatabaseError as exc:
                _write_json(job_dir / "metadata.json", original_job)
                raise DatabaseUnavailable() from exc
            except OSError as exc:
                _write_json(job_dir / "metadata.json", original_job)
                raise ValidationError({"detail": "No se pudo guardar el vínculo; el cambio en la cuenta se revirtió."}) from exc
            return Response(_job_response(job_dir, job))

        if action == "resolver_hallazgo":
            metadata = job_dir / "metadata.json"
            original_job = None
            written = False
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [str(job_id)])
                    job = _read_json(metadata)
                    if not job.get("cuenta_id") or str(request.data.get("cuenta_id")) != str(job["cuenta_id"]):
                        raise ValidationError({"cuenta_id": "El trabajo no pertenece a la cuenta solicitada."})
                    original_job = json.loads(json.dumps(job, ensure_ascii=False))
                    result = job.get("resultado") or {}
                    try:
                        review_finding(result, request.data.get("hallazgo_id"), request.data.get("huella"),
                            request.data.get("resolucion"), request.data.get("banco_id"), request.data.get("motivo"), scope, now)
                    except ValueError as exc:
                        raise ValidationError({"hallazgo": str(exc)}) from exc
                    _difference_explanation(result)
                    residual = result["resumen"].get("diferencia_residual_pendiente")
                    has_pending = any(f["estado"] == "por_revisar" for f in result.get("hallazgos_conciliacion", []))
                    if job.get("estado") in ("finalizado", "finalizado_con_pendientes"):
                        job["estado"] = "finalizado_con_pendientes" if has_pending or _parse_decimal(residual) != 0 else "finalizado"
                    job["actualizado_en"] = now
                    cursor.execute("SELECT set_config('contared.actor_id', %s, true)", [scope["user_id"]])
                    cursor.execute("""UPDATE contared.trabajos_conciliacion_directa
                        SET resultado=%s::jsonb, diferenciado_residual=%s, estado=%s, actualizado_en=NOW()
                        WHERE id=%s AND empresa_id=%s AND pais_codigo=%s""",
                        [json.dumps(result, ensure_ascii=False), residual, job.get("estado"), job_id, scope["company_id"], scope["country_code"]])
                    _write_json(metadata, job)
                    written = True
            except DatabaseError as exc:
                if written:
                    _write_json(metadata, original_job)
                raise DatabaseUnavailable() from exc
            except OSError as exc:
                raise ValidationError({"detail": "No se pudo guardar la revisión del hallazgo."}) from exc
            return Response(_job_response(job_dir, job))

        if action == "confirmar_revision":
            metadata = job_dir / "metadata.json"
            original_job = None
            written = False
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [str(job_id)])
                    job = _read_json(metadata)
                    if not job.get("cuenta_id") or str(request.data.get("cuenta_id")) != str(job["cuenta_id"]):
                        raise ValidationError({"cuenta_id": "El trabajo no pertenece a la cuenta solicitada."})
                    result = job.get("resultado") or {}
                    diagnostics = result.get("diagnosticos") or []
                    index = request.data.get("indice")
                    if type(index) is not int or not 0 <= index < len(diagnostics):
                        raise ValidationError({"observacion": "La observación ya no está disponible."})
                    diagnostic = diagnostics[index]
                    if diagnostic.get("codigo") != request.data.get("codigo") or diagnostic.get("codigo") not in (
                        "exclusiones_requeridas", "errores_estado_bancario",
                        "errores_mayor_contable", "cuenta_numero_incompatible",
                    ):
                        raise ValidationError({"observacion": "Esta observación requiere otro tipo de revisión."})
                    if diagnostic.get("revision_confirmada"):
                        return Response(_job_response(job_dir, job))
                    original_job = json.loads(json.dumps(job, ensure_ascii=False))
                    diagnostic["revision_confirmada"] = {
                        "usuario_id": scope["user_id"],
                        "usuario_nombre": scope.get("user_name"),
                        "confirmado_en": now,
                    }
                    cursor.execute("SELECT set_config('contared.actor_id', %s, true)", [scope["user_id"]])
                    cursor.execute(
                        """
                        UPDATE contared.trabajos_conciliacion_directa
                        SET resultado=%s::jsonb, actualizado_en=NOW()
                        WHERE id=%s AND empresa_id=%s AND pais_codigo=%s
                        """,
                        [json.dumps(result, ensure_ascii=False), job_id, scope["company_id"], scope["country_code"]],
                    )
                    _write_json(metadata, job)
                    written = True
            except DatabaseError as exc:
                if written:
                    _write_json(metadata, original_job)
                raise DatabaseUnavailable() from exc
            except OSError as exc:
                raise ValidationError({"detail": "No se pudo guardar la confirmación de revisión."}) from exc
            return Response(_job_response(job_dir, job))

        if action == "resolver_cierre":
            original_job = json.loads(json.dumps(job, ensure_ascii=False))
            result = job.get("resultado") or {}
            diagnostics = result.get("diagnosticos") or []
            closure = result.get("resumen", {}).get("cierre_bancario") if isinstance(result.get("resumen"), dict) else None
            pending = next(
                (item for item in diagnostics
                 if item.get("codigo") == "cobertura_bancaria_incierta"
                 and not item.get("resuelto")),
                None,
            )
            if pending is None and isinstance(closure, dict) and closure.get("estado") == "resuelto":
                return Response(_job_response(job_dir, job))
            if pending is None:
                raise ValidationError({"cierre": "El análisis no tiene pendiente el aviso de cierre bancario."})
            method = str(request.data.get("tipo") or "").strip()
            if method not in ("confirmar", "manual"):
                raise ValidationError({"tipo": "Selecciona Confirmar saldo o Ingresar saldo manual."})
            summary = result.get("resumen") or {}
            detected = _parse_decimal(summary.get("saldo_final_banco_detectado", summary.get("saldo_final_banco")))
            if method == "confirmar":
                confirmed = detected
                reason = "El usuario verificó el último Saldo Real como saldo de cierre del período."
            else:
                confirmed = _parse_decimal(request.data.get("saldo_confirmado"))
                reason = str(request.data.get("motivo") or "").strip()
                if not reason:
                    raise ValidationError({"motivo": "El motivo es obligatorio para ingresar un saldo manual."})
                if len(reason) > 1000:
                    raise ValidationError({"motivo": "El motivo no puede superar 1,000 caracteres."})
                account_currency = str(job.get("moneda_codigo") or (job.get("cuenta_seleccionada") or {}).get("moneda_codigo") or "").upper()
                request_currency = str(request.data.get("moneda") or account_currency).upper()
                if account_currency and request_currency != account_currency:
                    raise ValidationError({"moneda": "El saldo debe ingresarse en la moneda de la cuenta."})
            resolution = _apply_closure_resolution(
                result,
                method=method,
                confirmed_balance=confirmed,
                reason=reason,
                scope=scope,
                resolved_at=now,
            )
            job["resultado"] = result
            job["actualizado_en"] = now
            if job.get("estado") == "requiere_aclaraciones":
                remaining = [item for item in result.get("diagnosticos", []) if not item.get("resuelto")]
                if not remaining:
                    job["estado"] = "preparado"
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT set_config('contared.actor_id', %s, true)", [scope["user_id"]])
                        cursor.execute(
                            """
                            UPDATE contared.trabajos_conciliacion_directa
                            SET estado=%s, resultado=%s::jsonb, diferenciado_residual=%s,
                                actualizado_en=NOW()
                            WHERE id=%s AND empresa_id=%s AND pais_codigo=%s
                            """,
                            [
                                job.get("estado"), json.dumps(result, ensure_ascii=False),
                                str(result.get("resumen", {}).get("diferencia_residual_pendiente") or ""),
                                job_id, scope["company_id"], scope["country_code"],
                            ],
                        )
                    _write_json(job_dir / "metadata.json", job)
            except DatabaseError as exc:
                _write_json(job_dir / "metadata.json", original_job)
                raise DatabaseUnavailable() from exc
            except OSError as exc:
                _write_json(job_dir / "metadata.json", original_job)
                raise ValidationError({"detail": "No se pudo guardar la resolución del cierre."}) from exc
            return Response(_job_response(job_dir, job))

        if action == "finalizar":
            name_value = request.data.get("nombre", "")
            if not isinstance(name_value, str) or len(name_value.strip()) > 120:
                raise ValidationError({"nombre": "El nombre debe ser texto de hasta 120 caracteres."})
            name = " ".join(name_value.split())
            original_job = json.loads(json.dumps(job, ensure_ascii=False))
            account, suggestion = _validate_job_account(
                scope,
                job,
                request.data.get("cuenta_id"),
            )
            if job.get("estado") in ("finalizado_con_pendientes", "finalizado", "aprobado"):
                return Response(_job_response(job_dir, job))
            contexto = job.get("resultado", {}).get("contexto_resultado", {})
            job["cuenta_id"] = account["id"]
            job["banco_id"] = account["banco_id"]
            job["moneda_codigo"] = account["moneda_codigo"]
            job["cuenta_seleccionada"] = account
            job["vinculacion_cuenta"] = suggestion
            contexto["cuenta_operativa"] = str(account["numero"])
            contexto["moneda"] = account["moneda_codigo"]
            contexto["nombre_conciliacion"] = name
            job["nombre"] = name
            job.setdefault("resultado", {})["contexto_resultado"] = contexto
            resumen = job.get("resultado", {}).get("resumen", {})
            residual = resumen.get("diferencia_residual_pendiente")
            residual_amount = _parse_decimal(residual)
            pending_findings = any(f["estado"] == "por_revisar" for f in job.get("resultado", {}).get("hallazgos_conciliacion", []))
            job["estado"] = "finalizado_con_pendientes" if residual_amount is None or residual_amount != 0 or pending_findings else "finalizado"
            job["responsable"] = scope["user_id"]
            job["responsable_nombre"] = scope.get("user_name")
            job["finalizado_en"] = now
            job["actualizado_en"] = now
            contexto = _normalize_job_identity(job)
            job["periodo_sugerido"] = contexto.get("periodo") or job.get("periodo_sugerido")
            periodo_db = job.get("periodo_sugerido")
            if isinstance(periodo_db, str) and len(periodo_db) == 7:
                periodo_db = f"{periodo_db}-01"
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute(
                            """
                            INSERT INTO contared.trabajos_conciliacion_directa
                              (id,empresa_id,pais_codigo,usuario_creador_id,banco_id,cuenta_id,
                               moneda_codigo,periodo_sugerido,estado,estado_historial,
                               responsable_nombre,version,diferenciado_residual,vinculacion_estado,
                               progreso,resultado,actualizado_en)
                            VALUES
                              (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,NOW())
                            ON CONFLICT (id) DO UPDATE SET
                              banco_id=EXCLUDED.banco_id,
                              cuenta_id=EXCLUDED.cuenta_id,
                              moneda_codigo=EXCLUDED.moneda_codigo,
                              periodo_sugerido=EXCLUDED.periodo_sugerido,
                              estado=EXCLUDED.estado,
                              estado_historial=EXCLUDED.estado_historial,
                              responsable_nombre=EXCLUDED.responsable_nombre,
                              version=EXCLUDED.version,
                              diferenciado_residual=EXCLUDED.diferenciado_residual,
                              vinculacion_estado='vinculado',
                              progreso=EXCLUDED.progreso,
                              resultado=EXCLUDED.resultado,
                              actualizado_en=NOW()
                            """,
                            [
                                job_id, scope["company_id"], scope["country_code"], scope["user_id"],
                                job["banco_id"], job["cuenta_id"], job["moneda_codigo"], periodo_db,
                                job["estado"], job["estado"], scope.get("user_name"),
                                int(job.get("version", 1)), str(residual or ""),
                                "vinculado", json.dumps(job.get("progreso", []), ensure_ascii=False),
                                json.dumps(job.get("resultado", {}), ensure_ascii=False),
                            ],
                        )
                    _write_json(job_dir / "metadata.json", job)
            except DatabaseError as exc:
                _write_json(job_dir / "metadata.json", original_job)
                raise DatabaseUnavailable() from exc
            except OSError as exc:
                _write_json(job_dir / "metadata.json", original_job)
                raise ValidationError({"detail": "No se pudo guardar el respaldo privado; el cambio en PostgreSQL se revirtió."}) from exc
            return Response(_job_response(job_dir, job))

        if action == "recalcular":
            selected_account, _ = _validate_job_account(
                scope,
                job,
                request.data.get("cuenta_id"),
                validate_result=False,
            )
            requested_period = request.data.get("periodo")
            if _is_cuscatlan_account(selected_account):
                requested_period = (
                    requested_period
                    or (job.get("resultado") or {}).get("contexto_resultado", {}).get("periodo")
                    or job.get("periodo_sugerido")
                )
                if not requested_period:
                    raise ValidationError({"periodo": "Selecciona el mes y año a conciliar para Banco Cuscatlán."})
                _period_dates(requested_period)
            else:
                requested_period = None
            replacement = request.FILES.getlist("files")
            source_files = replacement
            replacement_name = str(request.data.get("reemplazar_archivo") or "").strip()
            if not source_files:
                original_files = list((job_dir / "originales").glob("*"))
                if not original_files:
                    raise ValidationError({"files": "No hay archivos originales recuperables para recalcular."})
            elif replacement_name:
                original_files = list((job_dir / "originales").glob("*"))
                if not any(item.name == replacement_name for item in original_files):
                    raise ValidationError({"reemplazar_archivo": "El archivo que se desea reemplazar no pertenece a este análisis."})
                if len(source_files) != 1:
                    raise ValidationError({"files": "El reemplazo debe contener un solo archivo."})
            new_id = str(uuid4())
            new_dir = _job_path(scope, new_id)
            originals = new_dir / "originales"
            originals.mkdir(parents=True)
            uploaded = []
            try:
                if source_files and replacement_name:
                    uploaded_file = source_files[0]
                    if not uploaded_file.name.lower().endswith((".xlsx", ".xls")):
                        raise ValidationError({"files": "Todos los documentos deben ser .xlsx o .xls."})
                    replacement_content = uploaded_file.read()
                    replacement_path = originals / Path(uploaded_file.name).name
                    replacement_path.write_bytes(replacement_content)
                    uploaded.append({"nombre": replacement_path.name, "tamano_bytes": len(replacement_content), "sha256": hashlib.sha256(replacement_content).hexdigest(), "estado": "recibido"})
                    selected = [
                        uploaded_file if item.name == replacement_name else item
                        for item in original_files
                    ]
                elif source_files:
                    selected = source_files
                else:
                    selected = original_files
                for uploaded_file in selected:
                    if replacement_name and uploaded_file is source_files[0]:
                        continue
                    if hasattr(uploaded_file, "read"):
                        if not uploaded_file.name.lower().endswith((".xlsx", ".xls")):
                            raise ValidationError({"files": "Todos los documentos deben ser .xlsx o .xls."})
                        content = uploaded_file.read()
                        filename = Path(uploaded_file.name).name
                    else:
                        filename = uploaded_file.name
                        content = uploaded_file.read_bytes()
                    destination = originals / filename
                    destination.write_bytes(content)
                    uploaded.append({"nombre": filename, "tamano_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest(), "estado": "recibido"})

                new_job = {
                    "id": new_id, "empresa_id": scope["company_id"], "pais_codigo": scope["country_code"],
                    "usuario_creador_id": scope["user_id"], "estado": "analizando",
                    "cuenta_id": selected_account["id"], "banco_id": selected_account["banco_id"],
                    "moneda_codigo": selected_account["moneda_codigo"],
                    "cuenta_seleccionada": selected_account,
                    "progreso": [
                        {"etapa": "recibiendo", "estado": "completo"}, {"etapa": "leyendo", "estado": "en_curso"},
                        {"etapa": "identificando", "estado": "pendiente"}, {"etapa": "comparando", "estado": "pendiente"},
                        {"etapa": "preparando_informe", "estado": "pendiente"},
                    ],
                    "archivos": uploaded, "creado_en": now, "actualizado_en": now,
                    "version": int(job.get("version", 1)) + 1,
                    "version_de": job_id,
                    "grupo_version": job.get("grupo_version", job_id),
                }
                resultado = _analyze_files(
                    new_dir, scope["country_code"], period=requested_period, reading_overrides=job.get("ajustes_lectura")
                )
                account_diagnostics, account_link = _validate_account_result(
                    selected_account,
                    _authorized_accounts_for_scope(scope),
                    resultado,
                    scope["country_code"],
                )
                resultado["diagnosticos"].extend(account_diagnostics)
                _historical_difference_evidence(
                    resultado, scope, selected_account, current_job_id=new_id
                )
                new_job["ajustes_lectura"] = job.get("ajustes_lectura", {})
                cheque_custody.carry(job.get("resultado") or {}, resultado)
                _carry_bank_only_deposit_comment(job.get("resultado") or {}, resultado)
                new_job["resultado"] = resultado
                new_job["estado"] = "preparado" if resultado["banco"] and resultado["libros"] and not resultado["diagnosticos"] else "requiere_aclaraciones"
                new_job["vinculacion_cuenta"] = account_link
                contexto = resultado.get("contexto_resultado", {})
                periodo = contexto.get("periodo") or resultado["banco"].get("reconocimiento", {}).get("contexto", {}).get("periodo_declarado") if resultado["banco"] else None
                banco = contexto.get("banco") or "Banco por confirmar"
                cuenta = contexto.get("cuenta") or "Cuenta por confirmar"
                new_job["titulo"] = f"{banco} · {cuenta} · {periodo or 'Período por confirmar'}"
                new_job["progreso"] = [
                    {"etapa": "recibiendo", "estado": "completo"}, {"etapa": "leyendo", "estado": "completo"},
                    {"etapa": "identificando", "estado": "completo"}, {"etapa": "comparando", "estado": "completo"},
                    {"etapa": "preparando_informe", "estado": "completo"},
                ]
                _write_json(new_dir / "metadata.json", new_job)
                job["sustituido_por"] = new_id
                job["actualizado_en"] = now
                _write_json(job_dir / "metadata.json", job)
                return Response(_job_response(new_dir, new_job), status=201)
            except Exception as exc:
                shutil.rmtree(new_dir, ignore_errors=True)
                job["actualizado_en"] = now
                _write_json(job_dir / "metadata.json", job)
                if isinstance(exc, ValidationError):
                    raise
                raise ValidationError({"detail": f"El recálculo no pudo completarse y se conservó el resultado anterior: {str(exc)}"})

        raise ValidationError({"accion": "Acción no reconocida."})

    def delete(self, request, job_id):
        scope = _access(request)
        if scope.get("role") != "administrador":
            raise PermissionDenied("Solo un administrador puede eliminar definitivamente un trabajo.")
        job_dir, job = _load_persisted_job(scope, job_id)
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("DELETE FROM contared.trabajos_conciliacion_directa WHERE id::text=%s AND empresa_id::text=%s AND pais_codigo=%s", [str(job_id), str(scope["company_id"]), scope["country_code"]])
                from contared_api.job_storage import remove
                remove(job_dir)
                shutil.rmtree(job_dir)
        except DatabaseError as exc:
            raise DatabaseUnavailable() from exc
        return Response(status=204)


class DirectReconciliationReportView(APIView):
    def get(self, request, job_id):
        scope = _access(request)
        job_dir, job = _load_persisted_job(scope, job_id)
        requested_account_id = request.query_params.get("cuenta_id")
        if requested_account_id and requested_account_id != job.get("cuenta_id"):
            raise ValidationError({"cuenta_id": "El informe no pertenece a la cuenta solicitada."})
        result = job.get("resultado", {})
        if result.get("resumen") and result.get("proceso_conciliacion"):
            _difference_explanation(result)
            _historical_difference_evidence(result, scope, job.get("cuenta_seleccionada") or {"id": job.get("cuenta_id"), "moneda_codigo": job.get("moneda_codigo")}, current_job_id=job_id)
        report_format = request.query_params.get("formato", "xlsx")
        if report_format not in ("xlsx", "pdf"):
            raise ValidationError({"formato": "Formato debe ser xlsx o pdf."})
        missing = cheque_custody.missing_locations(result, scope["country_code"])
        if missing:
            raise ValidationError({
                "detail": f"Falta seleccionar la ubicación física de {len(missing)} cheque(s). Elegí la ubicación en Cheques antes de imprimir o descargar el reporte.",
                "codigo": "ubicaciones_cheques_pendientes",
                "cheques_pendientes": [{"numero": item.get("numero"), "editable": item["editable"]} for item in missing],
            })
        if report_format == "xlsx":
            output = self._xlsx(scope, job, result)
            response = HttpResponse(output.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            response["Content-Disposition"] = f'attachment; filename="conciliacion-{job_id}.xlsx"'
            return response
        if report_format == "pdf":
            output = BytesIO()
            self._pdf_summary(output, scope, job, result)
            response = HttpResponse(output.getvalue(), content_type="application/pdf")
            response["Content-Disposition"] = f'attachment; filename="conciliacion-{job_id}.pdf"'
            return response
        raise ValidationError({"formato": "Formato debe ser xlsx o pdf."})

    def _pdf_summary(self, output, scope, job, result):
        summary = result.get("resumen", {}) if isinstance(result.get("resumen"), dict) else {}
        context = result.get("contexto_resultado", {}) if isinstance(result.get("contexto_resultado"), dict) else {}
        bank_context = result.get("banco", {}).get("reconocimiento", {}).get("contexto", {}) if isinstance(result.get("banco"), dict) else {}
        selected_account = job.get("cuenta_seleccionada") or {}
        account = selected_account.get("numero") or context.get("cuenta") or context.get("numero_cuenta") or bank_context.get("cuenta_bancaria") or "Por confirmar"
        currency = selected_account.get("moneda_codigo") or context.get("moneda") or context.get("moneda_codigo") or bank_context.get("moneda_codigo") or "Por confirmar"
        canonical_gt = CUENTAS_GT_CONFIRMADAS.get(str(account).strip()) if job.get("pais_codigo") == "GT" else None
        if canonical_gt:
            bank_name = canonical_gt[0]
            currency = canonical_gt[2]
        period = context.get("periodo") or bank_context.get("periodo_declarado") or job.get("periodo_sugerido") or "Por confirmar"
        cutoff = context.get("fecha_corte") or bank_context.get("cobertura_declarada", {}).get("hasta") or "Por confirmar"
        bank_name = canonical_gt[0] if canonical_gt else selected_account.get("banco") or context.get("banco") or ("Banco Industrial" if account == "0040040592" else "Por confirmar")
        company = "Red Intelfon"

        def format_period(value):
            text = str(value) if value else ""
            match = re.match(r"^(\d{4})-(\d{2})(?:-|$)", text)
            if not match:
                return text or "Por confirmar"
            names = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"]
            month = int(match.group(2))
            return f"{names[month - 1]} de {match.group(1)}" if 1 <= month <= 12 else text

        period = format_period(period)

        def money(value, prefix=True):
            amount = _parse_decimal(value)
            if amount is None:
                return "Por confirmar"
            symbol = {"GTQ": "Q", "USD": "$"}.get(currency, "") if prefix else ""
            sign = "-" if amount < 0 else ""
            return f"{sign}{symbol}{abs(amount).quantize(Decimal('0.01')):,.2f}"

        styles = getSampleStyleSheet()
        title = styles["Title"]
        title.textColor = colors.HexColor("#111827")
        body = styles["BodyText"]
        small = styles["BodyText"]
        small.fontSize = 9
        small.leading = 11

        story = []
        logo_path = settings.BASE_DIR / "img" / "logo.jpg"
        header_table = []
        if logo_path.exists():
            image_reader = ImageReader(str(logo_path))
            iw, ih = image_reader.getSize()
            width = 1.05 * inch
            height = width * ih / iw
            header_table.append([Image(str(logo_path), width=width, height=min(height, 0.55 * inch)),
                                 Paragraph(f"<b>{company}</b><br/><font size='16'>Resumen de conciliación</font>", title)])
        else:
            header_table.append(["", Paragraph(f"<b>{company}</b><br/><font size='16'>Resumen de conciliación</font>", title)])
        header = Table(header_table, colWidths=[1.2 * inch, 5.8 * inch])
        header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
        story.extend([header, Spacer(1, 8)])

        context_table = Table([
            ["Banco", bank_name, "Cuenta", account],
            ["Moneda", currency, "Período", period],
            ["Corte", cutoff, "Estado", "Aprobada" if job.get("estado") == "aprobado" else "Guardada con pendientes" if job.get("estado") == "finalizado_con_pendientes" else "Guardada / requiere revisión" if job.get("estado") == "finalizado" else "Provisional / requiere revisión"],
        ], colWidths=[0.65*inch, 2.45*inch, 0.65*inch, 3.15*inch])
        context_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F9FAFB")),
            ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#F9FAFB")),
            ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor("#111827")),
            ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"), ("FONTNAME", (2, 0), (2, -1), "Helvetica-Bold"),
            ("FONTNAME", (1, 0), (1, -1), "Helvetica"), ("FONTNAME", (3, 0), (3, -1), "Helvetica"),
            ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#D7E0E7")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        story.extend([context_table, Spacer(1, 12)])
        closure = summary.get("cierre_bancario") if isinstance(summary.get("cierre_bancario"), dict) else None
        if closure and closure.get("estado") == "resuelto":
            source = closure.get("origen") or {}
            closure_table = Table([
                ["Cierre bancario", "Saldo"],
                ["Saldo Real detectado", money(closure.get("saldo_detectado"))],
                ["Saldo confirmado", money(closure.get("saldo_confirmado"))],
                ["Revisión", f"{closure.get('usuario_nombre') or 'Usuario'} · {closure.get('resuelto_en') or 'Fecha no disponible'}"],
                ["Origen", " · ".join(str(source.get(key)) for key in ("archivo", "hoja", "fila", "fecha") if source.get(key)) or "No disponible"],
                ["Motivo", closure.get("motivo") or "Saldo Real verificado"],
            ], colWidths=[1.55 * inch, 5.25 * inch])
            closure_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#ECFDF3")),
                ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor("#166534")),
                ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#E5E7EB")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]))
            story.extend([closure_table, Spacer(1, 12)])

        explanation = summary.get("explicacion_diferencia", {})
        applied_items = explanation.get("residual", {}).get("partidas_aplicadas", [])
        bank_balance = _parse_decimal(summary.get("saldo_final_banco"))
        book_balance = _parse_decimal(summary.get("saldo_final_contabilidad"))
        residual = _parse_decimal(summary.get("diferencia_residual_pendiente"))
        red = colors.HexColor("#7F1D1D")
        ink = colors.HexColor("#111827")
        border = colors.HexColor("#E5E7EB")
        muted = colors.HexColor("#4B5563")
        heading = ParagraphStyle("ConciliacionHeading", parent=body, fontName="Helvetica-Bold", fontSize=12, leading=16, textColor=ink)
        card_label = ParagraphStyle("ConciliacionCardLabel", parent=body, fontName="Helvetica-Bold", textColor=muted)
        card_amount = ParagraphStyle("ConciliacionCardAmount", parent=body, fontName="Helvetica-Bold", fontSize=16, leading=20, textColor=ink)
        card_width = 2.34 * inch
        gap = 0.14 * inch
        cards = []
        for label, amount in (
            ("Saldo final Banco", bank_balance),
            ("Saldo final Contabilidad", book_balance),
            ("Diferencia original", _parse_decimal(summary.get("diferencia_original"))),
        ):
            highlight = label == "Diferencia original" and amount not in (None, 0)
            amount_style = ParagraphStyle("ConciliacionResidualAmount", parent=card_amount, textColor=red) if highlight else card_amount
            card = Table([[[Paragraph(label, card_label), Spacer(1, 4), Paragraph(money(amount), amount_style)]]], colWidths=[card_width])
            card.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FEF2F2" if highlight else "#F9FAFB")),
                ("BOX", (0, 0), (-1, -1), 0.6, border),
                ("LINEABOVE", (0, 0), (-1, 0), 2, red if highlight else border),
                ("LEFTPADDING", (0, 0), (-1, -1), 12),
                ("TOPPADDING", (0, 0), (-1, -1), 11),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 11),
            ]))
            cards.append(card)
        cifras = Table([[cards[0], "", cards[1], "", cards[2]]], colWidths=[card_width, gap, card_width, gap, card_width])
        cifras.setStyle(TableStyle([
            (command, (0, 0), (-1, -1), 0)
            for command in ("LEFTPADDING", "RIGHTPADDING", "TOPPADDING", "BOTTOMPADDING")
        ]))
        story.extend([cifras, Spacer(1, 15)])

        shared = _reconciliation_adjustments(result)
        shared_groups = shared["grupos"]
        deposits, checks, corrections, others = [
            {side: Decimal(group[side]) for side in ("banco", "contabilidad")} for group in shared_groups[:4]
        ]
        for group in shared_groups[4:]:
            others["banco"] += Decimal(group["banco"])
            others["contabilidad"] += Decimal(group["contabilidad"])
        if shared.get("incluye_partidas_por_revisar"):
            residual = _parse_decimal(shared.get("importe_sin_explicar"))
        effects_available = True
        has_other_items = any(others.values())
        def display_text(value):
            text = str(value)
            for _ in range(2):
                if not any(marker in text for marker in ("Ã", "Â")):
                    break
                for encoding in ("cp1252", "latin1"):
                    try:
                        repaired = text.encode(encoding).decode("utf-8")
                    except (UnicodeEncodeError, UnicodeDecodeError):
                        continue
                    text = repaired
                    break
                else:
                    break
            return text
        def adjustment(value):
            return f"({'-' if value < 0 else '+'}) {money(abs(value))}"

        balanced_values = effects_available and all(value is not None for value in (bank_balance, book_balance, residual))
        if balanced_values:
            bank_subtotal = bank_balance + deposits["banco"]
            book_subtotal = book_balance + deposits["contabilidad"]
            adjusted_bank = bank_subtotal + checks["banco"] + corrections["banco"] + others["banco"]
            adjusted_books = book_subtotal + checks["contabilidad"] + corrections["contabilidad"] + others["contabilidad"]
            balanced_values = (adjusted_bank - adjusted_books).quantize(Decimal("0.01")) == residual

        rows = [
            ["Concepto", "Contabilidad", "Banco", "Observación"],
            ["Saldos finales", money(book_balance), money(bank_balance), Paragraph(f"Diferencia original de {money(summary.get('diferencia_original'))}.", small)],
        ]
        deposit_comment = _bank_only_deposit_comment(result)
        pending_bank_only = [finding for finding in _bank_only_deposits(result) if finding.get("estado") == "por_revisar"]
        if deposit_comment:
            deposits_observation = deposit_comment
        elif pending_bank_only:
            deposits_observation = f"Hay {len(pending_bank_only)} depósito(s) solo en banco por revisar."
        elif shared.get("incluye_partidas_por_revisar"):
            deposits_observation = "Comparación provisional; requiere revisión."
        elif any(deposits.values()):
            deposits_observation = "Importes aplicados por lado."
        else:
            deposits_observation = "Sin depósitos aplicados."
        if balanced_values:
            rows.extend([
                [shared_groups[0]["concepto"], adjustment(deposits["contabilidad"]), adjustment(deposits["banco"]), Paragraph(
                    escape(deposits_observation), small,
                )],
                ["Subtotal", money(book_subtotal), money(bank_subtotal), Paragraph("Saldos después de los depósitos aplicados.", small)],
                ["Cheques en circulación", adjustment(checks["contabilidad"]), adjustment(checks["banco"]), Paragraph(
                    "Cheques pendientes de cobro verificados." if any(checks.values()) else "Sin partidas de cheques aplicadas.", small,
                )],
            ])
            rows.append([shared_groups[2]["concepto"], adjustment(corrections["contabilidad"]), adjustment(corrections["banco"]), Paragraph("Diferencia neta de movimientos por revisar; sin asiento registrado." if shared.get("incluye_partidas_por_revisar") else "Importes verificados aplicados por lado.", small)])
            if shared.get("incluye_partidas_por_revisar"):
                for group in shared_groups[4:]:
                    rows.append([group["concepto"], adjustment(Decimal(group["contabilidad"])), adjustment(Decimal(group["banco"])), Paragraph("Partida pendiente de revisión; sin asiento registrado.", small)])
            elif has_other_items:
                rows.append(["Otras partidas aplicadas", adjustment(others["contabilidad"]), adjustment(others["banco"]), Paragraph("Otras partidas verificadas aplicadas al saldo.", small)])
            balance_label = "Saldos comparados" if shared.get("incluye_partidas_por_revisar") else "Saldo conciliado" if residual == 0 else "Saldo ajustado"
            rows.append([balance_label, money(adjusted_books), money(adjusted_bank), Paragraph(
                "Comparación con partidas por revisar." if shared.get("incluye_partidas_por_revisar") else "Los saldos ajustados coinciden." if residual == 0 else "Queda una diferencia por conciliar.", small,
            )])
        else:
            rows.append(["Saldos ajustados", "—", "—", Paragraph("El resultado guardado no permite desglosar el ajuste por lado.", small)])
        rows.append(["Total de partidas", "", money(shared["diferencia_explicada"]), Paragraph("Suma neta de los ajustes.", small)])
        rows.append(["Diferencia con partidas por revisar" if shared.get("incluye_partidas_por_revisar") else "Diferencia pendiente", "", money(shared["importe_sin_explicar"]), Paragraph("Diferencia original menos partidas de la comparación." if shared.get("incluye_partidas_por_revisar") else "Diferencia original menos ajustes.", small)])
        rows.append(["Diferencia original entre Banco y Contabilidad", "", money(summary.get("diferencia_original")), Paragraph("Banco menos Contabilidad.", small)])
        header_small = ParagraphStyle("SummaryTableHeader", parent=small, textColor=colors.white)
        rows = [[Paragraph(str(row[0]), header_small if index == 0 else small), *row[1:]] for index, row in enumerate(rows)]

        balance_table = Table(rows, colWidths=[1.82*inch, 1.15*inch, 1.15*inch, 3.18*inch])
        balance_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), red),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTNAME", (0, -2), (-1, -1), "Helvetica-Bold"),
            ("BACKGROUND", (0, -2), (-1, -2), colors.HexColor("#EAF4E8" if balanced_values and residual == 0 and not shared.get("cantidad_hallazgos_pendientes") else "#F3F4F6")),
            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#FEF2F2" if residual not in (None, 0) else "#F9FAFB")),
            ("ALIGN", (1, 0), (2, -1), "RIGHT"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.45, border),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        signatures = Table([
            ["", "", ""],
            ["Auxiliar de Contabilidad", "", "Contador General"],
            ["Nombre y firma", "", "Nombre y firma"],
        ], colWidths=[3.18*inch, 0.94*inch, 3.18*inch], rowHeights=[31, 16, 14])
        signatures.setStyle(TableStyle([
            ("LINEABOVE", (0, 1), (0, 1), 0.6, muted),
            ("LINEABOVE", (2, 1), (2, 1), 0.6, muted),
            ("ALIGN", (0, 1), (-1, -1), "CENTER"),
            ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"),
            ("FONTSIZE", (0, 2), (-1, 2), 8),
            ("TEXTCOLOR", (0, 2), (-1, 2), muted),
        ]))
        story.extend([Paragraph("Cuadro de conciliación", heading), Spacer(1, 6), balance_table])
        if deposit_comment:
            story.extend([
                Spacer(1, 6),
                Paragraph("Comentario · depósitos solo banco por revisar", card_label),
                Paragraph(escape(deposit_comment), small),
            ])
        if shared.get("cantidad_hallazgos_pendientes"):
            story.append(Paragraph("Comparación con partidas por revisar. Un saldo coincidente no confirma los cruces ni registra correcciones. Ver el detalle en las páginas siguientes.", small))
        story.extend([Spacer(1, 8), signatures])
        proposal = shared.get("comparacion_propuesta")
        if proposal:
            story.extend([PageBreak(), Paragraph("Comparación propuesta · requiere revisión", heading), Spacer(1, 6),
                Paragraph("Incluye ingresos y diferencias de importe pendientes de comprobar. No confirma cobros ni registra correcciones. El resumen general de la primera página conserva las partidas aplicadas.", small), Spacer(1, 8)])
            proposal_rows = [["Concepto", "Contabilidad", "Banco"]]
            for group in proposal["grupos"]:
                proposal_rows.append([Paragraph(escape(group["concepto"]), small), adjustment(Decimal(group["contabilidad"])), adjustment(Decimal(group["banco"]))])
            proposed_books = book_balance + sum((Decimal(g["contabilidad"]) for g in proposal["grupos"]), Decimal(0)) if book_balance is not None else None
            proposed_bank = bank_balance + sum((Decimal(g["banco"]) for g in proposal["grupos"]), Decimal(0)) if bank_balance is not None else None
            proposal_rows.append(["Saldos comparados", money(proposed_books), money(proposed_bank)])
            proposal_rows.append(["Diferencia de la comparación", "", money(proposal["importe_sin_explicar"])])
            proposal_table = Table(proposal_rows, colWidths=[4.1*inch, 1.6*inch, 1.6*inch], repeatRows=1)
            proposal_table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), red), ("TEXTCOLOR", (0,0), (-1,0), colors.white),
                ("GRID", (0,0), (-1,-1), .3, border), ("ALIGN", (1,1), (-1,-1), "RIGHT"),
                ("VALIGN", (0,0), (-1,-1), "TOP"), ("TOPPADDING", (0,0), (-1,-1), 8), ("BOTTOMPADDING", (0,0), (-1,-1), 8)]))
            story.append(proposal_table)
        pending_cheques = cheque_custody.controls(result)
        if pending_cheques:
            cheque_total = sum((abs(Decimal(str(item.get("importe") or 0))) for item in pending_cheques), Decimal("0.00"))
            rows = [["Cheque / referencia", "Importe", "Descripción / beneficiario", "Estado físico", "Origen"]]
            for item in pending_cheques:
                movement, source = item["movimiento"], item["evidencia"]
                description = cheque_custody.description(movement)
                state = cheque_custody.label(result, movement, source)
                origin = "; ".join(f"{entry.get('archivo') or '-'} / {entry.get('hoja') or '-'} / fila {entry.get('fila') or '-'}" for entry in [source, *item["evidencias_adicionales"]])
                rows.append([Paragraph(escape(str(item.get("numero") or "Sin número")), small),
                    money(abs(Decimal(str(item.get("importe") or 0)))), Paragraph(escape(str(description)), small),
                    Paragraph(escape(state), small), Paragraph(escape(origin), small)])
            rows.append([Paragraph("Total cheques pendientes", small), money(cheque_total), "", "", ""])
            cheque_table = Table(rows, colWidths=[1.1*inch, .85*inch, 2.05*inch, 1.2*inch, 2.1*inch], repeatRows=1)
            cheque_table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), red), ("TEXTCOLOR", (0,0), (-1,0), colors.white),
                ("GRID", (0,0), (-1,-1), .3, border), ("VALIGN", (0,0), (-1,-1), "TOP"),
                ("TOPPADDING", (0,0), (-1,-1), 6), ("BOTTOMPADDING", (0,0), (-1,-1), 6)]))
            cheque_note = CHEQUE_INTEGRATION_NOTE if result.get("integracion_cheques") is not None else CHEQUE_PENDING_NOTE
            story.extend([
                PageBreak(),
                Paragraph(escape(cheque_note), small),
                Spacer(1, 6),
                Paragraph(escape(f"Cheque en circulación ({len(pending_cheques)}) · Total listado {money(cheque_total)}"), heading),
                Spacer(1, 6),
                cheque_table,
            ])

        findings = [finding for finding in result.get("hallazgos_conciliacion", [])
                    if not (finding["tipo"].startswith("cheque_") and finding["estado"] == "confirmado")]
        bank_only_findings = [finding for finding in findings if finding.get("tipo") == "deposito_solo_banco"]
        other_findings = [finding for finding in findings if finding.get("tipo") != "deposito_solo_banco"]
        def append_finding(finding):
            finding_story = []
            label = finding["tipo"].replace("_", " ").capitalize()
            finding_story.append(Paragraph(escape(f"{label} · {finding['estado'].replace('_', ' ')}"), card_label))
            finding_story.append(Paragraph(escape(finding["explicacion"]), small))
            finding_story.append(Paragraph(escape(finding["accion_sugerida"]), small))
            if finding.get("importe") is not None:
                finding_story.append(Paragraph(escape(f"Efecto en {finding['lado_ajuste']}: {money(finding['importe'])}" + (" · Provisional" if finding["estado"] == "por_revisar" else "")), small))
            rows = [["Lado / fecha", "Referencia", "Descripción / importe", "Archivo, hoja y fila"]]
            for row in finding["filas"]:
                movement, source = row["movimiento"], row["evidencia"]
                original = movement.get("datos_originales") or {}
                reference = movement.get("numero_documento") or movement.get("numero_cheque") or original.get("Referencia 2") or movement.get("referencia") or "Sin número"
                rows.append([Paragraph(escape(f"{row['lado']} / {movement.get('fecha') or '-'}"), small),
                    Paragraph(escape(str(reference)), small),
                    Paragraph(escape(f"{movement.get('descripcion') or '-'} / {money(movement.get('monto'))}"), small),
                    Paragraph(escape(f"{source.get('archivo') or '-'} / {source.get('hoja') or '-'} / fila {source.get('fila') or '-'}"), small)])
            finding_table = Table(rows, colWidths=[1.2*inch, .8*inch, 3.1*inch, 2.2*inch], repeatRows=1)
            finding_table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), red), ("TEXTCOLOR", (0,0), (-1,0), colors.white),
                ("GRID", (0,0), (-1,-1), .3, border), ("VALIGN", (0,0), (-1,-1), "TOP"),
                ("TOPPADDING", (0,0), (-1,-1), 6), ("BOTTOMPADDING", (0,0), (-1,-1), 6)]))
            finding_story.extend([finding_table, Spacer(1, 12)])
            if finding.get("revision"):
                review = finding["revision"]
                finding_story.append(Paragraph(escape(f"Revisión: {review.get('usuario_nombre') or 'Usuario'} / {review.get('fecha')} / {review.get('motivo')}"), small))
            story.append(KeepTogether(finding_story))
        if other_findings or bank_only_findings:
            story.extend([PageBreak(), Paragraph("Detalle de partidas y revisión", heading), Spacer(1, 6)])
            for finding in other_findings:
                append_finding(finding)
            if bank_only_findings or deposit_comment:
                story.extend([Paragraph("Depósitos solo banco por revisar", heading), Spacer(1, 6)])
                if deposit_comment:
                    story.append(Paragraph(escape(deposit_comment), small))
                    story.append(Spacer(1, 8))
                for finding in bank_only_findings:
                    append_finding(finding)

        doc = SimpleDocTemplate(output, pagesize=letter, leftMargin=0.45*inch, rightMargin=0.45*inch,
                                topMargin=0.4*inch, bottomMargin=0.45*inch, title="Resumen de conciliación")
        generated_at = datetime.now().strftime("%d/%m/%Y %H:%M")

        def add_page(canvas, document):
            canvas.saveState()
            canvas.setStrokeColor(colors.HexColor("#E5E7EB"))
            canvas.line(0.45 * inch, 0.32 * inch, 8.05 * inch, 0.32 * inch)
            canvas.setFillColor(colors.HexColor("#111827"))
            canvas.setFont("Helvetica", 8)
            canvas.drawString(0.45 * inch, 0.18 * inch, f"Generado: {generated_at}")
            canvas.drawRightString(8.05 * inch, 0.18 * inch, f"Página {document.page}")
            canvas.restoreState()

        doc.build(story, onFirstPage=add_page, onLaterPages=add_page)

    def _pdf_sections(self, scope, job, result):
        summary = result.get("resumen", {})
        proceso = result.get("proceso_conciliacion", {})
        deposits = result.get("depositos", {})
        counts = proceso.get("conteos", {})
        def money(value):
            amount = _parse_decimal(value)
            if amount is None:
                return "No disponible"
            return f"{amount.quantize(Decimal('0.01')):,}"
        bank = result.get("banco") or {}
        ledger = result.get("libros") or {}
        context = bank.get("reconocimiento", {}).get("contexto", {})
        period = context.get("periodo_declarado") or job.get("periodo_sugerido") or "Por confirmar"
        cutoff = context.get("cobertura_declarada", {}).get("hasta") or "Por confirmar"
        account = context.get("numero_cuenta") or context.get("cuenta") or "Por confirmar"
        currency = context.get("moneda") or "Por confirmar"
        estado = "Aprobado" if job["estado"] == "aprobado" else "Requiere aclaraciones" if job["estado"] in ("requiere_aclaraciones", "fallido") else "Provisional"
        partida_rows = [["Partida explicativa", "Importe", "Lado", "Signo", "Estado"]]
        for item in summary.get("partidas_conciliatorias", []):
            partida_rows.append([
                item.get("concepto") or item.get("tipo"),
                money(item.get("importe")),
                item.get("lado") or "No disponible",
                item.get("signo") or "No confirmado",
                "Verificada" if item.get("verificado") else "Pendiente",
            ])
        if len(partida_rows) == 1:
            partida_rows.append(["No disponible: sin partida explicativa verificable", "-", "-", "-", "Pendiente"])
        yield ("Resumen de conciliación", [
            ["Concepto", "Valor"],
            ["Empresa", scope.get("company_name") or scope["company_id"]],
            ["País", scope["country_code"]],
            ["Banco / cuenta", f"{bank.get('nombre') or 'Banco por confirmar'} / {account}"],
            ["Moneda", currency],
            ["Período", period],
            ["Fecha de corte", cutoff],
            ["Estado real", estado],
            ["Saldo final Banco", money(summary.get("saldo_final_banco"))],
            ["Saldo final Contabilidad", money(summary.get("saldo_final_contabilidad"))],
            ["Diferencia original", money(summary.get("diferencia_original"))],
            ["Diferencia residual pendiente", money(summary.get("diferencia_residual_pendiente"))],
            ["Cruces confirmados", counts.get("cruces_confirmados", 0)],
            ["Movimientos Banco consumidos", counts.get("movimientos_banco_consumidos", 0)],
            ["Movimientos Contabilidad consumidos", counts.get("movimientos_contabilidad_consumidos", 0)],
            ["Pendientes Banco", counts.get("pendientes_banco", 0)],
            ["Pendientes Contabilidad", counts.get("pendientes_contabilidad", 0)],
            ["Alternativas ambiguas / casos por aclarar", counts.get("alternativas_ambiguas", 0)],
        ])
        yield ("Partidas conciliatorias explicativas", partida_rows)
        observations = []
        for diagnosis in result.get("diagnosticos", [])[:5]:
            observations.append([diagnosis["codigo"], diagnosis["mensaje"]])
        if observations:
            yield ("Observaciones esenciales", [["Código", "Observación"], *observations])
        yield ("Firmas", [
            ["Auxiliar", "Contador general"],
            ["________________________________", "________________________________"],
            ["Nombre y firma", "Nombre y firma"],
        ])

    def _lines(self, scope, job, result):
        summary = result.get("resumen", {})
        yield ("Proceso de conciliación", f"Empresa: {scope['company_id']} | País: {scope['country_code']}")
        yield ("Estado", job["estado"])
        yield ("Depósitos", f"{len(result.get('banco', {}).get('movimientos', []))} movimientos bancarios analizados")
        yield ("Cheques en circulación", str(result.get("cheques", [])))
        yield ("Saldo final Banco", summary.get("saldo_final_banco") or "No disponible")
        yield ("Saldo final Contabilidad", summary.get("saldo_final_contabilidad") or "No disponible")
        yield ("Diferencia original", summary.get("diferencia_original") or "No disponible")
        yield ("Diferencia residual pendiente", summary.get("diferencia_residual_pendiente") or "No disponible")
        for diagnosis in result.get("diagnosticos", []):
            yield (diagnosis["codigo"], diagnosis["mensaje"])

    def _resolved_audit_sheet(self, workbook, result):
        process = result.get("proceso_conciliacion") or {}
        rows = []
        for side in ("banco", "contabilidad"):
            for group in (process.get("anulaciones_identificadas") or {}).get(side, []):
                for item in group.get("movimientos", []):
                    rows.append((group["id"], "Anulación compensada · neto cero", side, item["movimiento"], item.get("evidencia") or {}))
        for index, group in enumerate(process.get("agrupaciones_confirmadas", [])):
            if not group.get("verificado"):
                continue
            # Collected cheques stay out of report lists, as in the cheque sheet.
            if any(is_bank_cheque(m) and (_parse_decimal(m.get("monto")) or 0) < 0 for m in group.get("banco", [])):
                continue
            for side in ("banco", "contabilidad"):
                for movement in group.get(side, []):
                    rows.append((f"agrupacion:{index + 1}", "Agrupación confirmada", side, movement, {}))
        if not rows:
            return
        sheet = workbook.create_sheet("Anulaciones y agrupaciones")
        sheet.append(["Grupo", "Estado", "Lado", "Fecha", "Referencia", "Descripción", "Importe con signo", "Archivo", "Hoja", "Fila"])
        for identifier, status, side, movement, evidence in rows:
            evidence = {**(movement.get("datos_originales") or {}), **evidence}
            sheet.append([identifier, status, "Banco" if side == "banco" else "Contabilidad",
                movement.get("fecha"), movement.get("referencia"), movement.get("descripcion"),
                _parse_decimal(movement.get("monto")), evidence.get("archivo"), evidence.get("hoja"),
                evidence.get("fila") or movement.get("fila_origen")])
        for row in sheet:
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                cell.alignment = Alignment(vertical="top", wrap_text=True)
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="801A1E")
        for index, width in enumerate((32, 30, 18, 14, 20, 48, 20, 48, 18, 10), 1):
            sheet.column_dimensions[get_column_letter(index)].width = width
        for row in sheet.iter_rows(min_row=2):
            row[6].number_format = '#,##0.00;[Red]-#,##0.00'
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions

    def _xlsx(self, scope, job, result):
        workbook = Workbook()
        workbook.remove(workbook.active)
        navy = "173A5E"
        light = "EEF3F7"
        border = Border(bottom=Side(style="thin", color="CBD5DF"))
        context = result.get("contexto_resultado", {}) if isinstance(result.get("contexto_resultado"), dict) else {}
        bank_context = result.get("banco", {}).get("reconocimiento", {}).get("contexto", {}) if isinstance(result.get("banco"), dict) else {}
        selected_account = job.get("cuenta_seleccionada") or {}
        account = selected_account.get("numero") or context.get("cuenta") or context.get("numero_cuenta") or bank_context.get("cuenta_bancaria") or "Por confirmar"
        currency = selected_account.get("moneda_codigo") or context.get("moneda") or context.get("moneda_codigo") or bank_context.get("moneda_codigo") or "Por confirmar"
        canonical_gt = CUENTAS_GT_CONFIRMADAS.get(str(account).strip()) if job.get("pais_codigo") == "GT" else None
        if canonical_gt:
            currency = canonical_gt[2]
        bank_name = canonical_gt[0] if canonical_gt else selected_account.get("banco") or context.get("banco") or ("Banco Industrial" if account == "0040040592" else "Por confirmar")
        period = context.get("periodo") or bank_context.get("periodo_declarado") or job.get("periodo_sugerido") or "Por confirmar"
        cutoff = context.get("fecha_corte") or bank_context.get("cobertura_declarada", {}).get("hasta") or "Por confirmar"
        company = "Red Intelfon"

        def prepare_sheet(sheet, title, context_rows, headers, widths, data_rows):
            sheet.sheet_view.showGridLines = False
            logo_path = settings.BASE_DIR / "img" / "logo.jpg"
            if logo_path.exists():
                logo = XLImage(str(logo_path))
                logo.width = 75
                logo.height = 38
                sheet.add_image(logo, "A1")
            sheet.merge_cells("C1:H1")
            title_cell = sheet["C1"]
            title_cell.value = title
            title_cell.font = Font(name="Calibri", size=16, bold=True, color="173A5E")
            title_cell.alignment = Alignment(vertical="center")
            sheet.row_dimensions[1].height = 42
            row = 2
            for label, value in context_rows:
                sheet.cell(row, 1, label).font = Font(bold=True, color="173A5E")
                sheet.cell(row, 1).fill = PatternFill("solid", fgColor=light)
                sheet.cell(row, 2, value)
                sheet.cell(row, 2).alignment = Alignment(wrap_text=True, vertical="center")
                sheet.row_dimensions[row].height = 24
                row += 1
            row += 1
            header_row = row
            for column, header in enumerate(headers, 1):
                cell = sheet.cell(header_row, column, header)
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor=navy)
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                cell.border = border
            sheet.row_dimensions[header_row].height = 34
            for values in data_rows:
                row += 1
                for column, value in enumerate(values, 1):
                    cell = sheet.cell(row, column, value if value not in ("", None) else None)
                    cell.border = border
                    cell.alignment = Alignment(vertical="top", wrap_text=True)
            if data_rows:
                sheet.auto_filter.ref = f"A{header_row}:{get_column_letter(len(headers))}{header_row + len(data_rows)}"
                sheet.freeze_panes = f"A{header_row + 1}"
            else:
                sheet.freeze_panes = f"A{header_row + 1}"
            for index, width in enumerate(widths, 1):
                sheet.column_dimensions[get_column_letter(index)].width = width
            sheet.page_setup.orientation = "landscape"
            sheet.page_setup.fitToWidth = 1
            sheet.page_setup.fitToHeight = 0
            sheet.sheet_properties.pageSetUpPr.fitToPage = True
            sheet.print_title_rows = f"1:{header_row}"
            sheet.print_area = f"A1:{get_column_letter(len(headers))}{max(header_row + len(data_rows), header_row)}"
            sheet.auto_filter.add_sort_condition(f"A{header_row + 1}:A{header_row + len(data_rows)}") if data_rows else None
            return header_row

        context_rows = [
            ("Empresa", company), ("Banco", bank_name), ("Cuenta", account), ("Moneda", currency),
            ("Período", period), ("Corte", cutoff), ("Estado", job.get("estado")),
        ]
        amount_format = '"Q" #,##0.00' if currency == "GTQ" else '#,##0.00'
        def excel_date(value):
            if isinstance(value, datetime):
                return value
            if isinstance(value, date):
                return value
            if value in (None, ""):
                return None
            text = str(value).strip()
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
                try:
                    return datetime.strptime(text, fmt).date()
                except ValueError:
                    continue
            return value
        summary = result.get("resumen", {})
        proceso = result.get("proceso_conciliacion", {})
        summary_headers = ["Concepto", "Valor"]
        summary_rows = [
            ["Saldo final Banco", _parse_decimal(summary.get("saldo_final_banco"))],
            [(summary.get("saldo_final_banco_fuente") or {}).get("columna", "Saldo bancario detectado"), _parse_decimal(summary.get("saldo_final_banco_detectado"))],
            ["Saldo confirmado de cierre", _parse_decimal((summary.get("cierre_bancario") or {}).get("saldo_confirmado"))],
            ["Saldo final Contabilidad", _parse_decimal(summary.get("saldo_final_contabilidad"))],
            ["Diferencia original", _parse_decimal(summary.get("diferencia_original"))],
            ["Diferencia residual pendiente", _parse_decimal(summary.get("diferencia_residual_pendiente"))],
            ["Cruces confirmados", proceso.get("conteos", {}).get("cruces_confirmados", 0)],
            ["Movimientos Banco consumidos", proceso.get("conteos", {}).get("movimientos_banco_consumidos", 0)],
            ["Movimientos Contabilidad consumidos", proceso.get("conteos", {}).get("movimientos_contabilidad_consumidos", 0)],
            ["Pendientes Banco", proceso.get("conteos", {}).get("pendientes_banco", 0)],
            ["Pendientes Contabilidad", proceso.get("conteos", {}).get("pendientes_contabilidad", 0)],
        ]
        summary_sheet = workbook.create_sheet("Resumen de conciliación")
        prepare_sheet(summary_sheet, "Resumen de conciliación", context_rows, summary_headers, [34, 22], summary_rows)
        summary_table_start = 11
        for row_number in range(summary_table_start, summary_table_start + len(summary_rows)):
            summary_sheet.cell(row_number, 2).number_format = amount_format if row_number <= summary_table_start + 5 else '0'
        closure = summary.get("cierre_bancario") if isinstance(summary.get("cierre_bancario"), dict) else None
        if closure and closure.get("estado") == "resuelto":
            closure_start = summary_sheet.max_row + 2
            summary_sheet.cell(closure_start, 1, "Revisión de cierre bancario").font = Font(bold=True, color=navy, size=12)
            closure_rows = [
                ["Estado", "Saldo verificado"],
                ["Tipo", closure.get("tipo")],
                ["Usuario", closure.get("usuario_nombre")],
                ["Fecha", closure.get("resuelto_en")],
                ["Origen", " · ".join(str((closure.get("origen") or {}).get(key)) for key in ("archivo", "hoja", "fila", "fecha") if (closure.get("origen") or {}).get(key))],
                ["Motivo", closure.get("motivo") or "Saldo Real verificado"],
            ]
            for offset, values in enumerate(closure_rows, start=closure_start + 1):
                summary_sheet.cell(offset, 1, values[0])
                summary_sheet.cell(offset, 2, values[1])
        partidas = summary.get("partidas_conciliatorias", [])
        if partidas:
            start = summary_sheet.max_row + 2
            summary_sheet.cell(start, 1, "Partidas conciliatorias explicativas").font = Font(bold=True, color=navy, size=12)
            for column, header in enumerate(["Concepto", "Importe", "Lado", "Signo"], 1):
                cell = summary_sheet.cell(start + 1, column, header)
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor=navy)
            for offset, partida in enumerate(partidas, start + 2):
                summary_sheet.cell(offset, 1, partida.get("concepto") or partida.get("tipo"))
                summary_sheet.cell(offset, 2, _parse_decimal(partida.get("importe")))
                summary_sheet.cell(offset, 2).number_format = amount_format
                summary_sheet.cell(offset, 3, partida.get("lado"))
                summary_sheet.cell(offset, 4, partida.get("signo"))

        explanation = summary.get("explicacion_diferencia", {})
        original_detail = explanation.get("diferencia_original", {})
        detail_rows = [
            ["Cálculo aritmético", "", "", "Saldo final Banco", _parse_decimal(original_detail.get("saldo_banco")), "", "No aplicado", "", "Saldo Banco − Saldo Contabilidad"],
            ["Cálculo aritmético", "", "", "Saldo final Contabilidad", _parse_decimal(original_detail.get("saldo_contabilidad")), "", "No aplicado", "", "Saldo reportado por el mayor"],
            ["Cálculo aritmético", "", "", "Diferencia original", _parse_decimal(original_detail.get("importe")), "", "No aplicado", "", original_detail.get("formula")],
            ["Residual", "", "", "Impacto total aplicado", _parse_decimal(explanation.get("residual", {}).get("impacto_total_aplicado")), "", "Aplicado", "", ""],
            ["Residual", "", "", "Diferencia residual", _parse_decimal(explanation.get("residual", {}).get("importe")), "", "Resultado", "", explanation.get("residual", {}).get("mensaje_sin_partidas") or ""],
        ]
        for item in explanation.get("partidas_explicativas", []):
            evidence = item.get("evidencia") or {}
            source = evidence.get("banco") or evidence.get("historico") or {}
            source_text = " · ".join(str(source.get(key)) for key in ("archivo", "hoja", "fila") if source.get(key))
            detail_rows.append([
                "Partida explicativa", "", "", item.get("concepto"),
                _parse_decimal(item.get("importe_con_signo")), item.get("lado"),
                "Afecta residual" if item.get("afecta_residual") else "No afecta residual",
                "Verificada" if item.get("verificada") else "Pendiente",
                " · ".join(filter(None, (item.get("motivo"), source_text))),
            ])
        for side, label in (("banco", "Banco"), ("contabilidad", "Contabilidad")):
            side_data = explanation.get("pendientes", {}).get(side, {})
            detail_rows.append(["Neto pendiente", "", "", f"Neto {label}", _parse_decimal(side_data.get("neto")), label, "No aplicado", "Pendiente", "Suma firmada de movimientos sin contraparte inequívoca"])
            for item in side_data.get("movimientos", []):
                evidence = item.get("evidencia") or {}
                source = " · ".join(str(evidence.get(key)) for key in ("archivo", "hoja", "fila") if evidence.get(key))
                detail_rows.append([
                    "Movimiento pendiente", item.get("id"), item.get("fecha"), item.get("referencia"),
                    _parse_decimal(item.get("importe_con_signo")), label, "No aplicado", "Pendiente",
                    " · ".join(filter(None, (item.get("descripcion"), source))),
                ])
        for candidate in explanation.get("candidatos", []):
            for side in ("banco", "contabilidad"):
                for movement in candidate.get(side, []):
                    source = movement.get("evidencia") or {}
                    source_text = " · ".join(str(source.get(key)) for key in ("archivo", "hoja", "fila") if source.get(key))
                    detail_rows.append([
                        "Candidato por revisar", movement.get("id"), movement.get("movimiento", {}).get("fecha"),
                        movement.get("movimiento", {}).get("referencia"),
                        _parse_decimal(movement.get("movimiento", {}).get("monto")),
                        "Banco" if side == "banco" else "Contabilidad", "No aplicado", "Requiere revisión",
                        " · ".join(filter(None, (candidate.get("criterio"), candidate.get("explicacion"), source_text))),
                    ])
        difference_sheet = workbook.create_sheet("Detalle de diferencia")
        detail_header_row = prepare_sheet(
            difference_sheet,
            "Detalle de diferencia",
            context_rows,
            ["Sección", "ID movimiento", "Fecha", "Concepto / referencia", "Importe con signo", "Lado", "Efecto residual", "Estado", "Motivo / evidencia"],
            [24, 20, 14, 34, 20, 18, 20, 20, 64],
            detail_rows,
        )
        for row_number in range(detail_header_row + 1, detail_header_row + len(detail_rows) + 1):
            difference_sheet.cell(row_number, 5).number_format = amount_format

        process_headers = [
            "Fecha Banco", "Referencia Banco", "Descripción Banco", "Monto Banco",
            "Fecha Contabilidad", "Referencia Contabilidad", "Descripción Contabilidad", "Monto Contabilidad",
            "Diferencia", "Criterio", "Resultado", "Archivo Banco", "Hoja Banco", "Fila Banco",
            "Archivo Contabilidad", "Hoja Contabilidad", "Fila Contabilidad",
        ]
        process_rows = []
        for match in proceso.get("coincidencias_confirmadas", []):
            process_rows.append([
                excel_date(match.get("fecha_banco")), match.get("referencia"), match.get("descripcion_banco"),
                _parse_decimal(match.get("monto_banco")), excel_date(match.get("fecha_contabilidad")),
                ", ".join(match.get("referencias_alternativas") or [match.get("referencia")]) if match.get("referencias_alternativas") or match.get("referencia") else "",
                match.get("descripcion_contabilidad"), _parse_decimal(match.get("monto_contabilidad")),
                _parse_decimal(match.get("diferencia")), match.get("criterio"), match.get("resultado"),
                match.get("evidencia_banco", {}).get("archivo"), match.get("evidencia_banco", {}).get("hoja"), match.get("evidencia_banco", {}).get("fila"),
                match.get("evidencia_contabilidad", {}).get("archivo"), match.get("evidencia_contabilidad", {}).get("hoja"), match.get("evidencia_contabilidad", {}).get("fila"),
            ])
        for item in proceso.get("movimientos_sin_contraparte", {}).get("banco", []):
            movement = item.get("movimiento", {})
            evidence = item.get("evidencia", movement.get("datos_originales", {}))
            process_rows.append([
                excel_date(movement.get("fecha")), movement.get("referencia") or movement.get("numero_transaccion"),
                movement.get("descripcion"), _parse_decimal(movement.get("monto")), "", "", "", "",
                "", "Sin contraparte inequívoca", item.get("situacion") or "Pendiente",
                evidence.get("archivo"), evidence.get("hoja"), movement.get("fila_origen"),
                "", "", "",
            ])
        for item in proceso.get("movimientos_sin_contraparte", {}).get("contabilidad", []):
            movement = item.get("movimiento", {})
            evidence = item.get("evidencia", movement.get("datos_originales", {}))
            process_rows.append([
                "", "", "", "", excel_date(movement.get("fecha")), movement.get("referencia"),
                movement.get("descripcion"), _parse_decimal(movement.get("monto")),
                "", "Sin contraparte inequívoca", item.get("situacion") or "Pendiente",
                "", "", "", evidence.get("archivo"), evidence.get("hoja"), movement.get("fila_origen"),
            ])
        process_sheet = workbook.create_sheet("Proceso de conciliación")
        process_row = prepare_sheet(process_sheet, "Proceso de conciliación", context_rows, process_headers, [12, 18, 34, 14, 12, 18, 34, 14, 14, 28, 18, 30, 18, 10, 30, 18, 10], process_rows)
        for row in range(process_row + 1, process_row + len(process_rows) + 1):
            for column in (4, 8, 9):
                process_sheet.cell(row, column).number_format = amount_format
            for column in (1, 5):
                process_sheet.cell(row, column).number_format = 'dd/mm/yyyy'
            for column in (2, 6, 12, 15):
                process_sheet.cell(row, column).number_format = '@'

        deposits_headers = ["Fecha", "Referencia", "Descripción", "Monto", "Situación", "Archivo", "Hoja", "Fila"]
        deposits_rows = []
        deposits_result = result.get("depositos", {})
        for key in ("en_transito", "ingresos_bancarios_sin_naturaleza_confirmada", "diferencias_importe", "sin_contraparte", "salidas_pendientes", "casos_investigar"):
            for item in deposits_result.get(key, []):
                movement = item.get("movimiento", item if isinstance(item, dict) else {})
                evidence = item.get("evidencia", movement.get("datos_originales", {}))
                deposits_rows.append([
                    excel_date(movement.get("fecha")), movement.get("referencia") or movement.get("numero_transaccion"),
                    movement.get("descripcion"), _parse_decimal(movement.get("monto")),
                    item.get("situacion") or key.replace("_", " ").title(), evidence.get("archivo"),
                    evidence.get("hoja"), evidence.get("fila"),
                ])
        deposits_sheet = workbook.create_sheet("Depósitos")
        deposits_row = prepare_sheet(deposits_sheet, "Depósitos", context_rows, deposits_headers, [12, 18, 38, 14, 32, 30, 18, 10], deposits_rows)
        for row in range(deposits_row + 1, deposits_row + len(deposits_rows) + 1):
            deposits_sheet.cell(row, 4).number_format = amount_format
            deposits_sheet.cell(row, 1).number_format = 'dd/mm/yyyy'
            deposits_sheet.cell(row, 2).number_format = '@'

        cheque_headers = ["Origen", "Situación al corte", "Fecha", "Número de cheque", "Descripción / beneficiario", "Importe aplicado", "Archivo", "Hoja", "Fila", "Referencia", "Evidencia adicional", "Estado de cobro", "Ubicación física"]
        cheque_rows = []
        for item in cheque_custody.controls(result):
            movement, source = item["movimiento"], item["evidencia"]
            cheque_rows.append([
                item.get("periodo_corte") or item["lado"], item.get("situacion_al_corte") or ("Pendiente de cobro" if item.get("numero") else "Pendiente de identificación"),
                excel_date(movement.get("fecha")), item.get("numero"), cheque_custody.description(movement),
                abs(Decimal(str(item.get("importe") or 0))), source.get("archivo"), source.get("hoja"), source.get("fila"),
                movement.get("referencia"), "; ".join(f"{extra.get('archivo')} / {extra.get('hoja')} / fila {extra.get('fila')}" for extra in item["evidencias_adicionales"]), "No cobrado", cheque_custody.label(result, movement, source),
            ])
        cheque_sheet = workbook.create_sheet("Cheques en circulación")
        cheque_row = prepare_sheet(cheque_sheet, "Cheques en circulación", context_rows, cheque_headers, [14, 28, 12, 18, 38, 14, 30, 18, 10, 24, 42, 18, 20], cheque_rows)
        for row in range(cheque_row + 1, cheque_row + len(cheque_rows) + 1):
            cheque_sheet.cell(row, 6).number_format = amount_format
            cheque_sheet.cell(row, 3).number_format = 'dd/mm/yyyy'
            cheque_sheet.cell(row, 4).number_format = '@'

        self._resolved_audit_sheet(workbook, result)
        for sheet in workbook.worksheets:
            sheet.sheet_properties.pageSetUpPr.fitToPage = True
            sheet.page_margins.left = 0.25
            sheet.page_margins.right = 0.25
            sheet.page_margins.top = 0.4
            sheet.page_margins.bottom = 0.4
        output = BytesIO()
        workbook.save(output)
        return output

    def _xlsx_legacy(self, scope, job, result):
        workbook = Workbook()
        workbook.remove(workbook.active)
        process = workbook.create_sheet("Proceso de conciliación")
        deposits = workbook.create_sheet("Depósitos")
        cheques = workbook.create_sheet("Cheques en circulación")
        summary = workbook.create_sheet("Resumen de conciliación")
        process.append(["Empresa", scope["company_id"], "País", scope["country_code"]])
        process.append(["Estado", job["estado"]])
        process.append(["Período sugerido", job.get("periodo_sugerido") or "Por confirmar"])
        for diagnosis in result.get("diagnosticos", []):
            process.append([diagnosis["codigo"], diagnosis["mensaje"]])
        bank = result.get("banco")
        if bank:
            process.append(["Archivo banco", bank["nombre"]])
            process.append(["Filas bancarias analizadas", bank["filas_analizadas"]])
        ledger = result.get("libros")
        if ledger:
            process.append(["Archivo contabilidad", ledger["nombre"]])
            process.append(["Filas contables analizadas", ledger["filas_analizadas"]])
        process.append([])
        process.append([
            "Fecha Banco", "Referencia Banco", "Descripción Banco", "Monto Banco",
            "Fecha Contabilidad", "Referencia Contabilidad", "Descripción Contabilidad", "Monto Contabilidad",
            "Diferencia", "Criterio", "Resultado", "Archivo Banco", "Hoja Banco", "Fila Banco",
            "Archivo Contabilidad", "Hoja Contabilidad", "Fila Contabilidad",
        ])
        proceso = result.get("proceso_conciliacion", {})
        for match in proceso.get("coincidencias_confirmadas", []):
            bank_movement = match["banco"]
            book_movement = match["contabilidad"]
            bank_evidence = match["evidencia_banco"]
            book_evidence = match["evidencia_contabilidad"]
            process.append([
                match.get("fecha_banco"), match.get("referencia"),
                match.get("descripcion_banco"), match.get("monto_banco"),
                match.get("fecha_contabilidad"), ", ".join(match.get("referencias_alternativas") or []),
                match.get("descripcion_contabilidad"), match.get("monto_contabilidad"),
                match.get("diferencia"), match.get("criterio"), match.get("resultado"),
                bank_evidence.get("archivo"), bank_evidence.get("hoja"), bank_evidence.get("fila"),
                book_evidence.get("archivo"), book_evidence.get("hoja"), book_evidence.get("fila"),
            ])
        for item in proceso.get("alternativas_ambiguas", []):
            bank_items = item.get("banco", [])
            book_items = item.get("contabilidad", [])
            process.append([
                "Alternativa", "", "", "", "", "", "", "", "", item.get("criterio"),
                "Ambiguo; requiere revisión", "", "", "", "", "", "",
            ])
            for movement in bank_items:
                evidence = movement.get("datos_originales", {})
                process.append([
                    movement.get("fecha"), movement.get("referencia"), movement.get("descripcion"),
                    movement.get("monto"), "", "", "", "", "", "Banco candidato", "Pendiente",
                    evidence.get("archivo"), evidence.get("hoja"), movement.get("fila_origen"), "", "", "",
                ])
            for movement in book_items:
                evidence = movement.get("datos_originales", {})
                process.append([
                    "", "", "", "", movement.get("fecha"), movement.get("referencia"),
                    movement.get("descripcion"), movement.get("monto"), "", "Contabilidad candidata", "Pendiente",
                    "", "", "", evidence.get("archivo"), evidence.get("hoja"), movement.get("fila_origen"),
                ])
        deposits.append(["Fecha", "Referencia", "Descripción", "Monto", "Saldo original", "Archivo", "Hoja", "Fila"])
        report_deposits = result.get("depositos", {})
        for item in report_deposits.get("en_transito", []):
            movement = item["movimiento"]
            evidence = item["evidencia"]
            deposits.append([
                movement.get("fecha"), movement.get("referencia"), movement.get("descripcion"),
                movement.get("monto"), movement.get("saldo_origen"), evidence.get("archivo"),
                evidence.get("hoja"), evidence.get("fila"),
            ])
        deposits.append([])
        deposits.append(["Ingresos bancarios pendientes (no clasificados automáticamente)", "", "", "", "", "", "", ""])
        for item in report_deposits.get("ingresos_bancarios_sin_naturaleza_confirmada", []):
            movement = item["movimiento"]
            evidence = item["evidencia"]
            deposits.append([
                movement.get("fecha"), movement.get("referencia"), movement.get("descripcion"),
                movement.get("monto"), movement.get("saldo_origen"), evidence.get("archivo"),
                evidence.get("hoja"), evidence.get("fila"),
            ])
        deposits.append([])
        deposits.append(["Salidas bancarias pendientes / operaciones de cheque", "", "", "", "", "", "", ""])
        for item in report_deposits.get("salidas_pendientes", []):
            movement = item["movimiento"]
            evidence = item["evidencia"]
            deposits.append([
                movement.get("fecha"), movement.get("referencia"), movement.get("descripcion"),
                movement.get("monto"), movement.get("saldo_origen"), evidence.get("archivo"),
                evidence.get("hoja"), evidence.get("fila"),
            ])
        cheques.append(["Corte histórico", "Situación al cierre", "Fecha histórica", "Número de documento", "Descripción", "Monto", "Archivo histórico", "Hoja", "Fila", "Cobro bancario", "Evidencia cobro"])
        for cut in result.get("cheques", []):
            for record in cut["registros"]:
                cobro = record.get("cobro_identificado", [])
                if cobro or record.get("exclusion_revision"):
                    continue
                cobro_text = ""
                evidence_text = ""
                if cobro:
                    cobro_text = f"{cobro[0].get('fecha')} / {cobro[0].get('monto')}"
                    ev = cobro[0].get("evidencia", {})
                    evidence_text = f"{ev.get('archivo')} · Hoja {ev.get('hoja')} · Fila {ev.get('fila')}"
                cheques.append([
                    cut["periodo_corte"], record.get("estado_al_corte"), record.get("fecha"), record.get("numero_documento"),
                    record.get("descripcion"), record.get("monto"), cut["nombre"],
                    record.get("hoja"), record.get("fila"), cobro_text, evidence_text,
                ])
        report_summary = result.get("resumen", {})
        summary.append(["Saldo final Banco", report_summary.get("saldo_final_banco") or "No disponible"])
        summary.append(["Saldo final Contabilidad", report_summary.get("saldo_final_contabilidad") or "No disponible"])
        summary.append(["Diferencia original", report_summary.get("diferencia_original") or "No disponible"])
        summary.append(["Partidas conciliatorias explicativas verificadas", len(report_summary.get("partidas_conciliatorias", []))])
        summary.append(["Diferencia residual pendiente", report_summary.get("diferencia_residual_pendiente") or "No disponible"])
        summary.append(["Movimientos Banco", report_summary.get("controles", {}).get("movimientos_banco")])
        summary.append(["Movimientos Contabilidad", report_summary.get("controles", {}).get("movimientos_contabilidad")])
        counts = result.get("proceso_conciliacion", {}).get("conteos", {})
        summary.append(["Cruces confirmados", counts.get("cruces_confirmados", 0)])
        summary.append(["Movimientos Banco consumidos", counts.get("movimientos_banco_consumidos", 0)])
        summary.append(["Movimientos Contabilidad consumidos", counts.get("movimientos_contabilidad_consumidos", 0)])
        summary.append(["Alternativas ambiguas", counts.get("alternativas_ambiguas", 0)])
        self._resolved_audit_sheet(workbook, result)
        output = BytesIO()
        workbook.save(output)
        return output


class DirectReconciliationSourceView(APIView):
    def get(self, request, job_id, filename):
        scope = _access(request)
        job_dir, job = _load_persisted_job(scope, job_id)
        requested_account_id = request.query_params.get("cuenta_id")
        if requested_account_id and requested_account_id != job.get("cuenta_id"):
            raise ValidationError({"cuenta_id": "El archivo no pertenece a la cuenta solicitada."})
        safe_name = Path(filename).name
        if safe_name != filename or safe_name not in {item.get("nombre") for item in job.get("archivos", [])}:
            raise NotFound("El archivo de origen no pertenece a este trabajo.")
        source = job_dir / "originales" / safe_name
        if not source.is_file():
            raise NotFound("El archivo original ya no está disponible.")
        if "fila" in request.query_params:
            if not requested_account_id:
                raise ValidationError({"cuenta_id": "Indica la cuenta del trabajo."})
            try:
                row = int(request.query_params.get("fila", ""))
            except ValueError as exc:
                raise ValidationError({"fila": "Indica un número de fila válido."}) from exc
            if not 1 <= row <= MAX_DATA_ROWS + 100:
                raise ValidationError({"fila": "Indica un número de fila válido."})
            sheet = request.query_params.get("hoja", "")
            return Response(self._source_row(job_dir, job, source, sheet, row))
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if source.suffix.lower() == ".xlsx" else "application/vnd.ms-excel"
        return FileResponse(source.open("rb"), as_attachment=True, filename=safe_name, content_type=content_type)

    @staticmethod
    def _source_row(job_dir, job, source, sheet_name, row):
        files = (job.get("resultado") or {}).get("archivos") or []
        recognition = next((item.get("reconocimiento") or {} for item in files if item.get("nombre") == source.name), {})
        synthetic_header = bool(recognition.get("encabezado_sintetico") and sheet_name == recognition.get("hoja"))
        with TemporaryDirectory() as temporary:
            path = source
            if source.suffix.lower() == ".xls":
                path = job_dir / "normalizados" / f"{source.stem}.xlsx"
                if not path.is_file():
                    path = Path(temporary) / "origen.xlsx"
                    synthetic_header = _normalize_xls(source, path) and sheet_name == recognition.get("hoja")
            try:
                workbook = load_workbook(path, read_only=True, data_only=False)
                try:
                    if sheet_name not in workbook.sheetnames:
                        raise NotFound("La hoja de origen no está disponible.")
                    sheet = workbook[sheet_name]
                    workbook_row = row + int(synthetic_header)
                    if sheet.max_row is not None and workbook_row > sheet.max_row:
                        raise NotFound("La fila de origen no está disponible.")
                    values = next(sheet.iter_rows(min_row=workbook_row, max_row=workbook_row, max_col=min(sheet.max_column or MAX_COLUMNS, MAX_COLUMNS), values_only=True), ())
                    header_row = recognition.get("fila_encabezados") if sheet_name == recognition.get("hoja") else None
                    headers = (
                        next(sheet.iter_rows(min_row=header_row, max_row=header_row, max_col=len(values), values_only=True), ())
                        if isinstance(header_row, int) and 1 <= header_row < workbook_row and values else ()
                    )
                finally:
                    workbook.close()
            except (BadZipFile, InvalidFileException, OSError, ParseError, ValueError) as exc:
                raise ValidationError({"archivo": "No se pudo leer el contenido de la fila original."}) from exc
        return {
            "archivo": source.name,
            "hoja": sheet_name,
            "fila": row,
            "celdas": [
                {"columna": get_column_letter(index + 1), "encabezado": str(headers[index]) if index < len(headers) and headers[index] is not None else None,
                 "valor": _json_default(value) if not isinstance(value, (str, int, float, bool)) else value}
                for index, value in enumerate(values) if value is not None
            ],
        }
