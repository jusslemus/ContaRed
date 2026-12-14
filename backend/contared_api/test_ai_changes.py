import copy
import json
from contextlib import ExitStack, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.db import connections
from django.test import SimpleTestCase
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate
from openpyxl import Workbook

from contared_api.authentication import SupabaseUser
from contared_api import ai_changes as changes
from contared_api import direct_reconciliation as direct
from contared_api.ai_documents import read_job_documents


class AiChangesTests(SimpleTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(self.settings(DIRECT_RECONCILIATION_STORAGE_DIR=Path(self.temp.name)))
        self.scope = {"user_id": str(uuid4()), "company_id": str(uuid4()), "country_code": "SV", "role": "administrador", "user_name": "Persona de prueba"}
        self.account = {"id": str(uuid4()), "banco_id": str(uuid4()), "numero": "0000000001", "moneda_codigo": "USD", "banco": "Banco de Prueba"}
        self.job = {"id": str(uuid4()), "empresa_id": self.scope["company_id"], "pais_codigo": "SV", "cuenta_id": self.account["id"], "banco_id": self.account["banco_id"], "moneda_codigo": "USD", "cuenta_seleccionada": self.account, "estado": "preparado", "periodo_sugerido": "2026-10", "version": 1, "progreso": [], "creado_en": "2026-10-31T10:00:00+00:00", "actualizado_en": "2026-10-31T10:00:00+00:00", "archivos": [{"nombre": "Banco.xlsx"}, {"nombre": "Libros.xlsx"}]}
        self.root = direct._safe_scope_path(self.scope) / self.job["id"]
        (self.root / "originales").mkdir(parents=True)
        for name, rows in (("Banco.xlsx", [["Fecha", "Referencia", "Descripción", "Debe", "Haber", "Saldo", "Saldo de cierre"], ["2026-10-01", "test", "Ingreso ficticio", 0, 10, 120, 150]]), ("Libros.xlsx", [["Fecha", "Referencia", "Descripción", "Monto", "Saldo"], ["2026-10-01", "test", "Ingreso ficticio", 10, 100]])):
            wb = Workbook(); ws = wb.active; ws.title = "Datos"
            for row in rows: ws.append(row)
            wb.save(self.root / "originales" / name); wb.close()
        self.stack.enter_context(patch.object(direct, "recognize_workbook", side_effect=self.recognize))
        self.stack.enter_context(patch.object(direct, "_validate_job_account", return_value=(self.account, None)))
        self.stack.enter_context(patch.object(direct, "_authorized_accounts_for_scope", return_value=[self.account]))
        self.stack.enter_context(patch.object(direct, "_validate_account_result", return_value=([], None)))
        self.stack.enter_context(patch.object(direct, "_historical_difference_evidence"))
        self.job["resultado"] = direct._analyze_files(self.root, "SV", period="2026-10")
        direct._write_json(self.root / "metadata.json", self.job)
        self.original = (self.root / "metadata.json").read_bytes()
        self.files = {p.name: p.read_bytes() for p in (self.root / "originales").iterdir()}
        document = read_job_documents(self.root, self.job, "saldo encabezados")
        self.evidence = {"evidencias": [{"id": "S"}, *document["evidencias"]]}

    def recognize(self, path):
        bank = path.name == "Banco.xlsx"
        return {"reconocido": True, "origen_sugerido": "banco" if bank else "libros", "hoja": "Datos", "fila_encabezados": 1, "mapping": {"fecha": "A", "referencia": "B", "descripcion": "C", **({"salida": "D", "entrada": "E", "saldo_origen": "F"} if bank else {"monto": "D", "saldo_origen": "E"})}, "date_format": "%Y-%m-%d", "contexto": {"pais_codigo": "SV", "cuenta_bancaria": "0000000001", "periodo_declarado": "2026-10", "moneda_codigo": "USD", "banco": "Banco de Prueba"}}

    def proposal(self, mapping=False):
        ref = next(row["id"] for row in self.evidence["evidencias"] if row.get("archivo") == "Banco.xlsx" and row["fila"] == (1 if mapping else 2))
        change = {"tipo": "corregir_lectura", "archivo": "Banco.xlsx", "hoja": "Datos", "origen": "banco", "fila_encabezados": 1, "mapping": {"fecha": "A", "referencia": "B", "salida": "D", "entrada": "E", "saldo_origen": "G"}, "date_format": "%Y-%m-%d"} if mapping else {"tipo": "saldo_desde_documento", "archivo": "Banco.xlsx", "hoja": "Datos", "origen": "banco", "fila": 2, "columna": "G"}
        return {"motivo": "El documento identifica un saldo de cierre en otra columna.", "evidencias": [ref], "cambios": [change]}

    def register(self, mapping=False):
        result = changes.register_proposal(self.scope, self.root, self.job, self.proposal(mapping), self.evidence)
        return changes._record(self.root, result["id"], self.scope)

    def assert_originals(self):
        self.assertEqual((self.root / "metadata.json").read_bytes(), self.original)
        self.assertEqual({p.name:p.read_bytes() for p in (self.root / "originales").iterdir()}, self.files)

    def test_preview_reads_actual_cell_and_recalculates_without_forcing_zero(self):
        record = self.register()
        preview = changes._run_preview(self.scope, self.root, self.job, record)
        self.assertEqual(preview["antes"]["saldo_final_banco"], "120")
        self.assertEqual(preview["despues"]["saldo_final_banco"], "150")
        self.assertEqual(preview["despues"]["diferencia_original"], "50")
        self.assert_originals()

    def test_mapping_correction_uses_real_headers_and_originals(self):
        record = self.register(mapping=True)
        preview = changes._run_preview(self.scope, self.root, self.job, record)
        self.assertEqual(preview["despues"]["saldo_final_banco"], "150")
        self.assert_originals()

    def test_arbitrary_balance_unknown_action_and_foreign_document_are_rejected(self):
        for alter in (lambda spec: spec["cambios"][0].update(monto="0"), lambda spec: spec["cambios"][0].update(tipo="crear_asiento"), lambda spec: spec["cambios"][0].update(archivo="../otro.xlsx")):
            spec = self.proposal(); alter(spec)
            with self.assertRaises(ValidationError): changes.register_proposal(self.scope, self.root, self.job, spec, self.evidence)
        self.assert_originals()

    def test_plain_movement_amount_cannot_be_used_as_a_balance(self):
        spec = self.proposal(); spec["cambios"][0]["columna"] = "C"
        with self.assertRaises(ValidationError): changes.register_proposal(self.scope, self.root, self.job, spec, self.evidence)

    def test_unknown_header_column_and_source_row_are_rejected(self):
        for field, value in (("fila_encabezados", 99), ("mapping", {"fecha": "A", "monto": "ZZ"})):
            spec = self.proposal(mapping=True); spec["cambios"][0][field] = value
            with self.assertRaises(ValidationError): changes.register_proposal(self.scope, self.root, self.job, spec, self.evidence)

    def test_expired_proposal_or_changed_original_cannot_be_previewed(self):
        record = self.register(); record["vence_en"] = "2000-01-01T00:00:00+00:00"
        with self.assertRaises(ValidationError): changes._run_preview(self.scope, self.root, self.job, record)
        record = self.register(); (self.root / "originales" / "Banco.xlsx").write_bytes(b"changed")
        with self.assertRaises(ValidationError): changes._run_preview(self.scope, self.root, self.job, record)

    def test_proposal_cannot_cross_users_or_roles(self):
        record = self.register()
        for key, value in (("user_id", str(uuid4())), ("role", "lector"), ("company_id", str(uuid4())), ("country_code", "GT")):
            with self.assertRaises(NotFound): changes._record(self.root, record["id"], {**self.scope, key: value})

    def database(self):
        cursor = MagicMock(); cursor.fetchone.return_value = (2,)
        cursor_context = MagicMock(); cursor_context.__enter__.return_value = cursor
        self.stack.enter_context(patch.object(changes.transaction, "atomic", side_effect=lambda: nullcontext()))
        self.stack.enter_context(patch.object(connections["default"], "cursor", return_value=cursor_context))
        return cursor

    def test_confirmation_creates_saved_version_and_repeat_is_idempotent(self):
        record = self.register(); preview = changes._run_preview(self.scope, self.root, self.job, record)
        self.database()
        result = changes._confirm(self.scope, self.root, self.job, record, preview["huella_preview"])
        self.assertNotEqual(result["id"], self.job["id"])
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["resultado"]["resumen"]["saldo_final_banco"], "150")
        repeat = changes._confirm(self.scope, self.root, self.job, record, preview["huella_preview"])
        self.assertEqual(repeat["id"], result["id"])
        self.assert_originals()

    def test_confirmation_without_preview_or_with_changed_preview_is_rejected(self):
        record = self.register(); self.database()
        with self.assertRaises(ValidationError): changes._confirm(self.scope, self.root, self.job, record, "none")
        preview = changes._run_preview(self.scope, self.root, self.job, record)
        with self.assertRaises(ValidationError): changes._confirm(self.scope, self.root, self.job, record, "other")
        self.assert_originals()

    def test_failed_database_save_preserves_original_and_allows_retry(self):
        record = self.register(); preview = changes._run_preview(self.scope, self.root, self.job, record)
        cursor = self.database()
        def fail(query, params=None):
            if query.startswith("INSERT"): raise changes.DatabaseError("synthetic")
        cursor.execute.side_effect = fail
        with self.assertRaises(changes.DatabaseError): changes._confirm(self.scope, self.root, self.job, record, preview["huella_preview"])
        self.assertEqual(changes._record(self.root, record["id"], self.scope)["estado"], "previsualizada")
        self.assertEqual(len(list(direct._safe_scope_path(self.scope).glob("*/metadata.json"))), 1)
        self.assert_originals()

    def test_read_only_role_and_missing_confirmation_do_not_execute_changes(self):
        factory = APIRequestFactory(); record = self.register()
        for role, body, expected in (("lector", {"confirmar": True}, 403), ("administrador", {}, 400)):
            request = factory.post("/", body, format="json"); force_authenticate(request, user=SupabaseUser(auth_user_id=uuid4()))
            with patch("contared_api.ai_assistance.ReconciliationAssistanceView._job", return_value=({**self.scope, "role": role}, self.job)), patch.object(changes, "_confirm") as confirm:
                response = changes.AiChangeConfirmView.as_view()(request, job_id=self.job["id"], proposal_id=record["id"])
                self.assertEqual(response.status_code, expected); confirm.assert_not_called()
