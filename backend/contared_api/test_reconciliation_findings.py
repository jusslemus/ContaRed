from copy import deepcopy
from decimal import Decimal
import tempfile
import json
from unittest.mock import patch
from uuid import uuid4
from pathlib import Path

from django.test import SimpleTestCase
from openpyxl import Workbook
from rest_framework.test import APIRequestFactory, force_authenticate
from contared_api.authentication import SupabaseUser
from contared_api.direct_reconciliation import DirectReconciliationDetailView

from contared_api.direct_reconciliation import _dashboard_sections, _difference_explanation, _historical_cheques
from contared_api.reconciliation_findings import build_findings, review_finding


def movement(ref, value, code='NC', day='2026-11-02'):
    return {'referencia': ref, 'monto': value, 'codigo_tt': code, 'fecha': day,
            'fila_origen': 4, 'datos_originales': {'archivo': 'fuente.xlsx', 'hoja': 'Datos'}}


def result(bank, books):
    output = {'movimientos_banco': bank, 'movimientos_libros': books, 'resumen': {
        'saldo_final_banco': '100', 'saldo_final_contabilidad': '90', 'diferencia_original': '10', 'partidas_conciliatorias': []}}
    _dashboard_sections(output)
    return output


class ReconciliationFindingsTests(SimpleTestCase):
    def test_modern_cut_headers_positive_values_period_and_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'corte.xlsx'
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(['RED INTELFON | CHEQUES EN CIRCULACIÓN OCTUBRE 2026'])
            sheet.append(['Fecha', 'Referencia', 'Descripción', 'Monto Q', 'Origen'])
            sheet.append(['10/06/2026', '0', 'Pagos efectuados - PL001002', 1300, 'Arrastre septiembre'])
            sheet.append([None, None, 'TOTAL', 1300])
            workbook.save(path)
            cut = _historical_cheques(path)
            self.assertEqual(cut['periodo_corte'], '2026-10')
            self.assertEqual(len(cut['registros']), 1)
            record = cut['registros'][0]
            self.assertEqual(record['monto'], '-1300')
            self.assertEqual(record['descripcion'], 'Pagos efectuados - PL001002')
            self.assertEqual(record['valor_original'][3], 1300)
            self.assertEqual(record['fila'], 3)

    def test_same_date_amount_different_cheque_number_is_not_confirmed(self):
        bank = movement('13702', '-50', 'CQ')
        book = movement('8123', '-50', 'PP')
        book['datos_originales']['Referencia 2'] = '13700'
        output = result([bank], [book])
        self.assertFalse(output['proceso_conciliacion']['coincidencias_confirmadas'])
        self.assertEqual(build_findings(output)[0]['tipo'], 'cheque_por_revisar')

    def test_cent_differences_preserve_signs_and_are_not_automatically_confirmed(self):
        output = result([movement('310532', '7636.52')], [movement('SAP1', '7636.53', 'PR')])
        output['movimientos_libros'][0]['datos_originales']['Referencia 2'] = '310532'
        _dashboard_sections(output)
        _difference_explanation(output)
        finding = output['hallazgos_conciliacion'][0]
        self.assertEqual(finding['importe'], '-0.01')
        self.assertFalse(finding['afecta_saldos'])
        self.assertEqual(output['resumen']['diferencia_residual_pendiente'], '10.00')
        self.assertEqual(output['resumen']['cuadro_conciliacion']['importe_sin_explicar'], '10.00')
        self.assertEqual(output['resumen']['cuadro_conciliacion']['comparacion_propuesta']['importe_sin_explicar'], '10.01')
        self.assertFalse(output['resumen']['explicacion_diferencia']['causa_determinada'])

    def test_one_sided_deposits_share_summary_without_claiming_zero_is_confirmed(self):
        output = result([movement('b', '20')], [movement('l', '10', 'PR')])
        _difference_explanation(output)
        table = output['resumen']['cuadro_conciliacion']
        self.assertEqual(table['grupos'][0]['banco'], '0.00')
        self.assertEqual(table['importe_sin_explicar'], '10.00')
        self.assertEqual(table['comparacion_propuesta']['grupos'][0]['banco'], '-10.00')
        self.assertEqual(table['comparacion_propuesta']['importe_sin_explicar'], '0.00')
        self.assertTrue(table['comparacion_propuesta']['incluye_partidas_por_revisar'])
        self.assertEqual(output['resumen']['diferencia_residual_pendiente'], '10.00')

    def test_split_deposit_across_dates_has_evidence_and_no_synthetic_adjustment(self):
        output = result([movement('7000677', '176115.04')], [movement('700677', '175514.53', 'DP', '2026-11-12'), movement('7000677', '600.51', 'DP', '2026-11-12')])
        findings = build_findings(output)
        self.assertEqual([f['tipo'] for f in findings], ['deposito_agrupado'])
        self.assertIsNone(findings[0]['importe'])
        self.assertEqual(len(findings[0]['filas']), 3)

    def test_ambiguous_equal_deposits_are_not_double_counted_as_one_sided(self):
        output = result([movement('a', '100'), movement('b', '100')], [movement('c', '100', day='2026-11-03'), movement('d', '100', day='2026-11-04')])
        findings = build_findings(output)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['tipo'], 'deposito_cruce_probable')
        self.assertEqual(len(findings[0]['filas']), 4)

    def test_review_needs_reason_and_current_evidence(self):
        output = result([movement('b', '20')], [])
        finding = build_findings(output)[0]
        for fingerprint, reason in [(finding['huella'], ''), ('stale', 'Verificado')]:
            with self.assertRaises(ValueError):
                review_finding(output, finding['id'], fingerprint, 'confirmado', None, reason, {}, 'now')
        self.assertNotIn('revisiones_partidas', output)

    def test_review_is_audited_idempotent_in_totals_and_preserves_originals(self):
        output = result([movement('b', '20')], [])
        original = deepcopy(output['movimientos_banco'])
        finding = build_findings(output)[0]
        for _ in range(2):
            review_finding(output, finding['id'], finding['huella'], 'confirmado', None, 'Comprobante revisado', {'user_id': 'u', 'user_name': 'Ana'}, 'now')
            _difference_explanation(output)
        self.assertEqual(output['resumen']['cuadro_conciliacion']['grupos'][0]['banco'], '-20.00')
        self.assertEqual(output['resumen']['diferencia_residual_pendiente'], '-10.00')
        self.assertEqual(output['movimientos_banco'], original)
        self.assertEqual(len(output['revisiones_partidas']), 2)
        self.assertEqual(output['revisiones_partidas'][0]['usuario_id'], 'u')

    def test_cheque_review_requires_exact_amount_and_single_use(self):
        bank = movement('13762', '-2126.14', 'CQ')
        book = movement('SAP', '-2240', 'PP')
        book['datos_originales']['Referencia 2'] = '13762'
        output = result([bank], [book])
        finding = build_findings(output)[0]
        with self.assertRaises(ValueError):
            review_finding(output, finding['id'], finding['huella'], 'confirmado', 'bank:0', 'Revisado', {}, 'now')

    def test_discarding_a_proposal_keeps_originals_and_removes_provisional_effect(self):
        output = result([movement('b', '20')], [])
        finding = build_findings(output)[0]
        review_finding(output, finding['id'], finding['huella'], 'descartado', None, 'Es otro concepto', {}, 'now')
        _difference_explanation(output)
        self.assertEqual(output['resumen']['cuadro_conciliacion']['grupos'][0]['banco'], '0.00')
        self.assertEqual(output['resumen']['diferencia_residual_pendiente'], '10.00')

    def test_review_endpoint_checks_account_and_persists_audit(self):
        output = result([movement('b', '20')], [])
        finding = build_findings(output)[0]
        scope = {'user_id': str(uuid4()), 'user_name': 'Ana', 'company_id': str(uuid4()), 'country_code': 'GT'}
        job_id, account_id = uuid4(), str(uuid4())
        factory = APIRequestFactory()
        with tempfile.TemporaryDirectory() as directory:
            metadata = Path(directory) / 'metadata.json'
            metadata.write_text(json.dumps({'id': str(job_id), 'cuenta_id': account_id, 'estado': 'preparado', 'resultado': output,
                'progreso': [], 'archivos': [], 'creado_en': '', 'actualizado_en': ''}), encoding='utf8')
            with patch('contared_api.direct_reconciliation._writer_access', return_value=scope), patch('contared_api.direct_reconciliation._job_path', return_value=metadata.parent), patch('contared_api.direct_reconciliation.transaction.atomic'), patch('contared_api.direct_reconciliation.connection') as database:
                def post(account):
                    request = factory.post('/', {'accion': 'resolver_hallazgo', 'cuenta_id': account, 'hallazgo_id': finding['id'], 'huella': finding['huella'], 'resolucion': 'confirmado', 'motivo': 'Comprobante revisado'}, format='json')
                    force_authenticate(request, user=SupabaseUser(scope['user_id']))
                    return DirectReconciliationDetailView.as_view()(request, job_id=job_id)
                self.assertEqual(post('otra-cuenta').status_code, 400)
                self.assertNotIn('revisiones_partidas', json.loads(metadata.read_text(encoding='utf8'))['resultado'])
                response = post(account_id)
                self.assertEqual(response.status_code, 200)
                saved = json.loads(metadata.read_text(encoding='utf8'))['resultado']
                self.assertEqual(saved['revisiones_partidas'][0]['usuario_id'], scope['user_id'])
                self.assertEqual(saved['movimientos_banco'], output['movimientos_banco'])
                self.assertTrue(any('empresa_id=%s AND pais_codigo=%s' in str(call) for call in database.cursor.return_value.__enter__.return_value.execute.call_args_list))

    def test_confirmed_cheque_cannot_reuse_a_bank_movement(self):
        bank = movement('13761', '-2240', 'CQ')
        book = movement('SAP', '-2240', 'PP')
        book['datos_originales']['Referencia 2'] = '13762'
        output = result([bank], [book])
        finding = build_findings(output)[0]
        output['proceso_conciliacion']['coincidencias_confirmadas'] = [{'banco': bank}]
        with self.assertRaises(ValueError):
            review_finding(output, finding['id'], finding['huella'], 'confirmado', 'bank:0', 'Revisado', {}, 'now')

    def test_historical_payment_is_not_suggested_again_for_another_cheque(self):
        bank = movement('13708', '-3700', 'CQ')
        book = movement('SAP', '-3700', 'PP')
        book['datos_originales']['Referencia 2'] = '13715'
        output = result([bank], [book])
        output['cheques'] = [{'registros': [{'numero_documento': '13708', 'monto': '-3700',
            'cobro_identificado': [{'movimiento_id': 'bank:0'}]}]}]
        self.assertFalse(build_findings(output))

    def test_ambiguous_group_rows_are_not_misrepresented_as_one_sided_income(self):
        output = result([], [])
        output['proceso_conciliacion']['alternativas_ambiguas'] = [{'banco_indices': [0], 'contabilidad_indices': [0,1],
            'banco': [movement('a', '100')], 'contabilidad': [movement('a', '50'), movement('b', '50')]}]
        findings = build_findings(output)
        self.assertEqual([f['tipo'] for f in findings], ['deposito_agrupado'])
        self.assertIsNone(findings[0]['importe'])

    def test_large_amount_conflict_cannot_be_hidden_by_confirming_a_review(self):
        output = result([movement('same', '200')], [movement('same', '150', 'PR')])
        finding = next(f for f in build_findings(output) if f['tipo'] == 'deposito_importe_por_revisar')
        with self.assertRaisesRegex(ValueError, 'Corregí el documento'):
            review_finding(output, finding['id'], finding['huella'], 'confirmado', None, 'Revisado', {}, 'now')
