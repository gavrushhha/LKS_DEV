#!/usr/bin/env bash
# Ручное обновление API из main в указанном Compose-проекте.

set -Eeuo pipefail

fail() {
    printf 'Ошибка: %s\n' "$1" >&2
    exit 1
}

usage() {
    cat <<'HELP'
Использование:
  bash infra/deploy.sh --project ИМЯ --compose-file ФАЙЛ [--compose-file ФАЙЛ ...] [--sudo] [--restart СЕРВИС ...]

Первый Compose-файл должен находиться в Git-копии проекта. Дополнительные
файлы могут находиться вне неё. Относительные пути задаются от корня копии.
Скрипт обновляет main, пересобирает и пересоздаёт api; дополнительные сервисы
пересоздаются только при явном указании --restart. Тома не удаляются.
HELP
}

# Bash может читать выполняемый файл постепенно. Копия защищает запуск от
# изменений самого скрипта при обновлении Git-копии.
if [[ ${1:-} != "--internal-snapshot" ]]; then
    script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
    checkout=$(cd -- "$script_dir/.." && pwd -P)
    snapshot=$(mktemp "${TMPDIR:-/tmp}/lks-deploy.XXXXXXXX") || fail "Не удалось создать временную копию скрипта"
    trap 'rm -f -- "$snapshot"' EXIT
    cp -- "${BASH_SOURCE[0]}" "$snapshot" || fail "Не удалось подготовить копию скрипта"
    bash "$snapshot" --internal-snapshot "$checkout" "$@"
    exit $?
fi

[[ $# -ge 2 ]] || fail "Не указан каталог Git-копии"
checkout=$2
shift 2
project=""
use_sudo=0
declare -a compose_files=() restart_services=()

while [[ $# -gt 0 ]]; do
    case "$1" in
        --project|--compose-file|--restart)
            [[ $# -ge 2 && -n $2 && $2 != --* ]] || fail "Для $1 требуется значение"
            case "$1" in
                --project) [[ -z $project ]] || fail "Проект указан несколько раз"; project=$2 ;;
                --compose-file) compose_files+=("$2") ;;
                --restart) restart_services+=("$2") ;;
            esac
            shift 2 ;;
        --sudo) use_sudo=1; shift ;;
        --help|-h) usage; exit 0 ;;
        *) fail "Неизвестный параметр; используйте --help" ;;
    esac
done

[[ -n $project && ${#compose_files[@]} -gt 0 ]] || fail "Укажите --project и хотя бы один --compose-file"
[[ $project =~ ^[a-z0-9][a-z0-9_-]*$ ]] || fail "Некорректное имя Compose-проекта"
for service in "${restart_services[@]}"; do
    [[ $service =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ && $service != api ]] || fail "Некорректное имя дополнительного сервиса"
done

for command in git docker realpath python3; do
    command -v "$command" >/dev/null 2>&1 || fail "Не найдена команда $command"
done
docker_command=(docker)
if ((use_sudo)); then
    command -v sudo >/dev/null 2>&1 || fail "Не найдена команда sudo"
    sudo -v || fail "Не удалось получить доступ к Docker через sudo"
    docker_command=(sudo docker)
fi

root=$(git -C "$checkout" rev-parse --show-toplevel 2>/dev/null) || fail "Скрипт должен находиться в Git-копии"
root=$(cd -- "$root" && pwd -P)
[[ $root == "$checkout" ]] || fail "Каталог скрипта не совпадает с корнем Git-копии"
common_dir=$(git -C "$root" rev-parse --git-common-dir 2>/dev/null) || fail "Не удалось определить каталог Git"
[[ $common_dir == /* ]] || common_dir="$root/$common_dir"
common_dir=$(realpath -e -- "$common_dir") || fail "Каталог Git недоступен"
checkout_key=$(printf '%s' "$common_dir" | python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())')
project_lock="/tmp/lks-deploy-project-$project.lock"
checkout_lock="/tmp/lks-deploy-checkout-$checkout_key.lock"
project_locked=0
checkout_locked=0
temporary_ref=""
cleanup() {
    if [[ -n $temporary_ref ]]; then git -C "$root" update-ref -d "$temporary_ref" >/dev/null 2>&1 || true; fi
    if ((checkout_locked)); then rmdir -- "$checkout_lock" 2>/dev/null || true; fi
    if ((project_locked)); then rmdir -- "$project_lock" 2>/dev/null || true; fi
}
trap cleanup EXIT
mkdir -- "$project_lock" 2>/dev/null || fail "Для этого Compose-проекта уже выполняется развёртывание или осталась блокировка"
project_locked=1
mkdir -- "$checkout_lock" 2>/dev/null || fail "Для этой Git-копии уже выполняется развёртывание или осталась блокировка"
checkout_locked=1
branch=$(git -C "$root" symbolic-ref --quiet --short HEAD 2>/dev/null) || fail "Выберите ветку main"
[[ $branch == main ]] || fail "Для обновления требуется ветка main"
worktree_status=$(git -C "$root" status --porcelain --untracked-files=normal 2>/dev/null) || fail "Не удалось проверить состояние Git-копии"
[[ -z $worktree_status ]] || fail "В Git-копии есть незакоммиченные или неотслеживаемые изменения"

resolved_files=()
for file in "${compose_files[@]}"; do
    [[ $file == /* ]] || file="$root/$file"
    file=$(realpath -e -- "$file") || fail "Compose-файл не найден"
    [[ -f $file ]] || fail "Compose-файл не является обычным файлом"
    resolved_files+=("$file")
done
[[ ${resolved_files[0]} == "$root/"* ]] || fail "Первый Compose-файл должен находиться в Git-копии"

"${docker_command[@]}" compose version >/dev/null 2>&1 || fail "Требуется плагин Docker Compose V2"
compose=("${docker_command[@]}" compose)
compose+=(-p "$project")
for file in "${resolved_files[@]}"; do compose+=(-f "$file"); done

printf 'Обновление main...\n'
ref_suffix=${BASH_SOURCE[0]##*.}
temporary_ref="refs/lks-deploy/$ref_suffix"
if git -C "$root" show-ref --verify --quiet "$temporary_ref"; then
    temporary_ref=""
    fail "Временная ссылка Git уже существует"
fi
git -C "$root" fetch --quiet --no-tags --no-write-fetch-head origin "+refs/heads/main:$temporary_ref" >/dev/null 2>&1 || fail "Не удалось получить main из origin"
target_sha=$(git -C "$root" rev-parse --verify "$temporary_ref^{commit}" 2>/dev/null) || fail "Не удалось определить коммит main"
[[ $target_sha =~ ^[[:xdigit:]]{40}([[:xdigit:]]{24})?$ ]] || fail "Некорректный идентификатор коммита main"
printf 'Коммит main: %s\n' "$target_sha"
git -C "$root" merge --quiet --ff-only --no-overwrite-ignore "$target_sha" >/dev/null 2>&1 || fail "Невозможно безопасно обновить main; проверьте историю и локальные файлы"

# Не выводим полную конфигурацию: она может содержать значения окружения.
"${compose[@]}" config -q >/dev/null 2>&1 || fail "Compose-конфигурация недоступна или несовместима с установленной версией"
# Проверяем итоговый build.context, не выводя конфигурацию с окружением в логи.
# Оверрайд может изменить context, даже если первый файл лежит в этой копии.
if ! "${compose[@]}" config --format json 2>/dev/null | python3 -c '
import json, os, shlex, sys
try:
    api = json.load(sys.stdin)["services"]["api"]
    build = api["build"]
    context = build if isinstance(build, str) else build["context"]
    dockerfile = "Dockerfile" if isinstance(build, str) else build.get("dockerfile", "Dockerfile")
    expected = os.path.realpath(sys.argv[1])
    command = api.get("command")
    if isinstance(command, str):
        command = shlex.split(command)
    command_ok = command is None or (isinstance(command, list) and len(command) >= 2 and
                                     os.path.basename(command[0]) == "uvicorn" and
                                     command[1] == "app.main:app")
    entrypoint_ok = api.get("entrypoint") in (None, "", [])
    valid = (os.path.realpath(context) == expected and
             os.path.realpath(os.path.join(context, dockerfile)) == os.path.join(expected, "Dockerfile") and
             command_ok and entrypoint_ok)
except (KeyError, TypeError, ValueError):
    valid = False
sys.exit(0 if valid else 1)
' "$root/backend" >/dev/null 2>&1; then
    fail "Проверьте контекст, Dockerfile и команду Uvicorn API в Compose-конфигурации"
fi
services=$("${compose[@]}" config --services 2>/dev/null) || fail "Не удалось получить список сервисов"
for service in api "${restart_services[@]}"; do
    printf '%s\n' "$services" | grep -Fxq -- "$service" || fail "Сервис $service отсутствует в Compose-конфигурации"
done

printf 'Сборка образа API...\n'
"${compose[@]}" build api >/dev/null 2>&1 || fail "Сборка API не удалась; запущенные контейнеры не пересоздавались"
if ((${#restart_services[@]})); then
    printf 'Пересоздание выбранных дополнительных сервисов...\n'
    "${compose[@]}" up -d --no-deps --force-recreate "${restart_services[@]}" >/dev/null 2>&1 || fail "Не удалось пересоздать дополнительные сервисы"
fi
printf 'Пересоздание API...\n'
"${compose[@]}" up -d --no-deps --force-recreate api >/dev/null 2>&1 || fail "Не удалось пересоздать API; проверьте состояние сервиса"

container_id=$("${compose[@]}" ps -q api 2>/dev/null) || fail "Не удалось определить контейнер API"
[[ $container_id =~ ^[[:xdigit:]]{12,64}$ ]] || fail "Ожидается один контейнер API"
for ((attempt=0; attempt<=60; attempt++)); do
    state=$("${docker_command[@]}" inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container_id" 2>/dev/null) || fail "Не удалось проверить контейнер API"
    case "$state" in
        'running healthy') break ;;
        'running starting') if ((attempt < 60)); then sleep 2; fi ;;
        *) fail "API не прошёл healthcheck; проверьте состояние контейнера" ;;
    esac
done
[[ $state == 'running healthy' ]] || fail "API не стал healthy за отведённое время"
printf 'Обновление API завершено: контейнер healthy.\n'
