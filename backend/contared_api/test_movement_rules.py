from copy import deepcopy
from decimal import Decimal
from django.test import SimpleTestCase
from contared_api.direct_reconciliation import _dashboard_sections, _difference_explanation, DirectReconciliationReportView
from openpyxl import Workbook
from contared_api.movement_rules import is_internal_transfer, is_transfer_exception
from contared_api.reconciliation_findings import build_findings


def movement(ref, amount, description='', **extra):
    return {'fecha': '2026-11-13', 'referencia': ref, 'monto': amount, 'descripcion': description,
            'fila_origen': 3, 'datos_originales': {}, **extra}


def analyze(bank, books, **extra):
    result = {'movimientos_banco': bank, 'movimientos_libros': books, 'resumen': {
        'saldo_final_banco': '100.00', 'saldo_final_contabilidad': '90.00',
        'diferencia_original': '10.00', 'partidas_conciliatorias': []}, **extra}
    _dashboard_sections(result)
    return result


class MovementRulesTests(SimpleTestCase):
    def test_annul_before_matching_preserves_valid_reissue_and_sources(self):
        original = movement('25705', '40000', 'Traslado de fondos de BAC 327 a BAC 6715', datos_originales={'Referencia 3': '205451856'})
        cancellation = movement('25705', '-40000', 'Anular entrada para número de pago recibido 25705')
        reissue = movement('25732', '40000', original['descripcion'], datos_originales={'Referencia 3': '205451856'})
        books = [original, cancellation, reissue]
        before = deepcopy(books)
        result = analyze([movement('205451856', '40000')], books)
        process = result['proceso_conciliacion']
        self.assertEqual(len(process['anulaciones_identificadas']['contabilidad']), 1)
        self.assertEqual(process['coincidencias_confirmadas'][0]['contabilidad'], reissue)
        self.assertEqual(process['coincidencias_confirmadas'][0]['naturaleza'], 'traslado_fondos')
        self.assertEqual(process['movimientos_sin_contraparte'], {'banco': [], 'contabilidad': []})
        self.assertEqual(books, before)
        _difference_explanation(result)
        self.assertEqual(result['resumen']['diferencia_original'], '10.00')
        self.assertEqual(result['resumen']['diferencia_residual_pendiente'], '10.00')
        self.assertEqual(result['resumen']['partidas_conciliatorias'], [])

    def test_annul_bank_and_books_scopes_are_independent(self):
        bank = [movement('11', '-10', 'Pago cheque 11'), movement('11', '10', 'Cheque 11 anulado')]
        result = analyze(bank, [])
        self.assertEqual(len(result['proceso_conciliacion']['anulaciones_identificadas']['banco']), 1)
        self.assertEqual(result['proceso_conciliacion']['movimientos_sin_contraparte']['banco'], [])
        result = analyze([bank[0]], [bank[1]])
        self.assertFalse(result['proceso_conciliacion']['anulaciones_identificadas']['banco'])
        self.assertFalse(result['proceso_conciliacion']['anulaciones_identificadas']['contabilidad'])

    def test_annul_requires_reference_explicit_text_account_currency_and_period(self):
        original = movement('12', '-100', 'Pago', cuenta_bancaria='6715', moneda_codigo='USD')
        cancel = movement('12', '100', 'Anular pago 12', cuenta_bancaria='6715', moneda_codigo='USD')
        cases = [{'referencia': '13'}, {'descripcion': 'Ingreso'}, {'cuenta_bancaria': '0327'},
                 {'moneda_codigo': 'GTQ'}, {'fecha': '2026-12-01'}, {'fecha': '2026-11-12'},
                 {'descripcion': 'Cheque no anulado'}, {'monto': '99.99'}, {'fecha': '2026-11-99'}]
        for change in cases:
            with self.subTest(change=change):
                process = analyze([], [original, {**cancel, **change}])['proceso_conciliacion']
                self.assertFalse(process['anulaciones_identificadas']['contabilidad'])
                self.assertEqual(process['conteos']['pendientes_contabilidad'], 2)

    def test_duplicate_annul_counterparts_are_not_guessed(self):
        process = analyze([], [movement('1','-10','Pago'), movement('1','10','Anular pago'),
                               movement('1','10','Anular pago')])['proceso_conciliacion']
        self.assertFalse(process['anulaciones_identificadas']['contabilidad'])
        self.assertEqual(len(process['anulaciones_por_revisar']['contabilidad']), 1)
        self.assertEqual(process['conteos']['pendientes_contabilidad'], 3)

    def test_fee_and_tax_group_uses_alternative_reference_exact_sum_once(self):
        bank = [movement('42406973','-60597.68'), movement('42406973','-12.50','Comision'), movement('42406973','-1.63','IVA')]
        books = [movement('11330','-60597.68',datos_originales={'Referencia 3':'42406973'}),
                 movement('11331','-14.13',datos_originales={'Referencia 3':'42406973'})]
        p = analyze(bank, books)['proceso_conciliacion']
        self.assertEqual(p['conteos']['cruces_confirmados'], 2)
        self.assertEqual(len(p['agrupaciones_confirmadas']), 1)
        self.assertEqual(p['agrupaciones_confirmadas'][0]['banco_ids'], ['bank:1','bank:2'])
        self.assertEqual(p['agrupaciones_confirmadas'][0]['contabilidad_ids'], ['books:1'])
        self.assertEqual(p['movimientos_sin_contraparte'], {'banco': [], 'contabilidad': []})

    def test_split_with_wrong_amount_or_ambiguous_combination_stays_reviewable(self):
        for extra in [[], [movement('R','-1.63')]]:
            bank = [movement('R','-12.50'), movement('R','-1.63'), *extra]
            books = [movement('SAP','-14.12' if not extra else '-14.13', datos_originales={'Referencia 3':'R'})]
            p=analyze(bank,books)['proceso_conciliacion']
            self.assertFalse(p['agrupaciones_confirmadas'])
            self.assertFalse(p['coincidencias_confirmadas'])

    def test_cheque_requires_number_not_just_equal_amount(self):
        for country, code in [('SV','CK'),('GT','CQ')]:
            with self.subTest(country=country):
                p=analyze([movement('13702','-23456.25',codigo_tt=code)],
                    [movement('SAP','-23456.25',datos_originales={'Referencia 3':'13700'})],
                    contexto_resultado={'pais_codigo': country})['proceso_conciliacion']
                self.assertFalse(p['coincidencias_confirmadas'])
                self.assertEqual(len(p['alternativas_ambiguas']),1)
                p=analyze([movement('11695','-150',codigo_tt=code)],
                    [movement('SAP','-150',datos_originales={'Referencia 3':'11695'})])['proceso_conciliacion']
                self.assertEqual(len(p['coincidencias_confirmadas']),1)

    def test_internal_transfer_is_not_a_customer_deposit_or_commission(self):
        self.assertTrue(is_internal_transfer(movement('1','100','TRASLADO DE FONDOS DE CUSCA A BAC')))
        for description in ['TRANSFERENCIA ACH CLIENTE', 'COMISION POR TRANSFERENCIA DE FONDOS', 'IVA POR TRANSFERENCIA ACH']:
            self.assertFalse(is_internal_transfer(movement('1','100',description)))
        result=analyze([], [movement('1','100','TRASLADO DE FONDOS DE CUSCA A BAC')])
        self.assertEqual(result['depositos']['en_transito'], [])
        findings=build_findings(result)
        self.assertEqual([f['tipo'] for f in findings], ['traslado_fondos_por_revisar'])
        self.assertIsNone(findings[0].get('importe'))

    def test_rejected_cheque_fee_is_not_the_payment_of_a_cheque(self):
        result=analyze([movement('31349','-20','CARGO CHEQUE RECHAZADO DEPOSITADO E',codigo_tt='ND')],
            [movement('8060','-20','CARGO CHEQUE RECHAZADO DEPOSITADO E',datos_originales={'Referencia 2':'31349'})])
        self.assertEqual(len(result['proceso_conciliacion']['coincidencias_confirmadas']),1)
        self.assertFalse(result['proceso_conciliacion']['alternativas_ambiguas'])

    def test_promerica_sv_exception_does_not_spread_to_gt(self):
        m=movement('1','100','Traslado de fondos')
        for country, blocked in [('SV',True),('GT',False)]:
            result=analyze([movement('1','100')],[m],contexto_resultado={'pais_codigo':country,'banco':'Promerica'})
            self.assertEqual(is_transfer_exception(result,m),blocked)
            self.assertEqual(len(result['proceso_conciliacion']['coincidencias_confirmadas']),0 if blocked else 1)

    def test_possible_transfer_counterparts_are_reviewed_without_deposit_adjustments(self):
        result=analyze([movement('B1','100',fecha='2026-11-14'), movement('B2','100',fecha='2026-11-14')],
            [movement('L1','100','Traslado de fondos',fecha='2026-11-12'), movement('L2','100','Traslado de fondos',fecha='2026-11-12')])
        findings=build_findings(result)
        self.assertEqual([f['tipo'] for f in findings],['traslado_fondos_por_revisar'])
        self.assertEqual(len(findings[0]['filas']),4)
        self.assertIsNone(findings[0]['importe'])
        self.assertEqual(result['proceso_conciliacion']['conteos']['cruces_confirmados'],0)

    def test_saved_legacy_result_is_upgraded_without_changing_balances(self):
        result=analyze([], [movement('1','10','Pago'), movement('1','-10','Anular pago')])
        result['proceso_conciliacion']={'version_motor':1}
        original=deepcopy(result['movimientos_libros'])
        _difference_explanation(result)
        self.assertEqual(result['proceso_conciliacion']['version_motor'],2)
        self.assertEqual(len(result['proceso_conciliacion']['anulaciones_identificadas']['contabilidad']),1)
        self.assertEqual(result['movimientos_libros'],original)
        self.assertEqual(result['resumen']['saldo_final_banco'],'100.00')

    def test_audit_export_retains_source_signed_amounts_and_references(self):
        result=analyze([], [movement('00001','10','Pago',fila_origen=3),
                           movement('00001','-10','Anular pago',fila_origen=4)])
        workbook=Workbook()
        DirectReconciliationReportView()._resolved_audit_sheet(workbook,result)
        sheet=workbook['Anulaciones y agrupaciones']
        self.assertEqual(sheet.max_row,3)
        self.assertEqual(sheet['E2'].value,'00001')
        self.assertEqual(sheet['E2'].data_type,'s')
        self.assertEqual(sum(sheet.cell(row,7).value for row in (2,3)),Decimal('0'))
        self.assertEqual([sheet.cell(row,10).value for row in (2,3)],[3,4])
