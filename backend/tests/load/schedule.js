import http from 'k6/http';
import { check } from 'k6';
import exec from 'k6/execution';
import { SharedArray } from 'k6/data';

// Адреса и токен должны относиться только к согласованному тестовому стенду.
const hitUrl = __ENV.LKS_CACHE_HIT_URL;
const token = __ENV.LKS_TEST_TOKEN;
const mode = __ENV.LKS_CACHE_MODE;
const missUrls = new SharedArray('schedule-misses', () => {
  const urls = mode === 'miss' && __ENV.LKS_CACHE_MISS_FILE ? JSON.parse(open(__ENV.LKS_CACHE_MISS_FILE)) : [];
  if (new Set(urls).size !== urls.length) throw new Error('Адреса промаха должны быть уникальными');
  return urls;
});

if (__ENV.LKS_TEST_ENV_CONFIRMED !== 'synthetic' || !token || !hitUrl || !['hit', 'miss'].includes(mode)) {
  throw new Error('Укажите LKS_TEST_TOKEN, LKS_CACHE_HIT_URL и LKS_CACHE_MODE=hit|miss');
}
if (mode === 'miss' && missUrls.length < 180000) {
  throw new Error('Для 100 RPS на 30 минут нужны не менее 180000 уникальных адресов промаха');
}

export const options = {
  scenarios: { schedule: { executor: 'constant-arrival-rate', rate: 100, timeUnit: '1s', duration: '30m', preAllocatedVUs: 150, maxVUs: 500 } },
  thresholds: {
    http_req_failed: ['rate==0'],
    http_req_duration: [mode === 'hit' ? 'p(95)<=250' : 'p(95)<=800'],
    dropped_iterations: ['count==0'],
    checks: ['rate==1'],
  },
};

export function setup() {
  if (mode === 'hit') {
    const response = http.get(hitUrl, { headers: { Authorization: `Bearer ${token}` }, redirects: 0 });
    if (response.status !== 200) throw new Error('Не удалось прогреть кэш');
  }
}

export default function () {
  const index = exec.scenario.iterationInTest;
  const url = mode === 'hit' ? hitUrl : missUrls[index];
  if (!url) throw new Error('Недостаточно адресов для промахов');
  const response = http.get(url, { headers: { Authorization: `Bearer ${token}` }, redirects: 0, tags: { name: 'schedule' } });
  check(response, { 'расписание получено': (r) => r.status === 200 });
}
