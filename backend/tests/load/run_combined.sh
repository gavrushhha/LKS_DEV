#!/usr/bin/env bash
set -u
if [ "${LKS_TEST_ENV_CONFIRMED:-}" != synthetic ]; then
  printf '%s\n' 'Требуется согласованный синтетический стенд' >&2
  exit 1
fi
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
export LKS_COMBINED=1
exec k6 run "$script_dir/combined.js"
