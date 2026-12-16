import http from 'k6/http';
import { check } from 'k6';
import exec from 'k6/execution';
import { SharedArray } from 'k6/data';

const url = __ENV.LKS_GRADE_BULK_URL;
const token = __ENV.LKS_TEST_TOKEN;
// В совместном запуске идентификаторы VU общие для обоих сценариев.
const requiredSets = __ENV.LKS_COMBINED === '1' ? 600 : 100;
if (__ENV.LKS_TEST_ENV_CONFIRMED !== 'synthetic' || !url || !token || !__ENV.LKS_GRADE_FIXTURE) {
  throw new Error('Укажите тестовый стенд, URL, токен и наборы синтетических оценок');
}

function uuidKey(value) {
  if (typeof value !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value)) {
    throw new Error('Для наборов требуются UUID в формате 8-4-4-4-12');
  }
  return value.toLowerCase();
}

// Для каждого VU — собственные оценки и два допустимых значения для каждой из них.
const fixtures = new SharedArray('grade-fixtures', () => {
  const sets = JSON.parse(open(__ENV.LKS_GRADE_FIXTURE));
  if (!Array.isArray(sets) || sets.length < requiredSets) throw new Error(`Нужно не менее ${requiredSets} независимых наборов`);
  const keys = new Set();
  for (const set of sets) {
    if (!Array.isArray(set.items) || set.items.length !== 500 || !Array.isArray(set.alternate_values) || set.alternate_values.length !== 500) {
      throw new Error('Каждый набор должен содержать 500 items и 500 alternate_values');
    }
    set.items.forEach((item, index) => {
      const key = JSON.stringify([uuidKey(item.student_id), item.lesson_id == null ? null : uuidKey(item.lesson_id), item.grade_type]);
      if (!item.student_id || !item.grade_type || typeof item.value !== 'string' || typeof set.alternate_values[index] !== 'string' || item.value === set.alternate_values[index] || keys.has(key)) {
        throw new Error('Оценки должны иметь уникальные ключи и два различных строковых значения');
      }
      keys.add(key);
    });
  }
  return sets;
});

export const options = {
  setupTimeout: '30m',
  scenarios: { grades: { executor: 'constant-arrival-rate', rate: 20, timeUnit: '1s', duration: '30m', preAllocatedVUs: 100, maxVUs: 100 } },
  thresholds: {
    'http_req_failed{name:grades_bulk}': ['rate==0'],
    'http_req_duration{name:grades_bulk}': ['p(95)<=1500'],
    dropped_iterations: ['count==0'], checks: ['rate==1'],
  },
};

function send(items, name) {
  return http.post(url, JSON.stringify({ items }), {
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID() },
    redirects: 0, tags: { name },
  });
}

export function setup() {
  // Фиксируем начальное значение и убеждаемся, что все оценки уже существуют.
  for (let i = 0; i < requiredSets; i++) {
    const response = send(fixtures[i].items, 'grades_setup');
    if (response.status !== 200) throw new Error('Не удалось подготовить набор оценок');
    const result = response.json();
    if (result.created !== 0 || result.applied + result.skipped !== 500 || result.errors.length !== 0) {
      throw new Error('Набор должен содержать 500 существующих синтетических оценок без ошибок');
    }
  }
}

export default function () {
  const fixture = fixtures[exec.vu.idInTest - 1];
  if (!fixture) throw new Error('Для виртуального пользователя отсутствует независимый набор');
  const alternate = exec.vu.iterationInScenario % 2 === 0;
  const items = fixture.items.map((item, index) => ({ ...item, value: alternate ? fixture.alternate_values[index] : item.value }));
  const response = send(items, 'grades_bulk');
  check(response, { '500 существующих оценок обновлены без ошибок': (r) => {
    if (r.status !== 200) return false;
    const body = r.json();
    return body.applied === 500 && body.updated === 500 && body.created === 0 && body.skipped === 0 && Array.isArray(body.errors) && body.errors.length === 0;
  } });
}
