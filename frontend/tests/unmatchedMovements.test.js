import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import ts from 'typescript';
const source = readFileSync(new URL('../src/components/unmatchedMovements.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } });
const { unmatchedMovements, unmatchedChequeMovements, isChequeMovement } = await import('data:text/javascript;base64,' + Buffer.from(outputText).toString('base64'));
function row(id, side, line, amount = '-10.00', description = 'Movimiento de prueba') {
  return { movimiento_id: id, movimiento: { fecha: '2026-11-28', referencia: 'REF-' + line, descripcion: description, monto: amount, fila_origen: line, datos_originales: { archivo: side + '.xlsx', hoja: 'Datos' } }, evidencia: { archivo: side + '.xlsx', hoja: 'Datos', fila: line } };
}
function base(bank = [], books = []) {
  return { proceso_conciliacion: { movimientos_sin_contraparte: { banco: bank, contabilidad: books } }, resumen: { explicacion_diferencia: {} } };
}

test('resolved annulments and exact groups cannot reappear through stale findings', () => {
  const original = row('books:0', 'books', 3, '180.80');
  const cancel = row('books:1', 'books', 4, '-180.80');
  const bank = [row('bank:0', 'bank', 35, '-12.50'), row('bank:1', 'bank', 36, '-1.63')];
  const commission = row('books:2', 'books', 29, '-14.13');
  const pending = row('books:3', 'books', 50, '-14.13');
  const result = base(bank, [original, cancel, commission, pending]);
  result.proceso_conciliacion.anulaciones_identificadas = { contabilidad: [{ neto: '0.00', movimientos: [original, cancel] }] };
  result.proceso_conciliacion.agrupaciones_confirmadas = [{ verificado: true,
    banco_ids: bank.map(r => r.movimiento_id), banco: bank.map(r => r.movimiento),
    contabilidad_ids: ['books:2'], contabilidad: [commission.movimiento] }];
  result.hallazgos_conciliacion = [{ estado: 'por_revisar', filas: [
    { ...original, id: 'books:0', lado: 'Contabilidad' }, { ...commission, id: 'books:2', lado: 'Contabilidad' },
  ] }];
  const actual = unmatchedMovements(result);
  assert.deepEqual(actual.banco, []);
  assert.deepEqual(actual.contabilidad.map(r => r.id), ['books:3']);
});

test('unverified groups keep all movements pending', () => {
  const bank = row('bank:0', 'bank', 35);
  const book = row('books:0', 'books', 29);
  const result = base([bank], [book]);
  result.proceso_conciliacion.agrupaciones_confirmadas = [{ verificado: false,
    banco_ids: ['bank:0'], banco: [bank.movimiento], contabilidad_ids: ['books:0'], contabilidad: [book.movimiento] }];
  assert.equal(unmatchedMovements(result).banco.length, 1);
  assert.equal(unmatchedMovements(result).contabilidad.length, 1);
});

test('reviewed movements are not reintroduced by stale proposals', () => {
  const bank = row('bank:0', 'bank', 3);
  const book = row('books:0', 'books', 5);
  const result = base([bank], [book]);
  result.movimientos_revisados_ids = ['bank:0', 'books:0'];
  result.resumen.explicacion_diferencia.candidatos = [{ banco: [bank], contabilidad: [book] }];
  assert.deepEqual(unmatchedMovements(result), { banco: [], contabilidad: [] });
});

test('new findings mark both sides for review without hiding the original row', () => {
  const bank = row('bank:0', 'bank', 3);
  const book = row('books:0', 'books', 5);
  const result = base([bank], [book]);
  result.hallazgos_conciliacion = [{ estado: 'por_revisar', explicacion: 'Número distinto', filas: [
    { id: bank.movimiento_id, lado: 'Banco', movimiento: bank.movimiento, evidencia: bank.evidencia },
    { id: book.movimiento_id, lado: 'Contabilidad', movimiento: book.movimiento, evidencia: book.evidencia },
  ] }];
  const actual = unmatchedMovements(result);
  assert.equal(actual.banco.length, 1); assert.equal(actual.contabilidad.length, 1);
  assert.equal(actual.banco[0].status, 'Por confirmar');
  assert.equal(actual.contabilidad[0].status, 'Por confirmar');
});
test('Cuscatlan-style unpaired bank cheque and suggested grouping remain visible once', () => {
  const bankCheque = row('bank:18', 'bank', 19, '-15.00', 'PAGO DE CHEQUE POR CAMARA');
  const bankCredit = row('bank:24', 'bank', 25, '20.00');
  const bookOne = row('books:23', 'books', 24, '10.00');
  const bookTwo = row('books:25', 'books', 26, '10.00');
  const result = base([bankCheque, bankCredit], [bookOne, bookTwo]);
  result.resumen.explicacion_diferencia.pendientes = { banco: { movimientos: [bankCheque, bankCredit] }, contabilidad: { movimientos: [bookOne, bookTwo] } };
  result.resumen.explicacion_diferencia.candidatos = [{ tipo: 'agrupacion_fecha_suma', banco: [{ ...bankCredit, id: bankCredit.movimiento_id }], contabilidad: [bookOne, bookTwo] }];
  const pending = unmatchedMovements(result);
  assert.equal(pending.banco.length, 2); assert.equal(pending.contabilidad.length, 2);
  assert.equal(pending.banco[0].movement.descripcion, 'PAGO DE CHEQUE POR CAMARA');
  assert.equal(pending.banco[0].status, 'Sin coincidencia');
  assert.equal(pending.banco[1].status, 'Por confirmar');
  assert.equal(pending.contabilidad[0].evidence.fila, 24);
});
test('an empty explanation never hides raw unmatched movements', () => {
  const result = base([row('bank:1', 'bank', 1)]);
  result.resumen.explicacion_diferencia.pendientes = { banco: { movimientos: [] } };
  assert.equal(unmatchedMovements(result).banco.length, 1);
});
test('confirmed historical payments remain excluded but unrelated unpaired CQ movements stay visible', () => {
  const paid = row('bank:1', 'bank', 1); const unpaired = row('bank:2', 'bank', 2);
  unpaired.movimiento.codigo_tt = 'CQ';
  const result = base([paid, unpaired]);
  result.cheques = [{ registros: [{ cobro_identificado: [{ movimiento_id: 'bank:1' }] }] }];
  assert.deepEqual(unmatchedMovements(result).banco.map(r => r.id), ['bank:2']);
});
test('confirmed counterparts are excluded by actual source row, never by amount', () => {
  const confirmed = row('bank:1', 'bank', 1); const other = row('bank:2', 'bank', 2);
  const result = base([confirmed, other]);
  result.proceso_conciliacion.coincidencias_confirmadas = [{ banco: confirmed.movimiento, evidencia_banco: confirmed.evidencia }];
  assert.deepEqual(unmatchedMovements(result).banco.map(r => r.id), ['bank:2']);
});
test('same amount and reference on different source rows are distinct pending movements', () => {
  const one = row('bank:1', 'bank', 1); const two = row('bank:2', 'bank', 2);
  two.movimiento.referencia = one.movimiento.referencia;
  assert.equal(unmatchedMovements(base([one, two])).banco.length, 2);
});
test('ambiguous proposals omitted from raw pending arrays are still shown as unconfirmed', () => {
  const movement = row('bank:7', 'bank', 8);
  const result = base();
  result.proceso_conciliacion.alternativas_ambiguas = [{ banco: [movement.movimiento], banco_ids: ['bank:7'], explicacion: 'Cruce por verificar' }];
  const pending = unmatchedMovements(result).banco;
  assert.equal(pending.length, 1); assert.equal(pending[0].status, 'Por confirmar');
  assert.equal(pending[0].note, 'Cruce por verificar');
});
test('pending details preserve the original result and its signed amounts', () => {
  const result = base([row('bank:1', 'bank', 1, '-12.34')]);
  const original = JSON.stringify(result);
  const pending = unmatchedMovements(result);
  assert.equal(pending.banco[0].movement.monto, '-12.34');
  assert.equal(JSON.stringify(result), original);
});
test('empty results show zero pending movements without synthetic records', () => {
  assert.deepEqual(unmatchedMovements({}), { banco: [], contabilidad: [] });
});


test('BAC paid cheque without books counterpart is visible as a cheque, never as outstanding', () => {
  const bank = row('bank:0', 'bank', 15, '-400.00');
  bank.movimiento.descripcion = 'PAGO CHEQUE No. 000011694';
  bank.movimiento.referencia = '11694';
  const value = base([bank], []);
  const cheques = unmatchedChequeMovements(value);
  assert.equal(cheques.banco.length, 1);
  assert.match(cheques.banco[0].note, /No es un cheque en circulación/);
  assert.equal(cheques.banco[0].movement.monto, '-400.00');
});

test('cheque codes and plural descriptions work in SV and commissions stay movements', () => {
  assert.equal(isChequeMovement({ descripcion: 'CHEQUES COBRADOS POR CAMARA' }), true);
  assert.equal(isChequeMovement({ codigo_tt: 'CK' }), true);
  assert.equal(isChequeMovement({ descripcion: 'COMISIÓN POR CHEQUE RECHAZADO' }), false);
  assert.equal(isChequeMovement({ descripcion: 'IVA POR TRANSFERENCIA' }), false);
  assert.equal(isChequeMovement({ descripcion: 'Transferencia recibida', referencia: '11694' }), false);
});

test('confirmed cheque collection stays out of unmatched cheque lists', () => {
  const bank = row('bank:0', 'bank', 15, '-400.00'); bank.movimiento.descripcion='PAGO CHEQUE 11694';
  const value = base([bank], []);
  value.proceso_conciliacion.coincidencias_confirmadas=[{ banco:bank.movimiento, evidencia_banco:bank.evidencia }];
  assert.equal(unmatchedChequeMovements(value).banco.length, 0);
});

test('a cheque already shown with its source is not duplicated in the additional list', () => {
  const book = row('books:0', 'books', 15, '-400.00'); book.movimiento.descripcion='CHEQUE 11694';
  assert.equal(unmatchedChequeMovements(base([], [book]), [{ movement:book.movimiento, evidence:book.evidencia }]).contabilidad.length, 0);
});
