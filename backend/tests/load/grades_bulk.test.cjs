/* Проверка сценария без обращения к серверу. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function prepare(duplicate = false, responseOverride = null, edit = () => {}, requests = []) {
  const fixtures = Array.from({ length: 100 }, (_, set) => ({
    items: Array.from({ length: 500 }, (_, item) => ({ student_id: `abcdef01-0000-4000-8000-${String((duplicate ? 0 : set) * 500 + item).padStart(12, "0")}`, grade_type: 'test', value: '3', comment: 'Синтетический комментарий' })),
    alternate_values: Array(500).fill('4'),
  }));
  edit(fixtures);
  const checks = [];
  const source = fs.readFileSync(path.join(__dirname, 'grades_bulk.js'), 'utf8')
    .replace(/^import .*;\s*$/gm, '')
    .replace(/^export default function \(\)/m, 'function defaultFunction()')
    .replace(/^export /gm, '');
  const context = {
    __ENV: { LKS_TEST_ENV_CONFIRMED: 'synthetic', LKS_TEST_TOKEN: 'synthetic', LKS_GRADE_BULK_URL: 'http://synthetic', LKS_GRADE_FIXTURE: 'fixture.json' },
    open: () => JSON.stringify(fixtures),
    SharedArray: class { constructor(_name, factory) { return factory(); } },
    exec: { vu: { idInTest: 1, iterationInScenario: 0 } },
    crypto: { randomUUID: () => 'synthetic-key' },
    http: { post(_url, body, options) {
      requests.push({ body: JSON.parse(body), name: options.tags.name });
      return { status: 200, json: () => options.tags.name === 'grades_setup'
        ? { applied: 0, updated: 0, created: 0, skipped: 500, errors: [] }
        : responseOverride || { applied: 500, updated: 500, created: 0, skipped: 0, errors: [] } };
    } },
    check(value, predicates) { for (const predicate of Object.values(predicates)) checks.push(predicate(value)); },
  };
  vm.createContext(context);
  vm.runInContext(source + '\nthis.runDefault = defaultFunction;', context);
  return { context, requests, checks };
}

test('прогрев и чередование значений без повторного skipped', () => {
  const { context, requests, checks } = prepare();
  context.setup();
  context.runDefault();
  context.exec.vu.iterationInScenario++;
  context.runDefault();
  assert.equal(requests.length, 102);
  assert.equal(requests[100].body.items[0].value, '4');
  assert.equal(requests[101].body.items[0].value, '3');
  assert.deepEqual(checks, [true, true]);
});

test('отклоняет наборы с пересечением ключей', () => {
  assert.throws(() => prepare(true), /уникальные ключи/);
});

test('пропущенные оценки не считаются успешной записью', () => {
  const { context, checks } = prepare(false, { applied: 0, updated: 0, created: 0, skipped: 500, errors: [] });
  context.runDefault();
  assert.deepEqual(checks, [false]);
});

test('разные VU используют независимые оценки и сохраняют комментарии', () => {
  const { context, requests, checks } = prepare();
  context.runDefault();
  context.exec.vu.idInTest = 2;
  context.runDefault();
  assert.notEqual(requests[0].body.items[0].student_id, requests[1].body.items[0].student_id);
  for (const request of requests) {
    assert.equal(request.body.items.length, 500);
    assert.ok(request.body.items.every((item) => item.comment === 'Синтетический комментарий'));
  }
  assert.deepEqual(checks, [true, true]);
});

for (const lesson of [null, 'abcdef02-0000-4000-8000-000000000001']) {
  test('отклоняет совпадающие UUID до записи ' + (lesson ? 'с занятием' : 'без занятия'), () => {
    const requests = [];
    assert.throws(() => prepare(false, null, (sets) => {
      const a = sets[0].items[0];
      const b = sets[1].items[0];
      b.student_id = a.student_id.toUpperCase();
      if (lesson) a.lesson_id = lesson;
      b.lesson_id = lesson && lesson.toUpperCase();
    }, requests), /уникальные ключи/);
    assert.equal(requests.length, 0);
  });
}
