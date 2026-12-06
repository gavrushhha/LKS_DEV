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
cp -- "$source_dir/docker-compose.yml" "$test_dir/checkout/docker-compose.yml"
export TEST_STATE="$test_dir/services"
mkdir "$TEST_STATE"
export TEST_ROOT="$test_dir/checkout" TRACE="$test_dir/trace"
real_git=$(command -v git)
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
            --abbrev-ref) printf '%s\n' "${TEST_BRANCH:-main}" ;;
            --verify) printf '%040d\n' 1 ;;
            *) exit 2 ;;
        esac ;;

    status) printf '%s' "${TEST_STATUS:-}" ;;
    fetch)
        [[ ${TEST_FETCH_FAIL:-0} != 1 ]] || exit 1
        if [[ ${TEST_FETCH_HEAD_RACE:-0} == 1 ]]; then
            printf '%040d\n' 2 > "$TEST_ROOT/.git/FETCH_HEAD"
        fi ;;
    ls-files) [[ ${TEST_UNTRACKED_COMPOSE:-0} == 0 ]] ;;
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
[[ ${2:-} == -p && ${4:-} == -f && ${5:-} -ef "$TEST_ROOT/docker-compose.yml" && ${6:-} != -f ]] || exit 2
case " $* " in
    *' config -q '*) [[ ${TEST_CONFIG_FAIL:-0} != 1 ]] ;;
    *' config --format json '*)
        if [[ ${TEST_BAD_CONTEXT:-0} == 1 ]]; then context='/wrong/backend'; else context="$TEST_ROOT/backend"; fi
        if command -v cygpath >/dev/null 2>&1; then context=$(cygpath -m "$context"); fi
        recipe=$(printf '"dockerfile":"%s"' "${TEST_DOCKERFILE:-Dockerfile}")
        if [[ ${TEST_INLINE:-0} == 1 ]]; then recipe='"dockerfile_inline":"FROM scratch"'; fi
        printf '{"services":{"api":{"build":{"context":"%s",%s},"command":["%s","app.main:app"]%s}}}\n' \
            "$context" "$recipe" "${TEST_COMMAND:-uvicorn}" "${TEST_MOUNTS:-}" ;;
    *' config --services '*) printf 'api\nredis\npostgres\n' ;;
    *' build api '*)
        if [[ -n ${EXPECTED_SOURCE:-} ]]; then
            [[ $(git -C "$TEST_ROOT" rev-parse HEAD) == "$EXPECTED_SOURCE" ]]
            [[ $(cat "$TEST_ROOT/backend/version") == A ]]
        fi
        [[ ${TEST_BUILD_FAIL:-0} != 1 ]] || exit 1
        if [[ ${TEST_BLOCK_BUILD:-0} == 1 ]]; then
            touch "$TEST_ROOT/build-started"
            while [[ ! -f "$TEST_ROOT/release-build" ]]; do sleep 0.1; done
        fi ;;
    *' run --rm -T api alembic upgrade head '*)
        for service in postgres redis rabbitmq; do
            if [[ ! -f "$TEST_STATE/$service" ]]; then
                printf 'start %s\n' "$service" >> "$TRACE"
                touch "$TEST_STATE/$service"
            fi
        done
        [[ ${TEST_MIGRATION_FAIL:-0} != 1 ]] ;;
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
    bash "$TEST_ROOT/infra/deploy.sh" --project lkscheck "$@" >"$test_dir/output" 2>&1
}

assert_failed() {
    if run_deploy "$@"; then
        printf 'Ожидалась ошибка, но скрипт завершился успешно.\n' >&2
        exit 1
    fi
}

assert_trace_absent() {
    local result=0
    grep -E -- "$1" "$TRACE" >&2 || result=$?
    [[ $result == 1 ]] || { printf 'Ошибка проверки журнала: %s\n' "$1" >&2; exit 1; }
}

printf 'forbidden\n' > "$TRACE"
if (assert_trace_absent forbidden) 2>/dev/null; then exit 1; fi
: > "$TRACE"
assert_trace_absent forbidden
if (TRACE="$test_dir/missing"; assert_trace_absent forbidden) 2>/dev/null; then exit 1; fi

reset_test
run_deploy --compose-file docker-compose.yml --restart redis || {
    cat "$test_dir/output" >&2
    exit 1
}
grep -q 'git .*fetch --quiet --no-tags --no-write-fetch-head origin +refs/heads/main:refs/lks-deploy/' "$TRACE"
grep -q 'git .*merge --quiet --ff-only --no-overwrite-ignore 0000000000000000000000000000000000000001' "$TRACE"
grep -q 'build api' "$TRACE"
grep -q 'up -d --no-deps --force-recreate api' "$TRACE"
grep -q 'up -d --no-deps --force-recreate redis' "$TRACE"
assert_trace_absent 'down|--volumes| -v( |$)'

for service in postgres redis rabbitmq; do grep -Fxq "start $service" "$TRACE"; done
rm -- "$TEST_STATE/redis"
reset_test
run_deploy
grep -Fxq 'start redis' "$TRACE"
assert_trace_absent '^start (postgres|rabbitmq)$|force-recreate (postgres|redis|rabbitmq)'

reset_test
run_deploy --sudo
grep -q '^sudo -v$' "$TRACE"
grep -q '^sudo docker compose' "$TRACE"

reset_test
TEST_STATUS=' M app/main.py' assert_failed
assert_trace_absent 'fetch|docker '

reset_test
TEST_BRANCH=feature assert_failed
assert_trace_absent 'fetch|docker '

reset_test
TEST_FETCH_FAIL=1 assert_failed
assert_trace_absent 'build api|up -d'

reset_test
TEST_FETCH_HEAD_RACE=1 run_deploy
grep -q 'merge --quiet --ff-only --no-overwrite-ignore 0000000000000000000000000000000000000001' "$TRACE"
assert_trace_absent 'merge .*FETCH_HEAD'

reset_test
TEST_MERGE_FAIL=1 assert_failed
assert_trace_absent 'build api|up -d'

reset_test
TEST_CONFIG_FAIL=1 assert_failed
assert_trace_absent 'build api|up -d'

reset_test
TEST_BAD_CONTEXT=1 assert_failed
assert_trace_absent 'build api|up -d'

reset_test
TEST_DOCKERFILE=OtherDockerfile assert_failed
assert_trace_absent 'build api|up -d'

reset_test
TEST_INLINE=1 assert_failed
assert_trace_absent 'build api|alembic upgrade|up -d'

for target in /app/app /app/migrations /app /app/app/main.py /app/migrations/versions /app/alembic.ini; do
    reset_test
    TEST_MOUNTS=$(printf ',"volumes":[{"type":"volume","source":"data","target":"%s"}]' "$target") assert_failed
    assert_trace_absent 'build api|alembic upgrade|up -d'
done
for mounts in ',"tmpfs":["/app/app:ro"]' ',"configs":[{"source":"config","target":"/app/alembic.ini"}]' \
              ',"secrets":[{"source":"secret","target":"/app/app/secret"}]' ',"volumes_from":["other"]'; do
    reset_test
    TEST_MOUNTS="$mounts" assert_failed
    assert_trace_absent 'build api|alembic upgrade|up -d'
done
reset_test
TEST_MOUNTS=',"volumes":[{"type":"volume","source":"data","target":"/app/app-data"}]' run_deploy
grep -q 'run --rm -T api alembic upgrade head' "$TRACE"

reset_test
TEST_COMMAND=python assert_failed
assert_trace_absent 'build api|up -d'

reset_test
TEST_BUILD_FAIL=1 assert_failed
assert_trace_absent 'up -d'

reset_test
TEST_MIGRATION_FAIL=1 assert_failed
grep -q 'run --rm -T api alembic upgrade head' "$TRACE"
assert_trace_absent 'force-recreate api|ps -q api|docker inspect'
if grep -q 'контейнер healthy' "$test_dir/output"; then exit 1; fi

reset_test
TEST_UP_FAIL=1 assert_failed
assert_trace_absent 'ps -q api|docker inspect'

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
assert_trace_absent 'build api|up -d'

# Серверные переопределения запрещены как отдельным файлом, так и вторым -f.
override="$test_dir/outside/override.yml"
for setting in 'image: registry.example/api:old, pull_policy: always' 'working_dir: /previous' \
               'command: uvicorn app.main:app --app-dir /previous'; do
    printf 'services:\n  api: {%s}\n' "$setting" > "$override"
    reset_test
    assert_failed --compose-file docker-compose.yml --compose-file "$override"
    assert_trace_absent 'fetch|docker '
    assert_failed --compose-file "$override"
    assert_trace_absent 'fetch|docker '
done
reset_test
COMPOSE_FILE="$override" run_deploy
grep -q 'build api' "$TRACE"
reset_test
TEST_UNTRACKED_COMPOSE=1 assert_failed
assert_trace_absent 'build api|alembic upgrade|up -d'

reset_test
TEST_CHANGE_SCRIPT=1 run_deploy
grep -q 'up -d --no-deps --force-recreate api' "$TRACE"

# Проверяем содержимое контекста сборки на реальной истории A → B.
reset_test
rm -- "$test_dir/bin/git"
hash -r
author_name=$("$real_git" -C "$source_dir" config user.name || "$real_git" -C "$source_dir" log -1 --format=%an)
author_email=$("$real_git" -C "$source_dir" config user.email || "$real_git" -C "$source_dir" log -1 --format=%ae)
export GIT_AUTHOR_NAME="$author_name" GIT_COMMITTER_NAME="$author_name"
export GIT_AUTHOR_EMAIL="$author_email" GIT_COMMITTER_EMAIL="$author_email"
git init -q --bare "$test_dir/origin.git"
git -C "$TEST_ROOT" init -q -b main
git -C "$TEST_ROOT" config core.autocrlf false
git -C "$TEST_ROOT" remote add origin "$test_dir/origin.git"
printf 'A\n' > "$TEST_ROOT/backend/version"
git -C "$TEST_ROOT" add .
git -C "$TEST_ROOT" commit -qm A
sha_a=$(git -C "$TEST_ROOT" rev-parse HEAD)
printf 'B\n' > "$TEST_ROOT/backend/version"
git -C "$TEST_ROOT" commit -qam B
git -C "$TEST_ROOT" push -q origin main
printf 'local\n' > "$TEST_ROOT/backend/version"
git -C "$TEST_ROOT" commit -qam local
local_tip=$(git -C "$TEST_ROOT" rev-parse HEAD)

assert_failed
assert_trace_absent 'build api'
assert_failed --commit "$local_tip"
assert_failed --commit 0000000000000000000000000000000000000001
assert_trace_absent 'build api'
EXPECTED_SOURCE="$sha_a" run_deploy --commit "$sha_a"
EXPECTED_SOURCE="$sha_a" run_deploy --commit "$sha_a"
[[ $(git -C "$TEST_ROOT" rev-parse main) == "$local_tip" ]]
grep -q 'build api' "$TRACE"

printf 'Проверки deploy.sh прошли.\n'
