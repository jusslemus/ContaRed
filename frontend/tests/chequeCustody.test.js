import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import ts from 'typescript';
const source = readFileSync(new URL('../src/components/chequeCustody.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } });
const { findChequeControl } = await import('data:text/javascript;base64,' + Buffer.from(outputText).toString('base64'));
const control = { id: 'cheque-1', evidencia: { archivo: 'Libros.xlsx', hoja: 'Datos', fila: 3 }, ubicacion: { estado: 'entregado' } };
const result = { control_cheques_fisicos: [control] };

test('old cached results require reloading the controls instead of assuming a physical location', () => {
  assert.equal(findChequeControl({}, {}, control.evidencia), undefined);
  assert.equal(findChequeControl(result, {}, control.evidencia), control);
});
test('source information is recovered from the original row when the display has partial evidence', () => {
  assert.equal(findChequeControl(result, { fila_origen: 3, datos_originales: { archivo: 'Libros.xlsx', hoja: 'Datos' } }, { fila: '3' }), control);
});
test('different file, sheet or row can never borrow another cheque location', () => {
  for (const change of [{ archivo: 'Otra.xlsx' }, { hoja: 'Otra' }, { fila: 4 }]) {
    assert.equal(findChequeControl(result, {}, { ...control.evidencia, ...change }), undefined);
  }
});
