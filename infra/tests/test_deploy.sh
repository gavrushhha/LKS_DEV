#!/usr/bin/env bash
# Проверка ручного развёртывания с подменой Git и Docker.

set -Eeuo pipefail

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
temp_root=$(realpath -e -- "${TMPDIR:-/tmp}")
test_dir=$(mktemp -d "$temp_root/lks-deploy-test.XXXXXXXX")
[[ $(realpath -e -- "$test_dir") == "$temp_root/lks-deploy-test."* ]] || {
    printf 'Временный каталог теста находится за пределами выбранной папки.\n' >&2
    exit 1
}
first_pid=""
cleanup_test() {
    if [[ -n $first_pid ]]; then
        touch "$TEST_ROOT/release-build"
        wait "$first_pid" 2>/dev/null || true
    fi
    rm -rf -- "$test_dir"
}
trap cleanup_test EXIT
mkdir -p "$test_dir/bin" "$test_dir/checkout/infra" "$test_dir/checkout/backend" "$test_dir/checkout/.git" "$test_dir/outside"
cp -- "$source_dir/infra/deploy.sh" "$test_dir/checkout/infra/deploy.sh"
touch "$test_dir/checkout/docker-compose.yml" "$test_dir/outside/override.yml"
export TEST_ROOT="$test_dir/checkout" TRACE="$test_dir/trace"
export PATH="$test_dir/bin:$PATH"

cat > "$test_dir/bin/git" <<'MOCK'
#!/usr/bin/env bash
set -eu
printf 'git %s\n' "$*" >> "$TRACE"
shift 2
case "$1" in
    rev-parse)
        case "${2:-}" in
            --show-toplevel) printf '%s\n' "$TEST_ROOT" ;;
            --git-common-dir) printf '%s\n' "$TEST_ROOT/.git" ;;
            --verify) printf '%040d\n' 1 ;;
            *) exit 2 ;;
        esac ;;
    symbolic-ref) printf '%s\n' "${TEST_BRANCH:-main}" ;;
    status) printf '%s' "${TEST_STATUS:-}" ;;
    fetch)
        [[ ${TEST_FETCH_FAIL:-0} != 1 ]] || exit 1
        if [[ ${TEST_FETCH_HEAD_RACE:-0} == 1 ]]; then
            printf '%040d\n' 2 > "$TEST_ROOT/.git/FETCH_HEAD"
        fi ;;
    show-ref) exit 1 ;;
    update-ref) exit 0 ;;
    merge)
        [[ ${TEST_MERGE_FAIL:-0} != 1 ]] || exit 1
        if [[ ${TEST_CHANGE_SCRIPT:-0} == 1 ]]; then
            printf 'exit 42\n' > "$TEST_ROOT/infra/deploy.sh"
        fi ;;
    *) exit 2 ;;
esac
MOCK

cat > "$test_dir/bin/docker" <<'MOCK'
#!/usr/bin/env bash
set -eu
printf 'docker %s\n' "$*" >> "$TRACE"
if [[ ${1:-} == inspect ]]; then
    if [[ -n ${TEST_HEALTH_AFTER:-} ]]; then
        count=0
        [[ ! -f "$TEST_ROOT/health-count" ]] || read -r count < "$TEST_ROOT/health-count"
        count=$((count + 1))
        printf '%s\n' "$count" > "$TEST_ROOT/health-count"
        if ((count < TEST_HEALTH_AFTER)); then printf 'running starting\n'; else printf 'running healthy\n'; fi
        exit 0
    fi
    printf '%s\n' "${TEST_HEALTH:-running healthy}"
    exit 0
fi
[[ ${1:-} == compose ]] || exit 2
if [[ ${2:-} == version ]]; then exit 0; fi
case " $* " in
    *' config -q '*) [[ ${TEST_CONFIG_FAIL:-0} != 1 ]] ;;
    *' config --format json '*)
        if [[ ${TEST_BAD_CONTEXT:-0} == 1 ]]; then context='/wrong/backend'; else context="$TEST_ROOT/backend"; fi
        if command -v cygpath >/dev/null 2>&1; then context=$(cygpath -m "$context"); fi
        printf '{"services":{"api":{"build":{"context":"%s","dockerfile":"%s"},"command":["%s","app.main:app"]}}}\n' "$context" "${TEST_DOCKERFILE:-Dockerfile}" "${TEST_COMMAND:-uvicorn}" ;;
    *' config --services '*) printf 'api\nredis\npostgres\n' ;;
    *' build api '*)
        [[ ${TEST_BUILD_FAIL:-0} != 1 ]] || exit 1
        if [[ ${TEST_BLOCK_BUILD:-0} == 1 ]]; then
            touch "$TEST_ROOT/build-started"
            while [[ ! -f "$TEST_ROOT/release-build" ]]; do sleep 0.1; done
        fi ;;
    *' up -d --no-deps --force-recreate '*) [[ ${TEST_UP_FAIL:-0} != 1 ]] ;;
    *' ps -q api '*) printf '0123456789ab\n' ;;
    *) exit 2 ;;
esac
MOCK
cat > "$test_dir/bin/sleep" <<'MOCK'
#!/usr/bin/env bash
if [[ ${1:-} == 2 ]]; then exit 0; fi
exec /usr/bin/sleep "$@"
MOCK
cat > "$test_dir/bin/sudo" <<'MOCK'
#!/usr/bin/env bash
set -eu
printf 'sudo %s\n' "$*" >> "$TRACE"
if [[ ${1:-} == -v ]]; then exit 0; fi
exec "$@"
MOCK
if command -v python >/dev/null 2>&1 && python -c 'import sys; sys.exit(sys.version_info.major != 3)' >/dev/null 2>&1; then
    cat > "$test_dir/bin/python3" <<'MOCK'
#!/usr/bin/env bash
exec python "$@"
MOCK
    chmod +x "$test_dir/bin/python3"
fi
chmod +x "$test_dir/bin/git" "$test_dir/bin/docker" "$test_dir/bin/sudo" "$test_dir/bin/sleep"

reset_test() {
    : > "$TRACE"
    cp -- "$source_dir/infra/deploy.sh" "$TEST_ROOT/infra/deploy.sh"
    unset TEST_BRANCH TEST_STATUS TEST_FETCH_FAIL TEST_MERGE_FAIL TEST_CONFIG_FAIL TEST_BUILD_FAIL
    unset TEST_UP_FAIL TEST_HEALTH TEST_CHANGE_SCRIPT TEST_BAD_CONTEXT TEST_DOCKERFILE TEST_COMMAND
    unset TEST_HEALTH_AFTER TEST_BLOCK_BUILD TEST_FETCH_HEAD_RACE
    rm -f -- "$TEST_ROOT/health-count" "$TEST_ROOT/build-started" "$TEST_ROOT/release-build"
}

run_deploy() {
    bash "$TEST_ROOT/infra/deploy.sh" --project lkscheck --compose-file docker-compose.yml "$@" >"$test_dir/output" 2>&1
}

assert_failed() {
    if run_deploy "$@"; then
        printf 'Ожидалась ошибка, но скрипт завершился успешно.\n' >&2
        exit 1
    fi
}

reset_test
run_deploy --compose-file "$test_dir/outside/override.yml" --restart redis || {
    cat "$test_dir/output" >&2
    exit 1
}
grep -q 'git .*fetch --quiet --no-tags --no-write-fetch-head origin +refs/heads/main:refs/lks-deploy/' "$TRACE"
grep -q 'git .*merge --quiet --ff-only --no-overwrite-ignore 0000000000000000000000000000000000000001' "$TRACE"
grep -q 'build api' "$TRACE"
grep -q 'up -d --no-deps --force-recreate api' "$TRACE"
grep -q 'up -d --no-deps --force-recreate redis' "$TRACE"
! grep -Eq 'down|--volumes| -v( |$)' "$TRACE"

reset_test
run_deploy --sudo
grep -q '^sudo -v$' "$TRACE"
grep -q '^sudo docker compose' "$TRACE"

reset_test
TEST_STATUS=' M app/main.py' assert_failed
! grep -q 'fetch\|docker ' "$TRACE"

reset_test
TEST_BRANCH=feature assert_failed
! grep -q 'fetch\|docker ' "$TRACE"

reset_test
TEST_FETCH_FAIL=1 assert_failed
! grep -q 'build api\|up -d' "$TRACE"

reset_test
TEST_FETCH_HEAD_RACE=1 run_deploy
grep -q 'merge --quiet --ff-only --no-overwrite-ignore 0000000000000000000000000000000000000001' "$TRACE"
! grep -q 'merge .*FETCH_HEAD' "$TRACE"

reset_test
TEST_MERGE_FAIL=1 assert_failed
! grep -q 'build api\|up -d' "$TRACE"

reset_test
TEST_CONFIG_FAIL=1 assert_failed
! grep -q 'build api\|up -d' "$TRACE"

reset_test
TEST_BAD_CONTEXT=1 assert_failed
! grep -q 'build api\|up -d' "$TRACE"

reset_test
TEST_DOCKERFILE=OtherDockerfile assert_failed
! grep -q 'build api\|up -d' "$TRACE"

reset_test
TEST_COMMAND=python assert_failed
! grep -q 'build api\|up -d' "$TRACE"

reset_test
TEST_BUILD_FAIL=1 assert_failed
! grep -q 'up -d' "$TRACE"

reset_test
TEST_UP_FAIL=1 assert_failed
! grep -q 'ps -q api\|docker inspect' "$TRACE"

reset_test
TEST_HEALTH='running unhealthy' assert_failed --restart redis
grep -q 'force-recreate redis' "$TRACE"

reset_test
TEST_HEALTH='running none' assert_failed

reset_test
TEST_HEALTH_AFTER=61 run_deploy
[[ $(cat "$TEST_ROOT/health-count") == 61 ]]

reset_test
TEST_BLOCK_BUILD=1 run_deploy &
first_pid=$!
for ((wait_count=0; wait_count<200; wait_count++)); do
    [[ -f "$TEST_ROOT/build-started" ]] && break
    sleep 0.1
done
[[ -f "$TEST_ROOT/build-started" ]] || { kill "$first_pid" 2>/dev/null || true; exit 1; }
assert_failed
touch "$TEST_ROOT/release-build"
wait "$first_pid"
first_pid=""

reset_test
assert_failed --restart unknown
! grep -q 'build api\|up -d' "$TRACE"

reset_test
if bash "$TEST_ROOT/infra/deploy.sh" --project lkscheck --compose-file "$test_dir/outside/override.yml" >"$test_dir/output" 2>&1; then
    printf 'Внешний первый Compose-файл должен отклоняться.\n' >&2
    exit 1
fi
! grep -q 'fetch\|docker ' "$TRACE"

reset_test
TEST_CHANGE_SCRIPT=1 run_deploy
grep -q 'up -d --no-deps --force-recreate api' "$TRACE"

printf 'Проверки deploy.sh прошли.\n'
