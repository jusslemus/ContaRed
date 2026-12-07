from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from contared_api.direct_reconciliation import _analyze_files


class DirectInputSelectionTests(SimpleTestCase):
    def analyze(self, names, origin):
        with TemporaryDirectory() as directory:
            job = Path(directory)
            originals = job / 'originales'
            originals.mkdir()
            for name in names:
                (originals / name).write_bytes(b'workbook fixture')
            recognition = {'reconocido': True, 'origen_sugerido': origin, 'hoja': 'Datos', 'fila_encabezados': 1,
                           'mapping': {}, 'contexto': {'moneda_codigo': 'USD', 'periodo_declarado': '2026-12'}}
            validated = SimpleNamespace(movimientos=[{'fecha': '2026-12-01', 'monto': '10', 'saldo_origen': '7250.66',
                'datos_originales': {}, 'fila_origen': 3}], filas_analizadas=3, errores=[], advertencias=[],
                exclusiones_requeridas=[], propuestas_normalizacion_fecha=[], normalizaciones_fecha_aplicadas=[])
            with patch('contared_api.direct_reconciliation.recognize_workbook', return_value=recognition), patch('contared_api.direct_reconciliation.validate_workbook', return_value=validated):
                return _analyze_files(job, 'SV')

    def test_two_ledgers_cannot_overwrite_each_others_balance(self):
        with self.assertRaises(ValidationError) as error:
            self.analyze(['mayor-bac.xlsx', 'mayor-promerica.xlsx'], 'libros')
        message = str(error.exception.detail['files'])
        self.assertIn('más de un mayor contable', message)
        self.assertIn('mayor-bac.xlsx', message)
        self.assertIn('mayor-promerica.xlsx', message)

    def test_two_statements_are_rejected_instead_of_silently_using_the_last(self):
        with self.assertRaises(ValidationError) as error:
            self.analyze(['estado-1.xlsx', 'estado-2.xlsx'], 'banco')
        self.assertIn('más de un estado bancario', str(error.exception.detail['files']))

    def test_a_ledger_alone_keeps_its_balance_without_inventing_bank_data(self):
        result = self.analyze(['mayor.xlsx'], 'libros')
        self.assertEqual(result['resumen']['saldo_final_contabilidad'], '7250.66')
        self.assertIsNone(result['resumen']['saldo_final_banco'])
        self.assertIsNone(result['resumen']['diferencia_original'])
        self.assertIn('falta_estado_bancario', [item['codigo'] for item in result['diagnosticos']])
