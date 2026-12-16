/* Проверка логики сценария без нагрузки на сеть. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

function prepare(mode, urls = [], itemCount = 200, metricsStatus = 200, headers = { 'X-Data-Stale': 'false' }) {
  const checks = [];
  let samples = { hit: 10, miss: 0, fastHit: 10, fastMiss: 0, stale: 0 };
  const http = { get(url) {
    if (url === 'http://synthetic/metrics') {
      const prefix = 'lks_schedule_http_request_duration_seconds_';
      const body = [
        `count{cache_status="hit"} ${samples.hit}`,
        `count{cache_status="miss"} ${samples.miss}`,
        `count{cache_status="stale"} ${samples.stale}`,
        `bucket{cache_status="hit",le="0.25"} ${samples.fastHit}`,
        `bucket{cache_status="miss",le="0.8"} ${samples.fastMiss}`,
      ].map(line => prefix + line).join('\n');
      return { status: metricsStatus, body };
    }
    return { status: 200, headers, json: () => Array(itemCount).fill({}) };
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
  return { context, checks, setSamples: (delta) => { for (const key of Object.keys(delta)) samples[key] += delta[key]; } };
}

test('проверяет содержимое ответа и счётчик выбранного режима', () => {
  const { context, checks, setSamples } = prepare('hit');
  const data = context.setup();
  context.runDefault();
  setSamples({ hit: 180000, fastHit: 180000 });
  context.teardown(data);
  assert.deepEqual(checks, [true, true, true, true, true]);
});

test('ошибка счётчика не проходит итоговую проверку', () => {
  const { context, checks } = prepare('hit');
  context.teardown(context.setup());
  assert.equal(checks[0], false);
});

test('режим промаха требует уникальные адреса', () => {
  assert.throws(() => prepare('miss', Array(180000).fill('http://synthetic/schedule')), /уникальными/);
});

test('ответ с другим количеством занятий не проходит проверку', () => {
  const { context, checks } = prepare('hit', [], 199);
  context.runDefault();
  assert.deepEqual(checks, [false]);
});

test('без доступа к метрикам нельзя подтвердить режим кэша', () => {
  const { context } = prepare('hit', [], 200, 403);
  assert.throws(() => context.setup(), /Метрики недоступны/);
});

test('прогретый кэш допускает повторные заполнения по TTL при раздельном p95', () => {
  const { context, checks, setSamples } = prepare('hit');
  const data = context.setup();
  setSamples({ hit: 179971, miss: 29, fastHit: 179971, fastMiss: 28 });
  context.teardown(data);
  assert.deepEqual(checks, [true, true, true, true]);
});

test('неверный режим и медленные ответы не проходят даже при верном объёме', () => {
  const { context, checks, setSamples } = prepare('hit');
  const data = context.setup();
  setSamples({ hit: 10000, miss: 170000, fastHit: 9499, fastMiss: 161499 });
  context.teardown(data);
  assert.deepEqual(checks, [true, false, false, false]);
});

test('в режиме промаха требуется отсутствие попаданий и stale', () => {
  const urls = Array.from({ length: 180000 }, (_, index) => 'http://synthetic/schedule/' + index);
  const { context, checks, setSamples } = prepare('miss', urls);
  const data = context.setup();
  setSamples({ miss: 180000, fastMiss: 171000 });
  context.teardown(data);
  assert.deepEqual(checks, [true, true, true, true]);
  setSamples({ hit: 1, fastHit: 1, miss: -1, stale: 1 });
  context.teardown(data);
  assert.deepEqual(checks.slice(4), [false, false, true, true]);
});

for (const headers of [{ 'X-Data-Stale': 'true' }, {}, { 'X-Data-Stale': false }]) {
  test('попадание без подтверждения свежести отклоняется при корректных счётчиках ' + JSON.stringify(headers), () => {
    const { context, checks, setSamples } = prepare('hit', [], 200, 200, headers);
    const data = context.setup();
    context.runDefault();
    setSamples({ hit: 179971, miss: 29, fastHit: 179971, fastMiss: 28 });
    context.teardown(data);
    assert.deepEqual(checks, [false, true, true, true, true]);
    assert.equal(vm.runInContext('options.thresholds.checks[0]', context), 'rate==1');
  });
}
