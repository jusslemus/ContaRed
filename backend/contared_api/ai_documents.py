"""Bounded, read-only retrieval from originals of the authorized current job."""
import hashlib
import json
import re
import unicodedata
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from contared_api.imports import _normalize_xls

MAX_FILES = 20
MAX_ROWS = 5000
MAX_TOTAL_ROWS = 20000
MAX_COLUMNS = 32
MAX_DOCUMENT_ROWS = 180
MAX_CONTEXT_CHARS = 110000


def _text(value):
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    text = str(value)
    text = re.sub(r"(?i)sk-(?:cp|api)-[a-z0-9_-]+", "[clave omitida]", text)
    return text[:240]


def _normalized(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value.lower()) if not unicodedata.combining(c))


def _declared_names(job):
    entries = list(job.get("archivos") or []) + list((job.get("resultado") or {}).get("archivos") or [])
    names = []
    for entry in entries:
        name = entry.get("nombre") if isinstance(entry, dict) else entry if isinstance(entry, str) else None
        if name and Path(name).name == name and not any(c in name for c in ("/", "\\")) and name.lower().endswith((".xls", ".xlsx")) and name not in names:
            names.append(name)
    return names[:MAX_FILES]


def read_job_documents(job_dir, job, question):
    job_root = Path(job_dir).resolve()
    original_path = job_root / "originales"
    root = original_path.resolve()
    if original_path.is_symlink() or root.parent != job_root:
        return {"documentos": [{"archivo": None, "aviso": "Los originales no están disponibles en el ámbito autorizado.", "filas_compartidas": 0, "lectura_completa": False}], "evidencias": [], "huella_originales": "fuera_de_ambito"}
    terms = set(re.findall(r"[a-z0-9]{3,}", _normalized(question))) - {"que", "por", "los", "las", "del", "una", "con", "para", "como", "hay", "esta", "este", "tiene", "puedes", "cual", "son", "porfavor"}
    # Whole numeric tokens distinguish cheque numbers from equal amounts or substrings.
    numeric_terms = {term for term in terms if term.isdigit()}
    documents, evidence, versions = [], [], []
    total_rows = 0
    remaining = MAX_CONTEXT_CHARS
    names = _declared_names(job)
    for file_index, name in enumerate(names, 1):
        source = root / name
        info = {"archivo": name, "filas_revisadas": 0, "filas_compartidas": 0, "lectura_completa": False}
        documents.append(info)
        if source.is_symlink() or source.resolve().parent != root or not source.is_file():
            info["aviso"] = "El original no está disponible en este trabajo."
            versions.append([name, "ausente"])
            continue
        if source.stat().st_size > 10 * 1024 * 1024:
            info["aviso"] = "El archivo supera el límite de lectura."
            versions.append([name, "excede_limite"])
            continue
        content = source.read_bytes()
        versions.append([name, hashlib.sha256(content).hexdigest()])
        if total_rows >= MAX_TOTAL_ROWS or remaining < 1200:
            info["aviso"] = "Se alcanzó el límite de contexto; este documento no fue leído."
            continue
        candidates = []
        try:
            with TemporaryDirectory() as temporary:
                synthetic_rows = {}
                path = BytesIO(content)
                if not content.startswith(b"PK"):
                    converted = Path(temporary) / "original.xlsx"
                    import xlrd
                    legacy = xlrd.open_workbook(file_contents=content, on_demand=True)
                    try:
                        original_counts = {sheet.name: sheet.nrows for sheet in legacy.sheets()}
                    finally:
                        legacy.release_resources()
                    _normalize_xls(source, converted)
                    synthetic_rows = original_counts
                    path = converted
                else:
                    with ZipFile(BytesIO(content)) as archive:
                        if len(archive.infolist()) > 2000 or sum(item.file_size for item in archive.infolist()) > 100 * 1024 * 1024:
                            raise ValueError("Archivo expandido demasiado grande")
                workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
                try:
                    info["lectura_completa"] = True
                    for sheet_index, sheet in enumerate(workbook, 1):
                        if total_rows >= MAX_TOTAL_ROWS:
                            info["lectura_completa"] = False
                            break
                        scanned = 0
                        row_offset = int(sheet.title in synthetic_rows and sheet.max_row == synthetic_rows[sheet.title] + 1)
                        cap = min(MAX_ROWS, MAX_TOTAL_ROWS - total_rows)
                        if (sheet.max_row or 0) > cap or (sheet.max_column or 0) > MAX_COLUMNS:
                            info["lectura_completa"] = False
                        rows_for_sheet = []
                        for row_number, row in enumerate(sheet.iter_rows(max_row=min(sheet.max_row or cap, cap), max_col=min(sheet.max_column or MAX_COLUMNS, MAX_COLUMNS), values_only=True), 1):
                            scanned += 1
                            original_row = row_number - row_offset
                            if original_row < 1:
                                continue
                            cells = []
                            for index, value in enumerate(row):
                                if value is None:
                                    continue
                                text = _text(value)
                                cell = {"columna": get_column_letter(index + 1), "valor": text}
                                if isinstance(value, str) and value.startswith("="):
                                    cell["es_formula"] = True
                                    cell["nota"] = "Fórmula original sin cálculo; no representa por sí sola un saldo validado."
                                cells.append(cell)
                            if not cells:
                                continue
                            searchable = _normalized(" ".join(cell["valor"] for cell in cells))
                            tokens = set(re.findall(r"[a-z0-9]+", searchable))
                            score = len((terms - numeric_terms) & tokens) * 4 + len(numeric_terms & tokens) * 60
                            if any(word in searchable for word in ("saldo", "total", "fecha", "referencia", "debe", "haber")):
                                score += 3
                            if original_row <= 8:
                                score += 12
                            rows_for_sheet.append((score, original_row, {"id": f"F{file_index}H{sheet_index}R{original_row}", "tipo": "fila_documento", "archivo": name, "hoja": sheet.title, "fila": original_row, "celdas": cells}))
                        # Keep first/header/closing rows and prioritize matches for this question.
                        for score, number, row in rows_for_sheet[-5:]:
                            candidates.append((score + 12, sheet_index, number, row))
                        candidates.extend((score, sheet_index, number, row) for score, number, row in rows_for_sheet)
                        total_rows += scanned
                        info["filas_revisadas"] += scanned
                finally:
                    workbook.close()
        except Exception:
            # Never return parser exceptions, filesystem paths or credential-bearing data.
            info["lectura_completa"] = False
            info["aviso"] = "No fue posible leer este original; no se asumió su contenido."
            continue
        unique, selected = set(), []
        file_budget = remaining // max(1, len(names) - file_index + 1)
        for _, sheet_index, row_number, row in sorted(candidates, key=lambda item: (-item[0], item[1], item[2])):
            identity = row["id"]
            if identity in unique:
                continue
            unique.add(identity)
            size = len(json.dumps(row, ensure_ascii=False))
            if len(selected) >= MAX_DOCUMENT_ROWS or size > file_budget:
                continue
            remaining -= size
            file_budget -= size
            selected.append(row)
        selected.sort(key=lambda row: row["id"])
        evidence.extend(selected)
        info["filas_compartidas"] = len(selected)
        info["seleccion_parcial"] = len(unique) > len(selected) or not info["lectura_completa"]
    if not documents:
        documents.append({"archivo": None, "aviso": "Los documentos originales no están disponibles; solo se puede consultar el resultado guardado.", "filas_compartidas": 0, "lectura_completa": False})
    return {"documentos": documents, "evidencias": evidence, "huella_originales": hashlib.sha256(json.dumps(versions, sort_keys=True).encode()).hexdigest()}
