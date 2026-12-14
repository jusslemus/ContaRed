import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import ts from 'typescript';
const source = readFileSync(new URL('../src/components/jobDetailCache.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } });
const { JobDetailCache } = await import('data:text/javascript;base64,' + Buffer.from(outputText).toString('base64'));

test('reopening a detail returns the same data until it expires', () => {
  let time = 0; const cache = new JobDetailCache(() => time, 120_000);
  cache.setScope('user/company/GT');
  const detail = { id: 'job', resultado: { saldo: '7250.66' } };
  cache.set('account/job', 'v1', detail);
  assert.equal(cache.get('account/job', 'v1'), detail);
  time = 120_000;
  assert.equal(cache.get('account/job', 'v1'), undefined);
});
test('a different version or updated timestamp forces a fresh read', () => {
  const cache = new JobDetailCache();
  cache.set('job', 'version1/date1', { id: 'job' });
  assert.equal(cache.get('job', 'version1/date2'), undefined);
});
test('user, company, country and role changes clear financial details', () => {
  const cache = new JobDetailCache();
  for (const scope of ['user1/company1/GT/admin', 'user2/company1/GT/admin', 'user2/company2/GT/admin', 'user2/company2/SV/admin', 'user2/company2/SV/auxiliar']) {
    cache.setScope(scope);
    assert.equal(cache.get('job', 'v1'), undefined);
    cache.set('job', 'v1', { id: 'job' });
  }
});
test('recently reopened details survive capacity eviction', () => {
  const cache = new JobDetailCache(() => 0, 120_000, 2);
  cache.set('a', '', { id: 'a' }); cache.set('b', '', { id: 'b' });
  cache.get('a', ''); cache.set('c', '', { id: 'c' });
  assert.equal(cache.get('b', ''), undefined);
  assert.equal(cache.get('a', '').id, 'a'); assert.equal(cache.get('c', '').id, 'c');
});
test('large details cannot exceed the memory limit or leave an old version cached', () => {
  const cache = new JobDetailCache(() => 0, 120_000, 4, 60);
  cache.set('a', '', { value: 'small' });
  cache.set('a', '', { value: 'x'.repeat(61) });
  assert.equal(cache.get('a', ''), undefined);
  for (const key of ['b', 'c', 'd']) cache.set(key, '', { value: 'x'.repeat(20) });
  assert.equal(cache.get('b', ''), undefined);
  assert.equal(cache.get('d', '').value, 'x'.repeat(20));
});
test('a mutation clears all previously opened details', () => {
  const cache = new JobDetailCache();
  cache.set('job1', '', { id: 'job1' }); cache.set('job2', '', { id: 'job2' }); cache.clear();
  assert.equal(cache.get('job1', ''), undefined); assert.equal(cache.get('job2', ''), undefined);
});
