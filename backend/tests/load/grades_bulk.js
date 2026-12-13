import http from 'k6/http';
import { check } from 'k6';

const url = __ENV.LKS_GRADE_BULK_URL;
const token = __ENV.LKS_TEST_TOKEN;
const input = __ENV.LKS_GRADE_FIXTURE ? JSON.parse(open(__ENV.LKS_GRADE_FIXTURE)) : null;
if (__ENV.LKS_TEST_ENV_CONFIRMED !== 'synthetic' || !url || !token || !input || !Array.isArray(input.items) || input.items.length !== 500) {
  throw new Error('Укажите тестовый URL, токен и JSON-файл с 500 синтетическими items');
}

export const options = {
  scenarios: { grades: { executor: 'constant-arrival-rate', rate: 20, timeUnit: '1s', duration: '30m', preAllocatedVUs: 100, maxVUs: 400 } },
  thresholds: { http_req_failed: ['rate==0'], http_req_duration: ['p(95)<=1500'], dropped_iterations: ['count==0'], checks: ['rate==1'] },
};

export default function () {
  const response = http.post(url, JSON.stringify(input), {
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID() },
    redirects: 0,
    tags: { name: 'grades_bulk' },
  });
  check(response, { '500 оценок применены без ошибок': (r) => {
    if (r.status !== 200) return false;
    const body = r.json();
    return body.applied === 500 && Array.isArray(body.errors) && body.errors.length === 0;
  } });
}
