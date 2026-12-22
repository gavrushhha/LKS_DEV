"""Выбор проверок PR с безопасным повторным использованием успешного CI."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SPEC_FILES = frozenset(
    {
        "backend/openapi/openapi.yaml",
        "docs/api/ЛКС_этап1_расписание_журнал.openapi.yaml",
    }
)
WORKFLOWS = {"backend": "ci.yml", "frontend": "frontend.yml"}
GIT = shutil.which("git")
if GIT is None:
    raise RuntimeError("Git не установлен")


def relevant(path: str, area: str) -> bool:
    """Определить влияние пути на проверки выбранной части проекта."""
    if path.lower().endswith(".md"):
        return False
    if path.startswith((".github/workflows/", ".github/scripts/")):
        return True
    if area == "backend":
        return (
            path in SPEC_FILES
            or path == "docker-compose.t14-test.yml"
            or path.startswith("infra/observability/")
            or path.startswith("backend/")
            and (
                path.endswith((".py", ".json", ".mako"))
                or path.startswith("backend/tests/load/")
                or path == "backend/tests/contract/schemathesis.toml"
                or path
                in {
                    "backend/pyproject.toml",
                    "backend/alembic.ini",
                    "backend/Dockerfile",
                    "backend/.dockerignore",
                }
            )
        )
    return path.startswith("frontend/")


def changed_paths(start: str, end: str, *, pr_diff: bool = False) -> list[str]:
    """Получить пути обоих концов переименований, включая удаления."""
    if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (start, end)):
        raise ValueError("Некорректная ссылка Git")
    # --no-renames намеренно сохраняет старый путь кода при переносе в Markdown.
    revision = [f"{start}...{end}"] if pr_diff else [start, end]
    output = subprocess.check_output(  # noqa: S603 — SHA проверены, shell не используется.
        [GIT, "diff", "--name-only", "--no-renames", "-z", *revision, "--"],
        stderr=subprocess.DEVNULL,
    )
    return [path for path in output.decode("utf-8", errors="surrogateescape").split("\0") if path]


def successful_runs(repository: str, area: str) -> list[dict]:
    """Прочитать успешные запуски только соответствующего workflow."""
    query = urlencode({"event": "pull_request", "status": "success", "per_page": 30})
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    if not api.startswith("https://"):
        raise ValueError("GitHub API должен использовать HTTPS")
    request = Request(  # noqa: S310 — HTTPS к API, заданному окружением GitHub Actions.
        f"{api}/repos/{repository}/actions/workflows/{WORKFLOWS[area]}/runs?{query}",
        headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urlopen(request, timeout=10) as response:  # noqa: S310 — схема проверена выше.
        return json.load(response)["workflow_runs"]


def should_run(event: dict, area: str) -> tuple[bool, str]:
    """Пропустить проверки только без новых релевантных изменений и с доказательством."""
    pr = event["pull_request"]
    base, head = pr["base"]["sha"], pr["head"]["sha"]
    if not any(relevant(path, area) for path in changed_paths(base, head, pr_diff=True)):
        return False, "В полном PR нет изменений для этих проверок"

    if event.get("action") != "synchronize" or not event.get("before"):
        return True, "Начальная или повторно открытая проверка полного PR"
    if any(relevant(path, area) for path in changed_paths(event["before"], head)):
        return True, "Обновление содержит код или конфигурацию"

    repository = event["repository"]["full_name"]
    for run in successful_runs(repository, area):
        if (
            run.get("event") != "pull_request"
            or run.get("status") != "completed"
            or run.get("conclusion") != "success"
        ):
            continue
        if run.get("head_repository", {}).get("id") != pr["head"]["repo"]["id"]:
            continue
        if not any(item["number"] == pr["number"] for item in run.get("pull_requests", [])):
            continue
        # head/base в pull_requests меняются; run-name фиксирует базу события
        # неизменяемо. Старые запуски без такого маркера не доказывают tested base.
        if run.get("display_title") != f"PR #{pr['number']} base {base}":
            continue
        tested_head = run["head_sha"]
        if not any(relevant(path, area) for path in changed_paths(tested_head, head)):
            return False, f"Эквивалентный код с текущей base уже проверен запуском {run['id']}"
    return True, "Нет доказанного успешного запуска эквивалентного кода этого PR"


def main() -> None:
    """Выставить безопасный output для зависимых job без установки зависимостей."""
    run = True
    try:
        area = sys.argv[1]
        if area not in WORKFLOWS:
            raise ValueError("Неизвестная область проверок")
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        run, reason = should_run(event, area)
        print(reason)
    except Exception as exc:
        # Нет refs/API/token или ошибка формата — выполнять, а не скрывать проверки.
        run = True
        print(f"::warning::Не удалось доказать возможность пропуска ({type(exc).__name__}); запускаем CI")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"run={str(run).lower()}\n")


if __name__ == "__main__":
    main()
