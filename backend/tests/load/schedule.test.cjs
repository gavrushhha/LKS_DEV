/* Проверка логики сценария без нагрузки на сеть. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function prepare(mode, urls = []) {
  const checks = [];
  let samples = 10;
  const http = { get(url) {
    if (url === 'http://synthetic/metrics') {
      return { status: 200, body: `lks_schedule_http_request_duration_seconds_count{cache_status="${mode}"} ${samples}\n` };
    }
    return { status: 200, json: () => Array(200).fill({}) };
  } };
  const source = fs.readFileSync(path.join(__dirname, 'schedule.js'), 'utf8')
    .replace(/^import .*;\s*$/gm, '')
    .replace(/^export default function \(\)/m, 'function defaultFunction()')
    .replace(/^export /gm, '');
  const context = {
    http,
    check(value, predicates) {
      for (const predicate of Object.values(predicates)) checks.push(predicate(value));
    },
    exec: { scenario: { iterationInTest: 0 } },
    SharedArray: class { constructor(_name, factory) { return factory(); } },
    open: () => JSON.stringify(urls),
    __ENV: {
      LKS_TEST_ENV_CONFIRMED: 'synthetic', LKS_TEST_TOKEN: 'synthetic',
      LKS_CACHE_HIT_URL: 'http://synthetic/schedule', LKS_CACHE_MODE: mode,
      LKS_CACHE_MISS_FILE: 'synthetic.json', LKS_METRICS_URL: 'http://synthetic/metrics',
      LKS_METRICS_TOKEN: 'synthetic',
    },
  };
  vm.createContext(context);
  vm.runInContext(source + '\nthis.runDefault = defaultFunction;', context);
  return { context, checks, setSamples: (value) => { samples = value; } };
}

test('проверяет содержимое ответа и счётчик выбранного режима', () => {
  const { context, checks, setSamples } = prepare('hit');
  const data = context.setup();
  context.runDefault();
  setSamples(180010);
  context.teardown(data);
  assert.deepEqual(checks, [true, true]);
});

test('ошибка счётчика не проходит итоговую проверку', () => {
  const { context, checks } = prepare('hit');
  context.teardown(context.setup());
  assert.deepEqual(checks, [false]);
});

test('режим промаха требует уникальные адреса', () => {
  assert.throws(() => prepare('miss', Array(180000).fill('http://synthetic/schedule')), /уникальными/);
});
