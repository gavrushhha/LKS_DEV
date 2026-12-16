"""Проверки выбора CI для контрактов и наблюдаемости."""

import importlib.util
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml

_path = Path(__file__).resolve().parents[3] / ".github" / "scripts" / "ci_changes.py"
_spec = importlib.util.spec_from_file_location("ci_changes", _path)
assert _spec is not None and _spec.loader is not None
ci_changes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_changes)


def _matches_workflow(path: str) -> bool:
    workflow = _path.parents[1] / "workflows" / "ci.yml"
    # YAML 1.1 разбирает ключ on как логическое значение.
    config = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    paths = config.get("on", config.get(True))["pull_request"]["paths"]
    selected = False
    for pattern in paths:
        if fnmatchcase(path, pattern.removeprefix("!")):
            selected = not pattern.startswith("!")
    return selected


@pytest.mark.parametrize(
    "path",
    [
        "infra/observability/alerts.yml",
        "infra/observability/dashboard.json",
        "docker-compose.t14-test.yml",
        "backend/tests/load/schedule.js",
        "backend/tests/contract/schemathesis.toml",
        "backend/openapi/openapi.yaml",
        "docs/api/ЛКС_этап1_расписание_журнал.openapi.yaml",
    ],
)
def test_backend_configuration_changes_run_checks(path: str) -> None:
    """Включить проверки при изменении исполняемых сценариев и контракта."""
    assert _matches_workflow(path)
    assert ci_changes.relevant(path, "backend")


def test_documentation_does_not_trigger_backend() -> None:
    """Сохранить пропуск проверок для изменений только Markdown."""
    assert not _matches_workflow("infra/observability/README.md")
    assert not ci_changes.relevant("infra/observability/README.md", "backend")
