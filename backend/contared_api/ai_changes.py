"""Evidence-backed, previewed changes. No model-supplied balance or accounting entries."""
import copy
import os
from contextlib import contextmanager
import hashlib
import json
import re
import shutil
from datetime import datetime, timezone, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from django.db import connection, transaction, DatabaseError
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from contared_api import direct_reconciliation as direct
from contared_api.ai_documents import _declared_names
from contared_api.imports import _resolve_mapping, parse_decimal
from contared_api.session_access import DatabaseUnavailable

TYPES = {"recalcular", "corregir_lectura", "saldo_desde_documento"}
SUMMARY = ("saldo_final_banco", "saldo_final_contabilidad", "diferencia_original", "diferencia_residual_pendiente")


def _now():
    return datetime.now(timezone.utc)


def _source(job_dir, job, filename):
    originals = Path(job_dir) / "originales"
    source = originals / filename
    if filename not in _declared_names(job) or originals.is_symlink() or source.is_symlink() or source.resolve().parent != originals.resolve() or not source.is_file():
        raise ValidationError({"propuesta": "El documento no pertenece a esta conciliación o no está disponible."})
    if source.stat().st_size > 10 * 1024 * 1024:
        raise ValidationError({"propuesta": "El documento supera el límite permitido."})
    return source


def snapshot(job_dir, job):
    files = [(name, hashlib.sha256(_source(job_dir, job, name).read_bytes()).hexdigest()) for name in _declared_names(job)]
    if not files:
        raise ValidationError({"propuesta": "No hay originales recuperables para recalcular."})
    return hashlib.sha256(json.dumps([job, files], sort_keys=True, default=str).encode()).hexdigest()


def validate_spec(spec, evidence):
    if not isinstance(spec, dict) or set(spec) - {"motivo", "evidencias", "cambios"}:
        raise ValidationError({"propuesta": "La propuesta contiene campos no permitidos."})
    reason, refs, changes = spec.get("motivo"), spec.get("evidencias"), spec.get("cambios")
    allowed = {row["id"]: row for row in evidence["evidencias"]}
    if not isinstance(reason, str) or not 10 <= len(reason.strip()) <= 1000 or not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or ref not in allowed for ref in refs):
        raise ValidationError({"propuesta": "La propuesta debe explicar el cambio y citar evidencia existente."})
    if not isinstance(changes, list) or not 1 <= len(changes) <= 4:
        raise ValidationError({"propuesta": "La propuesta debe contener de uno a cuatro cambios."})
    checked = []
    fields = {"recalcular": {"tipo"}, "corregir_lectura": {"tipo", "archivo", "hoja", "fila_encabezados", "mapping", "date_format", "origen"}, "saldo_desde_documento": {"tipo", "archivo", "hoja", "fila", "columna", "origen"}}
    for change in changes:
        kind = change.get("tipo") if isinstance(change, dict) else None
        if kind not in TYPES or set(change) - fields[kind]:
            raise ValidationError({"propuesta": "Ese tipo de cambio no está habilitado. No se permiten montos manuales ni asientos."})
        if kind != "recalcular":
            if change.get("origen") not in ("banco", "libros") or not isinstance(change.get("archivo"), str) or not isinstance(change.get("hoja"), str):
                raise ValidationError({"propuesta": "Indicá archivo, hoja y origen del cambio."})
            row = change.get("fila_encabezados") if kind == "corregir_lectura" else change.get("fila")
            if type(row) is not int or not 1 <= row <= (100 if kind == "corregir_lectura" else 20000):
                raise ValidationError({"propuesta": "La fila propuesta no es válida."})
            if not any(allowed[ref].get("tipo") == "fila_documento" and allowed[ref].get("archivo") == change["archivo"] and allowed[ref].get("hoja") == change["hoja"] and allowed[ref].get("fila") == row for ref in refs):
                raise ValidationError({"propuesta": "El cambio no cita la fila original correspondiente."})
            if kind == "saldo_desde_documento" and not re.fullmatch(r"[A-Z]{1,2}", str(change.get("columna") or "")):
                raise ValidationError({"propuesta": "La columna de saldo no es válida."})
            if kind == "corregir_lectura" and (not isinstance(change.get("mapping"), dict) or change.get("date_format") not in (None, "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y", "%m-%d-%Y", "%Y-%m-%d")):
                raise ValidationError({"propuesta": "El mapeo o formato de fecha no es válido."})
        checked.append(change)
    return {"motivo": reason.strip(), "evidencias": list(dict.fromkeys(refs)), "cambios": checked}


def resolve_overrides(job_dir, job, spec):
    overrides = copy.deepcopy(job.get("ajustes_lectura") or {})
    for change in spec["cambios"]:
        kind = change["tipo"]
        if kind == "recalcular":
            continue
        name, sheet = change["archivo"], change["hoja"]
        source = _source(job_dir, job, name)
        document = next((item for item in (job.get("resultado") or {}).get("archivos", []) if item.get("nombre") == name), {})
        recognition = document.get("reconocimiento") or {}
        if recognition.get("origen_sugerido") not in (None, change["origen"]):
            raise ValidationError({"propuesta": "No se puede convertir un estado bancario en mayor contable o viceversa."})
        row = change.get("fila_encabezados") if kind == "corregir_lectura" else change["fila"]
        original = direct.DirectReconciliationSourceView._source_row(Path(job_dir), job, source, sheet, row)
        cells = original["celdas"]
        override = overrides.setdefault(name, {})
        if kind == "corregir_lectura":
            from openpyxl.utils import column_index_from_string
            width = max((column_index_from_string(cell["columna"]) for cell in cells), default=0)
            headers = [""] * width
            for cell in cells: headers[column_index_from_string(cell["columna"]) - 1] = str(cell["valor"])
            _resolve_mapping(headers, change["mapping"], change["origen"])
            override.update({"hoja": sheet, "fila_encabezados": row, "mapping": change["mapping"], "date_format": change.get("date_format"), "origen_sugerido": change["origen"]})
        else:
            if recognition.get("origen_sugerido") != change["origen"]:
                raise ValidationError({"propuesta": "Para corregir un saldo, el documento debe estar reconocido en el lado correspondiente."})
            cell = next((item for item in cells if item["columna"] == change["columna"]), None)
            label = " ".join(str(item.get("valor", "")) for item in cells if item is not cell)
            if not cell or "saldo" not in (str(cell.get("encabezado") or "") + " " + label).lower():
                raise ValidationError({"propuesta": "La celda no está identificada como saldo en el documento."})
            try: amount = parse_decimal(cell["valor"], "saldo")
            except (ValueError, TypeError):
                raise ValidationError({"propuesta": "El saldo debe ser un número del documento, no una fórmula sin resultado ni un valor inventado."}) from None
            if amount is None or not amount.is_finite():
                raise ValidationError({"propuesta": "La celda no contiene un saldo válido."})
            override.update({"saldo_cierre": str(amount), "saldo_cierre_evidencia": {"archivo": name, "hoja": sheet, "fila": row, "columna": change["columna"]}})
    return overrides


def register_proposal(scope, job_dir, job, spec, evidence):
    spec = validate_spec(spec, evidence)
    resolve_overrides(job_dir, job, spec)
    proposal_id = str(uuid4())
    record = {"id": proposal_id, "usuario_id": scope["user_id"], "rol": scope["role"], "empresa_id": scope["company_id"], "pais_codigo": scope["country_code"], "trabajo_id": str(job["id"]), "cuenta_id": job["cuenta_id"],
              "huella": snapshot(job_dir, job), "creado_en": _now().isoformat(), "vence_en": (_now() + timedelta(minutes=20)).isoformat(), "estado": "propuesta", "propuesta": spec}
    direct._write_json(Path(job_dir) / "propuestas_ia" / f"{proposal_id}.json", record)
    return {"id": proposal_id, **spec, "vence_en": record["vence_en"]}


def _record(job_dir, proposal_id, scope):
    record = direct._read_json(Path(job_dir) / "propuestas_ia" / f"{UUID(str(proposal_id))}.json")
    if record.get("usuario_id") != scope["user_id"] or record.get("rol") != scope["role"] or record.get("empresa_id") != scope["company_id"] or record.get("pais_codigo") != scope["country_code"]:
        raise NotFound("La propuesta no está disponible en este ámbito.")
    return record


def _fresh(job_dir, job, record):
    if _now() >= datetime.fromisoformat(record["vence_en"]) or snapshot(job_dir, job) != record["huella"]:
        raise ValidationError({"detail": "La propuesta venció o cambiaron los datos. Pedí una propuesta nueva."})


def _movement_counts(result):
    process = result.get("proceso_conciliacion") or {}
    unmatched = process.get("movimientos_sin_contraparte") or {}
    return {"cruces_confirmados": len(process.get("coincidencias_confirmadas") or []) + sum(bool(group.get("verificado")) for group in process.get("agrupaciones_confirmadas") or []),
            "pendientes_banco": len(unmatched.get("banco") or []),
            "pendientes_contabilidad": len(unmatched.get("contabilidad") or [])}


def _match_changes(before, after):
    def items(result):
        rows = {}
        for row in (result.get("proceso_conciliacion") or {}).get("coincidencias_confirmadas") or []:
            bank, books = row.get("evidencia_banco") or {}, row.get("evidencia_contabilidad") or {}
            identity = json.dumps([bank.get("archivo"), bank.get("hoja"), bank.get("fila"), books.get("archivo"), books.get("hoja"), books.get("fila"), row.get("monto_banco"), row.get("monto_contabilidad")], default=str)
            rows[identity] = {"referencia": row.get("referencia"), "monto_banco": row.get("monto_banco"), "monto_contabilidad": row.get("monto_contabilidad"), "archivo_banco": bank.get("archivo"), "fila_banco": bank.get("fila"), "archivo_contabilidad": books.get("archivo"), "fila_contabilidad": books.get("fila")}
        for group in (result.get("proceso_conciliacion") or {}).get("agrupaciones_confirmadas") or []:
            if not group.get("verificado"): continue
            sides = {}; identity = []
            for side in ("banco", "contabilidad"):
                movements = group.get(side) or []
                sources = [{**(movement.get("datos_originales") or {}), "fila": (movement.get("datos_originales") or {}).get("fila") or movement.get("fila_origen")} for movement in movements]
                amounts = [direct._parse_decimal(movement.get("monto")) for movement in movements]
                sides[f"monto_{side}"] = str(sum(amounts)) if amounts and all(amount is not None for amount in amounts) else None
                sides[f"archivo_{side}"] = " · ".join(str(source.get("archivo") or "Sin archivo") for source in sources)
                sides[f"fila_{side}"] = ", ".join(str(source.get("fila") or "Sin fila") for source in sources)
                identity.append([(source.get("archivo"), source.get("hoja"), source.get("fila"), movement.get("monto")) for source, movement in zip(sources, movements)])
            rows["grupo:" + json.dumps(identity, default=str)] = {"referencia": f"Agrupación {len(group.get('banco') or [])} a {len(group.get('contabilidad') or [])}", **sides}
        return rows
    old, new = items(before), items(after)
    added, removed = [new[k] for k in new.keys() - old.keys()], [old[k] for k in old.keys() - new.keys()]
    return {"agregados": added[:20], "retirados": removed[:20], "total_agregados": len(added), "total_retirados": len(removed)}


def _run_preview(scope, job_dir, job, record):
    _fresh(job_dir, job, record)
    account, _ = direct._validate_job_account(scope, job, job["cuenta_id"], validate_result=False)
    if account.get("activa") is False or account.get("banco_activo") is False:
        raise ValidationError({"detail": "La cuenta o el banco ya no están activos."})
    overrides = resolve_overrides(job_dir, job, record["propuesta"])
    stage = Path(job_dir) / "propuestas_ia" / record["id"]
    with TemporaryDirectory(prefix="contared-ai-preview-") as temporary:
        staging = Path(temporary); (staging / "originales").mkdir()
        for name in _declared_names(job): shutil.copy2(_source(job_dir, job, name), staging / "originales" / name)
        result = direct._analyze_files(staging, scope["country_code"], period=job.get("periodo_sugerido"), reading_overrides=overrides)
        diagnostics, link = direct._validate_account_result(account, direct._authorized_accounts_for_scope(scope), result, scope["country_code"])
        if diagnostics: raise ValidationError({"detail": "La lectura propuesta no corresponde a la cuenta autorizada. No se aplicó el cambio."})
        period = (result.get("contexto_resultado") or {}).get("periodo")
        expected = str(job.get("periodo_sugerido") or (job.get("resultado") or {}).get("contexto_resultado", {}).get("periodo") or "")[:7]
        if not isinstance(period, str) or not re.fullmatch(r"\d{4}-\d{2}", period):
            raise ValidationError({"detail": "La lectura propuesta no identifica un período válido. No se puede guardar una versión sin período."})
        if expected and str(period or "")[:7] != expected:
            raise ValidationError({"detail": "La propuesta cambia el período. Corregí los documentos o iniciá otra conciliación."})
        direct._historical_difference_evidence(result, scope, account, current_job_id=job["id"])
        audit = {"propuesta_id": record["id"], "trabajo_anterior": str(job["id"]), "cambios": record["propuesta"], "usuario_id": scope["user_id"], "previsualizado_en": _now().isoformat()}
        direct.cheque_custody.carry(job.get("resultado") or {}, result)
        result["correccion_asistida_ia"] = audit
        preview = {"resultado": result, "ajustes_lectura": overrides, "cuenta": account, "vinculacion": link}
        direct._write_json(stage / "preview.json", preview)
    record.update({"estado": "previsualizada", "huella_preview": hashlib.sha256(json.dumps(preview, sort_keys=True, default=str).encode()).hexdigest()})
    direct._write_json(Path(job_dir) / "propuestas_ia" / f"{record['id']}.json", record)
    before = (job.get("resultado") or {}).get("resumen") or {}
    after = result.get("resumen") or {}
    return {"id": record["id"], "motivo": record["propuesta"]["motivo"], "cambios": record["propuesta"]["cambios"], "antes": {k: before.get(k) for k in SUMMARY}, "despues": {k: after.get(k) for k in SUMMARY}, "movimientos_antes": _movement_counts(job.get("resultado") or {}), "movimientos_despues": _movement_counts(result), "cambios_cruces": _match_changes(job.get("resultado") or {}, result), "diagnosticos": result.get("diagnosticos", []), "moneda": account["moneda_codigo"], "confirmable": True, "huella_preview": record["huella_preview"]}


def _confirm_locked(scope, job_dir, job, record, preview_hash):
    proposal_path = Path(job_dir) / "propuestas_ia" / f"{record['id']}.json"
    target = None
    created_target = False
    original_record = copy.deepcopy(record)
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            lock = f"ai-change:{scope['company_id']}:{scope['country_code']}:{job['cuenta_id']}:{job.get('periodo_sugerido')}"
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [lock])
            record = _record(job_dir, record["id"], scope)
            original_record = copy.deepcopy(record)
            if record["estado"] == "aplicada":
                applied_dir = direct._job_path(scope, record["nuevo_trabajo_id"])
                return direct._job_response(applied_dir, direct._read_json(applied_dir / "metadata.json"))
            _fresh(job_dir, direct._read_json(Path(job_dir) / "metadata.json"), record)
            if record["estado"] != "previsualizada" or preview_hash != record.get("huella_preview"):
                raise ValidationError({"detail": "Primero revisá la vista previa vigente antes de confirmar."})
            preview = direct._read_json(Path(job_dir) / "propuestas_ia" / record["id"] / "preview.json")
            if hashlib.sha256(json.dumps(preview, sort_keys=True, default=str).encode()).hexdigest() != preview_hash:
                raise ValidationError({"detail": "La vista previa cambió. No se aplicó la propuesta."})
            fresh_account, _ = direct._validate_job_account(scope, job, job["cuenta_id"], validate_result=False)
            if fresh_account.get("activa") is False or fresh_account.get("banco_activo") is False:
                raise ValidationError({"detail": "La cuenta o el banco ya no están activos."})
            if any(str(fresh_account.get(key) or "") != str(preview["cuenta"].get(key) or "") for key in ("id", "banco_id", "moneda_codigo", "numero")):
                raise ValidationError({"detail": "La cuenta cambió desde la vista previa. Pedí una propuesta nueva."})
            new_id = str(uuid4()); target = direct._safe_scope_path(scope) / new_id
            if target.exists(): raise ValidationError({"detail": "No se pudo reservar una versión nueva."})
            # The only cleanup target is a newly reserved UUID below this authorized user scope.
            if target.resolve().parent != direct._safe_scope_path(scope).resolve(): raise PermissionDenied()
            (target / "originales").mkdir(parents=True, exist_ok=False)
            created_target = True
            for name in _declared_names(job): shutil.copy2(_source(job_dir, job, name), target / "originales" / name)
            account = preview["cuenta"]; now = _now().isoformat(); result = preview["resultado"]
            result["correccion_asistida_ia"].update({"confirmado_en": now, "confirmado_por": scope["user_id"]})
            period = str(job.get("periodo_sugerido") or result.get("contexto_resultado", {}).get("periodo"))[:7] + "-01"
            cursor.execute("SELECT COALESCE(MAX(version),0)+1 FROM contared.trabajos_conciliacion_directa WHERE empresa_id=%s AND pais_codigo=%s AND cuenta_id=%s AND periodo_sugerido=%s", [scope["company_id"], scope["country_code"], job["cuenta_id"], period])
            version = max(int(cursor.fetchone()[0]), int(job.get("version", 1)) + 1)
            summary = result.get("resumen") or {}; residual = direct._parse_decimal(summary.get("diferencia_residual_pendiente"))
            state = "finalizado" if residual == 0 and not any(not d.get("resuelto") for d in result.get("diagnosticos", [])) else "finalizado_con_pendientes"
            new_job = {**{k: copy.deepcopy(v) for k,v in job.items() if k not in ("sustituido_por", "resultado", "vinculacion_cuenta")}, "id": new_id, "usuario_creador_id": scope["user_id"], "estado": state, "resultado": result, "ajustes_lectura": preview["ajustes_lectura"], "cuenta_seleccionada": account, "vinculacion_cuenta": preview["vinculacion"], "version": version, "version_de": str(job["id"]), "grupo_version": job.get("grupo_version") or str(job["id"]), "creado_en": now, "actualizado_en": now, "finalizado_en": now, "responsable": scope["user_id"], "responsable_nombre": scope.get("user_name")}
            cursor.execute("SELECT set_config('contared.actor_id', %s, true)", [scope["user_id"]])
            cursor.execute("""INSERT INTO contared.trabajos_conciliacion_directa (id,empresa_id,pais_codigo,usuario_creador_id,banco_id,cuenta_id,moneda_codigo,periodo_sugerido,estado,estado_historial,responsable_nombre,version,diferenciado_residual,vinculacion_estado,progreso,resultado,actualizado_en) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'vinculado',%s,%s::jsonb,NOW())""", [new_id,scope["company_id"],scope["country_code"],scope["user_id"],account["banco_id"],job["cuenta_id"],account["moneda_codigo"],period,state,state,scope.get("user_name"),version,str(residual) if residual is not None else "",json.dumps(job.get("progreso",[])),json.dumps(result,ensure_ascii=False)])
            direct._write_json(target / "metadata.json", new_job)
            record.update({"estado": "aplicada", "nuevo_trabajo_id": new_id, "confirmado_en": now})
            direct._write_json(proposal_path, record)
        return direct._job_response(target, new_job)
    except Exception:
        if created_target and target is not None and target.resolve().parent == direct._safe_scope_path(scope).resolve() and target.exists(): shutil.rmtree(target)
        if original_record.get("estado") != "aplicada": direct._write_json(proposal_path, original_record)
        raise


@contextmanager
def _proposal_lock(job_dir, proposal_id):
    path = Path(job_dir) / "propuestas_ia" / f"{UUID(str(proposal_id))}.lock"
    with path.open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0: handle.write(b"0"); handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValidationError({"detail": "Esta propuesta ya se está procesando. Esperá un momento antes de reintentar."}) from None
        try: yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _confirm(scope, job_dir, job, record, preview_hash):
    with _proposal_lock(job_dir, record["id"]):
        return _confirm_locked(scope, job_dir, job, record, preview_hash)


class AiChangePreviewView(APIView):
    def post(self, request, job_id, proposal_id):
        from contared_api.ai_assistance import ReconciliationAssistanceView
        scope, job = ReconciliationAssistanceView._job(request, job_id)
        if scope["role"] not in ("administrador", "auxiliar"): raise PermissionDenied("Solo administradores y auxiliares pueden revisar cambios aplicables.")
        job_dir = direct._job_path(scope, job_id)
        record = _record(job_dir, proposal_id, scope)
        if record["trabajo_id"] != str(job_id): raise NotFound()
        if record["estado"] == "aplicada": raise ValidationError({"detail": "La propuesta ya fue aplicada. Abrí la versión nueva."})
        with _proposal_lock(job_dir, proposal_id):
            record = _record(job_dir, proposal_id, scope)
            if record["estado"] == "aplicada": raise ValidationError({"detail": "La propuesta ya fue aplicada."})
            return Response(_run_preview(scope, job_dir, job, record))


class AiChangeConfirmView(APIView):
    def post(self, request, job_id, proposal_id):
        from contared_api.ai_assistance import ReconciliationAssistanceView
        scope, job = ReconciliationAssistanceView._job(request, job_id)
        if scope["role"] not in ("administrador", "auxiliar"): raise PermissionDenied("No tenés permiso para aplicar cambios.")
        if request.data.get("confirmar") is not True: raise ValidationError({"detail": "Confirmá expresamente la versión mostrada en la vista previa."})
        job_dir = direct._job_path(scope, job_id)
        record = _record(job_dir, proposal_id, scope)
        if record["trabajo_id"] != str(job_id): raise NotFound()
        try: result = _confirm(scope, job_dir, job, record, request.data.get("huella_preview"))
        except DatabaseError: raise DatabaseUnavailable() from None
        return Response(result, status=201)
