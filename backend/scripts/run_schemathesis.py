"""Запуск Schemathesis только для явно подготовленного локального стенда."""

import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit


def main() -> int:
    """Проверить ограничения окружения и запустить проверку эталонной схемы."""
    if os.environ.get("LKS_SCHEMATHESIS_DISPOSABLE") != "synthetic":
        raise SystemExit(
            "Подтвердите изолированный синтетический стенд: LKS_SCHEMATHESIS_DISPOSABLE=synthetic"
        )
    if not os.environ.get("LKS_SCHEMATHESIS_TOKEN"):
        raise SystemExit("Укажите тестовый LKS_SCHEMATHESIS_TOKEN через окружение")
    target = os.environ.get("LKS_SCHEMATHESIS_URL", "")
    parsed = urlsplit(target)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise SystemExit("Разрешён только локальный HTTP-адрес без пути, учётных данных и параметров")
    backend = Path(__file__).resolve().parents[1]
    config = backend / "tests" / "contract" / "schemathesis.toml"
    schema = backend / "openapi" / "openapi.yaml"
    return subprocess.call(  # noqa: S603 — фиксированный исполняемый файл и проверенный локальный адрес.
        [
            sys.executable,
            "-c",
            "from schemathesis.cli import schemathesis; schemathesis()",
            "--config-file",
            str(config),
            "run",
            str(schema),
            "--url",
            target,
            "--workers",
            "1",
        ],
        cwd=backend,
    )


if __name__ == "__main__":
    raise SystemExit(main())
