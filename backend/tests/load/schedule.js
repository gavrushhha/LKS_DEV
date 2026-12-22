import http from 'k6/http';
import { check } from 'k6';
import exec from 'k6/execution';
import { SharedArray } from 'k6/data';

// Адреса и токен должны относиться только к согласованному тестовому стенду.
const hitUrl = __ENV.LKS_CACHE_HIT_URL;
const token = __ENV.LKS_TEST_TOKEN;
const metricsUrl = __ENV.LKS_METRICS_URL;
const metricsToken = __ENV.LKS_METRICS_TOKEN;
const mode = __ENV.LKS_CACHE_MODE;
const missUrls = new SharedArray('schedule-misses', () => {
  const urls = mode === 'miss' && __ENV.LKS_CACHE_MISS_FILE ? JSON.parse(open(__ENV.LKS_CACHE_MISS_FILE)) : [];
  if (new Set(urls).size !== urls.length) throw new Error('Адреса промаха должны быть уникальными');
  return urls;
});

if (__ENV.LKS_TEST_ENV_CONFIRMED !== 'synthetic' || !token || !hitUrl || !metricsUrl || !metricsToken || !['hit', 'miss'].includes(mode)) {
  throw new Error('Укажите тестовые адреса, токены API/метрик и LKS_CACHE_MODE=hit|miss');
}
if (mode === 'miss' && missUrls.length < 180000) {
  throw new Error('Для 100 RPS на 30 минут нужны не менее 180000 уникальных адресов промаха');
}

export const options = {
  scenarios: { schedule: { executor: 'constant-arrival-rate', rate: 100, timeUnit: '1s', duration: '30m', preAllocatedVUs: 150, maxVUs: 500 } },
  thresholds: {
    'http_req_failed{name:schedule}': ['rate==0'],
    'http_reqs{name:schedule}': ['count==180000'],
    dropped_iterations: ['count==0'],
    checks: ['rate==1'],
  },
};

export function setup() {
  if (mode === 'hit') {
    const response = http.get(hitUrl, { headers: { Authorization: `Bearer ${token}` }, redirects: 0, tags: { name: 'schedule_warmup' } });
    if (response.status !== 200) throw new Error('Не удалось прогреть кэш');
  }
  return { before: readCacheMetrics() };
}

function readCacheMetrics() {
  const response = http.get(metricsUrl, { headers: { Authorization: `Bearer ${metricsToken}` }, redirects: 0, tags: { name: 'metrics_verification' } });
  if (response.status !== 200) throw new Error('Метрики недоступны для проверки режима кэша');
  // Сравниваем кумулятивные корзины с теми же границами, что и серверная гистограмма.
  const result = { hit: 0, miss: 0, stale: 0, fastHit: 0, fastMiss: 0 };
  for (const line of response.body.split('\n')) {
    const sample = line.match(/^lks_schedule_http_request_duration_seconds_(count|bucket)\{([^}]+)\}\s+(\S+)/);
    if (!sample) continue;
    const [, kind, labels, raw] = sample;
    const status = labels.match(/cache_status="(hit|miss|stale)"/);
    if (!status) continue;
    const value = Number(raw);
    if (!Number.isSafeInteger(value) || value < 0) throw new Error('Некорректный счётчик расписания');
    if (kind === 'count') result[status[1]] = value;
    else if (status[1] === 'hit' && labels.includes('le="0.25"')) result.fastHit = value;
    else if (status[1] === 'miss' && labels.includes('le="0.8"')) result.fastMiss = value;
  }
  return result;
}

export default function () {
  const index = exec.scenario.iterationInTest;
  const url = mode === 'hit' ? hitUrl : missUrls[index];
  if (!url) throw new Error('Недостаточно адресов для промахов');
  const response = http.get(url, { headers: { Authorization: `Bearer ${token}` }, redirects: 0, tags: { name: 'schedule' } });
  check(response, { 'получено 200 занятий со свежими данными': (r) => {
    if (r.status !== 200 || r.headers?.['X-Data-Stale'] !== 'false') return false;
    try { const items = r.json('items'); return Array.isArray(items) && items.length === 200; } catch (_) { return false; }
  } });
}

export function teardown(data) {
  const after = readCacheMetrics();
  const delta = {};
  for (const key of Object.keys(after)) delta[key] = after[key] - data.before[key];
  const { hit, miss, stale, fastHit, fastMiss } = delta;
  check(delta, {
    'подтверждены 180000 ответов без stale': () => hit >= 0 && miss >= 0 && hit + miss === 180000 && stale === 0,
    'подтверждён режим кэша': () => mode === 'hit' ? hit >= 0.95 * 180000 : miss === 180000,
    'p95 попаданий не превышает 250 мс': () => fastHit <= hit && fastHit >= 0.95 * hit,
    'p95 промахов не превышает 800 мс': () => fastMiss <= miss && fastMiss >= 0.95 * miss,
  });
}
