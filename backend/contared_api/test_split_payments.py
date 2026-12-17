from copy import deepcopy
from datetime import date
from decimal import Decimal
from django.test import SimpleTestCase
from contared_api.direct_reconciliation import _dashboard_sections
from contared_api.reconciliation import Movement, propose_reconciliation

AMOUNTS = ["90.40", "206.79", "179.67", "67.80", "54.24", "201.60"]


def row(ref, amount, description, index=3):
    return {"fecha": "2026-12-01", "referencia": ref, "monto": amount, "descripcion": description,
            "fila_origen": index, "datos_originales": {"archivo": "Prueba.xlsx", "hoja": "Datos", "fila": index}}


def result(bank, books):
    value = {"movimientos_banco": bank, "movimientos_libros": books, "resumen": {
        "saldo_final_banco": "1000.00", "saldo_final_contabilidad": "900.00",
        "diferencia_original": "100.00", "partidas_conciliatorias": []}}
    _dashboard_sections(value)
    return value


class SplitPaymentTests(SimpleTestCase):
    def setUp(self):
        self.bank = [row("947", "800.50", "BELRED (-301126", 15)]
        self.books = [row(str(25918+i), amount, "BAC30112026", i+3) for i, amount in enumerate(AMOUNTS)]

    def test_six_payments_800_50_are_consumed_once_with_original_evidence(self):
        before = deepcopy((self.bank, self.books))
        value = result(self.bank, self.books); process = value["proceso_conciliacion"]
        self.assertEqual(len(process["agrupaciones_confirmadas"]), 1)
        group = process["agrupaciones_confirmadas"][0]
        self.assertTrue(group["verificado"])
        self.assertEqual(group["banco_ids"], ["bank:0"])
        self.assertEqual(set(group["contabilidad_ids"]), {f"books:{i}" for i in range(6)})
        self.assertEqual(sum(Decimal(m["monto"]) for m in group["contabilidad"]), Decimal("800.50"))
        self.assertEqual(process["conteos"]["movimientos_contabilidad_consumidos"], 6)
        self.assertEqual(process["movimientos_sin_contraparte"], {"banco": [], "contabilidad": []})
        self.assertEqual((self.bank, self.books), before)
        self.assertEqual(value["resumen"]["diferencia_original"], "100.00")

    def test_other_entries_stay_pending(self):
        process = result(self.bank, self.books+[row("other", "901.00", "Otro ingreso", 40)])["proceso_conciliacion"]
        self.assertEqual(process["movimientos_sin_contraparte"]["contabilidad"][0]["movimiento"]["referencia"], "other")

    def test_two_possible_collections_are_not_guessed(self):
        process = result(self.bank+[row("948", "800.50", "Otro lote", 16)], self.books)["proceso_conciliacion"]
        self.assertFalse(process["agrupaciones_confirmadas"])
        self.assertTrue(process["alternativas_ambiguas"])

    def test_different_dates_and_signs_cannot_complete_the_sum(self):
        for change in ({"fecha": "2026-12-02"}, {"monto": "-201.60"}):
            books = deepcopy(self.books); books[-1].update(change)
            self.assertFalse(result(self.bank, books)["proceso_conciliacion"]["agrupaciones_confirmadas"])

    def test_unknown_cheque_cannot_be_confirmed_by_a_subset_sum(self):
        bank = [{**self.bank[0], "descripcion": "PAGO CHEQUE No. 00011694"}]
        process = result(bank, self.books)["proceso_conciliacion"]
        self.assertFalse(process["agrupaciones_confirmadas"])
        self.assertTrue(process["movimientos_sin_contraparte"]["banco"])

    def test_supports_six_bank_entries_against_one_book_entry(self):
        bank = [{**entry, "referencia": "B"+entry["referencia"]} for entry in self.books]
        process = result(bank, [row("L1", "800.50", "Lote")])["proceso_conciliacion"]
        self.assertEqual(len(process["agrupaciones_confirmadas"]), 1)
        self.assertEqual(len(process["agrupaciones_confirmadas"][0]["banco_ids"]), 6)

    def test_shared_reference_supports_six_entries(self):
        books = [{**entry, "referencia": "947"} for entry in self.books]
        self.assertEqual(len(result(self.bank, books)["proceso_conciliacion"]["agrupaciones_confirmadas"]), 1)

    def test_engine_still_refuses_cross_account_groups(self):
        bank = [Movement("b", "A", "bank", date(2026,12,1), Decimal("800.50"))]
        books = [Movement(str(i), "B", "books", date(2026,12,1), Decimal(amount)) for i,amount in enumerate(AMOUNTS)]
        with self.assertRaises(ValueError): propose_reconciliation(bank, books, max_group_size=12, allow_date_groups=True)

    def test_large_ambiguous_search_stops_without_confirming_a_partial_result(self):
        process = result([row("B", "15.00", "Lote")],
                         [row(str(i), "1.00", "Ingreso", i+3) for i in range(30)])["proceso_conciliacion"]
        self.assertFalse(process["agrupaciones_confirmadas"])
        self.assertTrue(process["alternativas_ambiguas"])

    def test_minimax_receives_verified_group_and_preview_lists_all_six_sources(self):
        from contared_api.ai_assistance import build_evidence, validate_answer
        from contared_api.ai_changes import _movement_counts, _match_changes
        import json
        after = result(self.bank, self.books)
        evidence = build_evidence({"resultado":after, "periodo_sugerido":"2026-12"})
        group = next(item for item in evidence["evidencias"] if item["id"] == "G1")
        self.assertTrue(group["verificado"])
        self.assertEqual(group["contabilidad"]["cantidad"], 6)
        self.assertEqual(Decimal(group["banco"]["suma"]), Decimal("800.50"))
        self.assertEqual(Decimal(group["contabilidad"]["suma"]), Decimal("800.50"))
        self.assertNotIn("Prueba.xlsx", json.dumps(group))
        self.assertEqual(_movement_counts(after)["cruces_confirmados"], 1)
        changes = _match_changes({}, after)
        self.assertEqual(changes["total_agregados"], 1)
        self.assertEqual(changes["agregados"][0]["fila_contabilidad"], "3, 4, 5, 6, 7, 8")
        self.assertEqual(validate_answer(json.dumps({"resumen":"El lote tiene seis pagos.", "observaciones":[{"evidencias":["G1"],"explicacion":"Una fila bancaria contra seis contables.","revision_sugerida":""}]}), evidence)["observaciones"][0]["evidencias"], ["G1"])

    def test_minimax_is_told_when_a_group_is_still_ambiguous(self):
        from contared_api.ai_assistance import build_evidence
        value = result(self.bank+[row("948", "800.50", "Otro lote", 16)], self.books)
        group = next(item for item in build_evidence({"resultado":value})["evidencias"] if item["id"] == "G1")
        self.assertFalse(group["verificado"])
