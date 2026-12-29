"""Manual physical custody, independent of financial reconciliation and collection."""
import copy
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation

LABELS = {"en_oficina": "En oficina", "en_recepcion": "En recepción", "entregado": "Entregado"}


def options(country):
    return ["en_oficina", "en_recepcion", "entregado"] if country == "SV" else ["en_oficina", "entregado"]


def source_of(movement, evidence=None):
    original = movement.get("datos_originales") or {}
    evidence = evidence or {}
    return {"archivo": evidence.get("archivo") or original.get("archivo"),
            "hoja": evidence.get("hoja") or original.get("hoja"),
            "fila": evidence.get("fila") or movement.get("fila_origen") or movement.get("fila")}


def identity(movement, evidence):
    source = source_of(movement, evidence)
    number = movement.get("numero_cheque") or movement.get("numero_documento") or movement.get("referencia") or ""
    try:
        amount = str(abs(Decimal(str(movement.get("monto")))).quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError):
        amount = str(movement.get("monto") or "")
    data = [str(source.get(k) or "") for k in ("archivo", "hoja", "fila")] + [str(number), amount]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def outstanding(result):
    """Only outstanding sources; never bank-only payments or cancelled cheques."""
    found = {}
    def add(movement, evidence, number=None, amount=None, side="Contabilidad", additional=None, cutoff=None, status=None):
        source = source_of(movement, evidence)
        editable = bool(source["archivo"] and source["hoja"] and source["fila"])
        key = identity(movement, source)
        found[key] = {"id": key, "evidencia": source, "movimiento": movement,
                      "numero": number or movement.get("numero_cheque") or movement.get("numero_documento") or movement.get("referencia"),
                      "importe": amount if amount is not None else movement.get("monto"), "lado": side,
                      "editable": editable, "evidencias_adicionales": additional or [],
                      "periodo_corte": cutoff, "situacion_al_corte": status}
    integration = result.get("integracion_cheques")
    if integration is not None:
        for item in integration:
            rows = item.get("filas") or []
            if rows:
                primary = rows[0]
                add(primary["movimiento"], primary.get("evidencia"), item.get("numero"), item.get("importe"), primary.get("lado", "Contabilidad"), [row.get("evidencia") or {} for row in rows[1:]])
    else:
        for cut in result.get("cheques") or []:
            for record in cut.get("registros") or []:
                if record.get("cobro_identificado") or record.get("exclusion_revision") or record.get("estado_al_corte") == "cobrado_identificado_en_banco":
                    continue
                add(record, {"archivo": record.get("archivo") or cut.get("nombre"), "hoja": record.get("hoja"), "fila": record.get("fila")}, side="Corte histórico", cutoff=cut.get("periodo_corte"), status=record.get("estado_al_corte"))
        process = result.get("proceso_conciliacion") or {}
        excluded = set(result.get("movimientos_revisados_ids") or [])
        for group in process.get("agrupaciones_confirmadas") or []:
            if group.get("verificado"):
                excluded.update(group.get("contabilidad_ids") or [])
        for group in (process.get("anulaciones_identificadas") or {}).get("contabilidad") or []:
            if Decimal(str(group.get("neto") or 0)) == 0:
                excluded.update(row.get("id") or row.get("movimiento_id") for row in group.get("movimientos") or [])
        pending = (process.get("movimientos_sin_contraparte") or {}).get("contabilidad") or []
        for item in pending:
            if (item.get("id") or item.get("movimiento_id")) in excluded:
                continue
            movement = item.get("movimiento") or item
            explicit = str(movement.get("numero_cheque") or "").strip().strip("0")
            description = str(movement.get("descripcion") or "")
            try:
                negative = Decimal(str(movement.get("monto"))) < 0
            except (InvalidOperation, ValueError):
                negative = False
            if negative and (explicit or re.search(r"\bcheques?\b", description, re.I) or movement.get("codigo_tt") == "CQ") and not re.search(r"rechaz|devuelt|devoluci", description, re.I):
                add(movement, item.get("evidencia"))
    return list(found.values())


def controls(result):
    saved = result.get("ubicaciones_cheques") or {}
    return [{**item, "ubicacion": saved.get(item["id"]) or {}, "estado_cobro": "No cobrado"} for item in outstanding(result)]


def update(result, key, state, country, actor, now):
    if state not in options(country):
        raise ValueError("La ubicación no es válida para este país.")
    if not any(item["id"] == key and item["editable"] for item in outstanding(result)):
        raise ValueError("El cheque ya no está en circulación o no pertenece a esta conciliación.")
    values = result.setdefault("ubicaciones_cheques", {})
    previous = copy.deepcopy(values.get(key))
    values[key] = {"estado": state, "etiqueta": LABELS[state], "usuario_id": actor["user_id"],
                   "usuario_nombre": actor.get("user_name"), "fecha": now}
    result.setdefault("historial_ubicaciones_cheques", []).append({"cheque_id": key, "anterior": previous, **values[key]})
    result.pop("control_cheques_fisicos", None)


def carry(previous, current):
    allowed = {item["id"] for item in outstanding(current)}
    current["ubicaciones_cheques"] = {key: copy.deepcopy(value) for key, value in (previous.get("ubicaciones_cheques") or {}).items() if key in allowed}
    current["historial_ubicaciones_cheques"] = copy.deepcopy(previous.get("historial_ubicaciones_cheques") or [])


def label(result, movement, evidence):
    value = (result.get("ubicaciones_cheques") or {}).get(identity(movement, evidence)) or {}
    return LABELS.get(value.get("estado"), "Sin registrar")


def description(movement):
    parts = [str(movement.get(key) or "").strip() for key in ("beneficiario", "descripcion")]
    return " · ".join(dict.fromkeys(part for part in parts if part)) or "-"


def missing_locations(result, country):
    allowed = options(country)
    return [item for item in controls(result) if item["ubicacion"].get("estado") not in allowed]
