import schedule, { setup as scheduleSetup, teardown as scheduleTeardown, options as scheduleOptions } from './schedule.js';
import grades, { setup as gradesSetup, options as gradesOptions } from './grades_bulk.js';

if (__ENV.LKS_COMBINED !== '1') throw new Error('Для совместного запуска задайте LKS_COMBINED=1');

export const options = {
  setupTimeout: gradesOptions.setupTimeout,
  scenarios: {
    schedule: { ...scheduleOptions.scenarios.schedule, exec: 'scheduleIteration' },
    grades: { ...gradesOptions.scenarios.grades, exec: 'gradesIteration' },
  },
  thresholds: { ...scheduleOptions.thresholds, ...gradesOptions.thresholds },
};

export function setup() {
  gradesSetup();
  return scheduleSetup();
}

export function scheduleIteration() { schedule(); }
export function gradesIteration() { grades(); }
export function teardown(data) { scheduleTeardown(data); }
