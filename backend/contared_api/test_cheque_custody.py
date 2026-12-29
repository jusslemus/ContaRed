import copy
import json
import tempfile
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase
from openpyxl import load_workbook
from rest_framework.test import APIRequestFactory, force_authenticate
from contared_api import cheque_custody as custody
from contared_api.authentication import SupabaseUser
from contared_api.direct_reconciliation import DirectReconciliationDetailView, DirectReconciliationReportView


def sample():
    movement = {"fecha": "2026-12-01", "numero_cheque": "2530", "referencia": "2530", "descripcion": "Pago de horas extras", "beneficiario": "Justin", "monto": "-100.00"}
    return {"resumen": {"saldo_final_banco": "500.00", "saldo_final_contabilidad": "400.00", "diferencia_original": "100.00"},
            "contexto_resultado": {"periodo": "2026-12", "moneda": "USD"},
            "integracion_cheques": [{"numero": "2530", "referencia": "2530", "importe": "100.00", "motivo": "Sin cobro", "filas": [{"id": "books:0", "lado": "Contabilidad", "movimiento": movement, "evidencia": {"archivo": "Libros.xlsx", "hoja": "Datos", "fila": 3}}]}]}


class ChequeCustodyTests(SimpleTestCase):
    def setUp(self):
        self.result = sample()
        self.key = custody.controls(self.result)[0]["id"]
        self.actor = {"user_id": "usuario", "user_name": "Ana"}

    def update(self, state, country="SV"):
        custody.update(self.result, self.key, state, country, self.actor, "2026-12-17T10:00:00+00:00")

    def test_sv_three_locations_and_gt_two(self):
        for state in ("en_oficina", "en_recepcion", "entregado"):
            self.update(state)
        with self.assertRaises(ValueError): self.update("en_recepcion", "GT")
        for state in ("en_oficina", "entregado"): self.update(state, "GT")

    def test_delivered_stays_unpaid_and_does_not_change_money_or_matches(self):
        before = copy.deepcopy(self.result)
        self.update("entregado")
        self.assertEqual(self.result["resumen"], before["resumen"])
        self.assertEqual(self.result["integracion_cheques"], before["integracion_cheques"])
        self.assertEqual(custody.controls(self.result)[0]["estado_cobro"], "No cobrado")
        self.assertEqual(len(custody.controls(self.result)), 1)
        self.assertEqual(self.result["historial_ubicaciones_cheques"][0]["usuario_nombre"], "Ana")

    def test_unknown_or_cleared_cheque_cannot_receive_a_location(self):
        with self.assertRaises(ValueError): custody.update(self.result, "inventado", "en_oficina", "GT", self.actor, "now")
        self.result["integracion_cheques"] = []
        with self.assertRaises(ValueError): self.update("entregado")

    def test_unregistered_is_not_assumed_in_office(self):
        entry = custody.controls(self.result)[0]
        self.assertEqual(custody.label(self.result, entry["movimiento"], entry["evidencia"]), "Sin registrar")

    def test_recalculation_preserves_only_the_same_source_and_amount(self):
        self.update("en_recepcion")
        recalculated = sample()
        custody.carry(self.result, recalculated)
        self.assertEqual(custody.controls(recalculated)[0]["ubicacion"]["estado"], "en_recepcion")
        changed = sample()
        changed["integracion_cheques"][0]["filas"][0]["movimiento"]["monto"] = "-200.00"
        custody.carry(self.result, changed)
        self.assertEqual(changed["ubicaciones_cheques"], {})
        self.assertEqual(len(changed["historial_ubicaciones_cheques"]), 1)

    def test_historical_cleared_and_cancelled_never_become_custody_candidates(self):
        pending = {"numero_documento": "100", "monto": "25.00", "descripcion": "Cheque", "hoja": "Datos", "fila": 2}
        result = {"cheques": [{"nombre": "Corte.xlsx", "registros": [pending, {**pending, "fila": 3, "cobro_identificado": [{}]}, {**pending, "fila": 4, "exclusion_revision": True}]}]}
        self.assertEqual(len(custody.controls(result)), 1)
        self.assertEqual(custody.controls(result)[0]["numero"], "100")

    def test_bank_only_payment_is_not_an_outstanding_cheque(self):
        self.assertEqual(custody.controls({"proceso_conciliacion": {"movimientos_sin_contraparte": {"banco": [{"movimiento": {"numero_cheque": "2530", "monto": "-100"}}]}}}), [])

    def test_resolved_or_reviewed_pending_rows_do_not_reappear_in_reports(self):
        movement = sample()["integracion_cheques"][0]["filas"][0]
        row = {**movement, "movimiento_id": "books:0"}
        for extra in ({"movimientos_revisados_ids": ["books:0"]}, {"proceso_conciliacion": {"agrupaciones_confirmadas": [{"verificado": True, "contabilidad_ids": ["books:0"]}]}}):
            result = {"proceso_conciliacion": {"movimientos_sin_contraparte": {"contabilidad": [row]}}}
            if "proceso_conciliacion" in extra:
                result["proceso_conciliacion"].update(extra["proceso_conciliacion"])
            else:
                result.update(extra)
            self.assertEqual(custody.controls(result), [])

    def test_missing_evidence_still_prints_but_cannot_be_edited(self):
        self.result["integracion_cheques"][0]["filas"][0]["evidencia"] = {}
        entry = custody.controls(self.result)[0]
        self.assertFalse(entry["editable"])
        with self.assertRaises(ValueError): custody.update(self.result, entry["id"], "en_oficina", "GT", self.actor, "now")

    def test_excel_and_pdf_include_payee_custody_and_unpaid_status(self):
        self.update("en_oficina")
        view = DirectReconciliationReportView()
        scope = {"company_id": "empresa", "country_code": "SV"}
        job = {"pais_codigo": "SV", "periodo_sugerido": "2026-12", "estado": "preparado"}
        workbook = load_workbook(view._xlsx(scope, job, self.result))
        values = [[cell.value for cell in row] for row in workbook["Cheques en circulación"]]
        cheque = next(row for row in values if "2530" in row)
        self.assertTrue(any("Justin · Pago de horas extras" in str(cell) for cell in cheque))
        self.assertIn("No cobrado", cheque)
        self.assertIn("En oficina", cheque)
        from reportlab.platypus import Table
        tables = []
        def capture(data, *args, **kwargs):
            tables.extend([[cell.getPlainText() if hasattr(cell, "getPlainText") else cell for cell in row] for row in data])
            return Table(data, *args, **kwargs)
        output = BytesIO()
        with patch("contared_api.direct_reconciliation.Table", side_effect=capture):
            view._pdf_summary(output, scope, job, self.result)
        self.assertTrue(output.getvalue().startswith(b"%PDF"))
        cheque = next(row for row in tables if row[0] == "2530")
        self.assertTrue(any("Justin · Pago de horas extras" in str(cell) for cell in cheque))
        self.assertIn("En oficina", cheque)
        self.assertFalse(any("No cobrado" in str(cell) or "Sin registrar" in str(cell) for cell in cheque))


class ChequeCustodyEndpointTests(SimpleTestCase):
    def test_persists_in_saved_result_with_account_scope_and_audit(self):
        module = "contared_api.direct_reconciliation"
        scope = {"user_id": str(uuid4()), "user_name": "Ana", "company_id": str(uuid4()), "country_code": "SV", "role": "auxiliar"}
        account = str(uuid4()); job_id = uuid4()
        result = sample(); key = custody.controls(result)[0]["id"]
        job = {"id": str(job_id), "cuenta_id": account, "pais_codigo": "SV", "empresa_id": scope["company_id"], "estado": "finalizado_con_pendientes", "progreso": [], "archivos": [], "creado_en": "", "actualizado_en": "", "resultado": result}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); metadata = root / "metadata.json"
            metadata.write_text(json.dumps(job), encoding="utf-8")
            with patch(f"{module}._access", return_value=scope), patch(f"{module}._job_path", return_value=root), patch(f"{module}._load_persisted_job", return_value=(root, job)), patch(f"{module}.transaction.atomic"), patch(f"{module}.connection") as database:
                def submit(account_id, state="en_recepcion"):
                    request = APIRequestFactory().post("/", {"accion": "ubicacion_cheque", "cuenta_id": account_id, "cheque_id": key, "ubicacion": state}, format="json")
                    force_authenticate(request, user=SupabaseUser(scope["user_id"]))
                    return DirectReconciliationDetailView.as_view()(request, job_id=job_id)
                self.assertEqual(submit(str(uuid4())).status_code, 400)
                self.assertEqual(json.loads(metadata.read_text(encoding="utf-8"))["resultado"], result)
                response = submit(account)
                self.assertEqual(response.status_code, 200)
                stored = json.loads(metadata.read_text(encoding="utf-8"))["resultado"]
                self.assertEqual(stored["ubicaciones_cheques"][key]["estado"], "en_recepcion")
                self.assertEqual(stored["resumen"], result["resumen"])
                calls = database.cursor.return_value.__enter__.return_value.execute.call_args_list
                update = next(call for call in calls if "UPDATE contared.trabajos" in call.args[0])
                self.assertEqual(update.args[1][-3:], [scope["company_id"], "SV", account])
                scope["role"] = "lector"
                self.assertEqual(submit(account, "entregado").status_code, 403)
                self.assertEqual(json.loads(metadata.read_text(encoding="utf-8"))["resultado"], stored)


class ChequeReportLocationTests(SimpleTestCase):
    def setUp(self):
        self.result = sample()
        self.scope = {"user_id": str(uuid4()), "company_id": "empresa", "country_code": "GT", "role": "auxiliar"}
        self.job = {"cuenta_id": "cuenta", "resultado": self.result}

    def report(self, report_format):
        request = APIRequestFactory().get("/", {"formato": report_format, "cuenta_id": "cuenta"})
        force_authenticate(request, user=SupabaseUser(self.scope["user_id"]))
        module = "contared_api.direct_reconciliation"
        with patch(f"{module}._access", return_value=self.scope), patch(f"{module}._load_persisted_job", return_value=(Path("."), self.job)), patch.object(DirectReconciliationReportView, "_xlsx", return_value=BytesIO(b"excel")) as excel, patch.object(DirectReconciliationReportView, "_pdf_summary") as pdf:
            response = DirectReconciliationReportView.as_view()(request, job_id=uuid4())
            return response, excel.call_count + pdf.call_count

    def select(self, state, country="GT"):
        key = custody.controls(self.result)[0]["id"]
        custody.update(self.result, key, state, country, self.scope, "2026-12-29T10:00:00Z")

    def test_missing_location_blocks_pdf_and_excel_without_modifying_results(self):
        before = copy.deepcopy(self.result)
        for report_format in ("pdf", "xlsx"):
            response, calls = self.report(report_format)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data["codigo"], "ubicaciones_cheques_pendientes")
            self.assertEqual(str(response.data["cheques_pendientes"][0]["numero"]), "2530")
            self.assertEqual(calls, 0)
            self.assertEqual(self.result, before)

    def test_office_and_delivered_allow_reports_and_keep_financial_values(self):
        summary = copy.deepcopy(self.result["resumen"])
        for state in ("en_oficina", "entregado"):
            self.select(state)
            for report_format in ("pdf", "xlsx"):
                response, calls = self.report(report_format)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(calls, 1)
                self.assertEqual(self.result["resumen"], summary)

    def test_reception_only_allows_reports_in_sv(self):
        self.select("en_recepcion", "SV")
        self.assertEqual(self.report("pdf")[0].status_code, 400)
        self.scope["country_code"] = "SV"
        self.assertEqual(self.report("pdf")[0].status_code, 200)

    def test_every_outstanding_cheque_needs_a_location(self):
        second = copy.deepcopy(self.result["integracion_cheques"][0])
        second["filas"][0]["evidencia"]["fila"] = 4
        self.result["integracion_cheques"].append(second)
        self.select("en_oficina")
        self.assertEqual(len(custody.missing_locations(self.result, "GT")), 1)
        self.assertEqual(self.report("pdf")[0].status_code, 400)

    def test_no_outstanding_cheques_does_not_block_reports(self):
        self.result["integracion_cheques"] = []
        self.assertEqual(self.report("pdf")[0].status_code, 200)


class BankOnlyDepositCommentTests(SimpleTestCase):
    def setUp(self):
        from contared_api.direct_reconciliation import _difference_explanation
        self.result = sample()
        self.result["movimientos_banco"] = [{"referencia": "DEP-9", "monto": "40.00", "codigo_tt": "NC", "fecha": "2026-12-02",
            "fila_origen": 8, "datos_originales": {"archivo": "Banco.xlsx", "hoja": "Datos"}}]
        self.result["movimientos_libros"] = []
        self.result["proceso_conciliacion"] = {
            "version_motor": 2,
            "movimientos_sin_contraparte": {
                "banco": [{"id": "bank:0", "movimiento_id": "bank:0", "movimiento": self.result["movimientos_banco"][0],
                           "evidencia": {"archivo": "Banco.xlsx", "hoja": "Datos", "fila": 8}}],
                "contabilidad": [],
            },
            "coincidencias_confirmadas": [],
            "alternativas_ambiguas": [],
            "diferencias_importe": [],
        }
        _difference_explanation(self.result)
        self.scope = {"user_id": str(uuid4()), "user_name": "Ana", "company_id": str(uuid4()), "country_code": "GT", "role": "auxiliar"}
        self.account = str(uuid4())
        self.job_id = uuid4()
        self.job = {"id": str(self.job_id), "cuenta_id": self.account, "pais_codigo": "GT",
                    "empresa_id": self.scope["company_id"], "estado": "preparado", "progreso": [],
                    "archivos": [], "creado_en": "", "actualizado_en": "", "resultado": self.result}

    def test_comment_persists_without_changing_totals_and_prints_in_summary_and_bank_only_section(self):
        from reportlab.platypus import Paragraph as RealParagraph, Table as RealTable
        from contared_api.direct_reconciliation import (
            DirectReconciliationDetailView, DirectReconciliationReportView, _carry_bank_only_deposit_comment,
        )
        module = "contared_api.direct_reconciliation"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = root / "metadata.json"
            metadata.write_text(json.dumps(self.job), encoding="utf-8")
            with patch(f"{module}._access", return_value=self.scope), patch(f"{module}._job_path", return_value=root), patch(f"{module}._load_persisted_job", return_value=(root, self.job)), patch(f"{module}.transaction.atomic"), patch(f"{module}.connection"):
                def post(account, comment):
                    request = APIRequestFactory().post("/", {"accion": "comentario_depositos_solo_banco",
                        "cuenta_id": account, "comentario": comment}, format="json")
                    force_authenticate(request, user=SupabaseUser(self.scope["user_id"]))
                    return DirectReconciliationDetailView.as_view()(request, job_id=self.job_id)
                before = copy.deepcopy(self.result["resumen"])
                self.assertEqual(post(str(uuid4()), "No corresponde a esta cuenta.").status_code, 400)
                self.assertNotIn("comentario_depositos_solo_banco", json.loads(metadata.read_text(encoding="utf-8"))["resultado"])
                self.assertEqual(post(self.account, "x" * 1001).status_code, 400)
                response = post(self.account, "  Depósito de cliente por identificar.  ")
                self.assertEqual(response.status_code, 200)
                stored = json.loads(metadata.read_text(encoding="utf-8"))["resultado"]
                self.assertEqual(stored["comentario_depositos_solo_banco"], "Depósito de cliente por identificar.")
                self.assertEqual(stored["resumen"], before)
                self.assertTrue(any(f["tipo"] == "deposito_solo_banco" for f in stored["hallazgos_conciliacion"]))
                self.scope["role"] = "consulta"
                self.assertEqual(post(self.account, "Otro texto").status_code, 403)
                self.assertEqual(json.loads(metadata.read_text(encoding="utf-8"))["resultado"]["comentario_depositos_solo_banco"],
                                 "Depósito de cliente por identificar.")
        carried = {"hallazgos_conciliacion": []}
        _carry_bank_only_deposit_comment(stored, carried)
        self.assertEqual(carried["comentario_depositos_solo_banco"], "Depósito de cliente por identificar.")
        paragraphs = []
        def paragraph(text, *args, **kwargs):
            paragraphs.append(str(text))
            return RealParagraph(text, *args, **kwargs)
        tables = []
        def table(data, *args, **kwargs):
            tables.append([[cell.getPlainText() if hasattr(cell, "getPlainText") else cell for cell in row] for row in data])
            return RealTable(data, *args, **kwargs)
        output = BytesIO()
        with patch("contared_api.direct_reconciliation.Paragraph", side_effect=paragraph), patch("contared_api.direct_reconciliation.Table", side_effect=table):
            DirectReconciliationReportView()._pdf_summary(output, {"company_id": "empresa", "country_code": "GT"},
                {"pais_codigo": "GT", "periodo_sugerido": "2026-12", "estado": "preparado"}, stored)
        self.assertTrue(output.getvalue().startswith(b"%PDF"))
        self.assertGreaterEqual(sum("Depósito de cliente por identificar." in text for text in paragraphs), 2)
        self.assertTrue(any("Comentario · depósitos solo banco por revisar" in text for text in paragraphs))
        self.assertTrue(any("Depósitos solo banco por revisar" in text for text in paragraphs))
        labels = lambda row: row[0].getPlainText() if hasattr(row[0], "getPlainText") else str(row[0])
        deposit_row = next(row for data in tables for row in data if "circulación" in labels(row).casefold() or "contraparte" in labels(row).casefold() or labels(row).startswith("Depósitos"))
        self.assertTrue(any("Depósito de cliente por identificar." in str(cell) for cell in deposit_row))
