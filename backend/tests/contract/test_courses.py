"""Проверки статической спецификации и недоступной политики дисциплин."""

from uuid import uuid4

import pytest
import yaml

from app.core.deps import User, get_current_user
from app.main import app
from scripts.export_openapi import REFERENCE_SPECS

pytestmark = pytest.mark.contract


def test_courses_contract():
    """Сверить обе копии операций и схем с генерируемой спецификацией."""
    actual = app.openapi()
    paths = {k: v for k, v in actual["paths"].items() if k.startswith("/api/v1/courses")}
    assert len(paths) == 5
    for path in paths.values():
        for op in path.values():
            assert {"bearerAuth": []} in op["security"]
            for code in ("400", "401", "403", "503"):
                assert "application/problem+json" in op["responses"][code]["content"]
    for reference in REFERENCE_SPECS:
        expected = yaml.safe_load(reference.read_text(encoding="utf-8"))
        for path, spec in paths.items():
            assert spec == expected["paths"][path]
        for name in ("Course", "VersionInfo"):
            assert actual["components"]["schemas"][name] == expected["components"]["schemas"][name]


@pytest.mark.parametrize("role", ["teacher", "student", "parent", "curator", "methodist", "admin"])
async def test_unconfigured_course_policy(client, monkeypatch, role):
    """Исключить получение прав журнала по аналогии при отсутствии политики дисциплин."""
    base = f"/api/v1/courses/{uuid4()}"
    operations = [("GET", "/api/v1/courses")]
    for kind in ("rpd", "fos"):
        path = f"{base}/{kind}"
        operations.extend([("GET", path), ("POST", path), ("GET", path + "/versions")])
    for method, route in operations:
        assert (await client.request(method, route)).status_code == 401
    actor = User(str(uuid4()), "synthetic", (role,))
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: actor)
    for method, route in operations:
        response = await client.request(method, route)
        assert response.status_code == 503
        assert response.json()["code"] == "course_policy_unavailable"
        assert response.headers["content-type"] == "application/problem+json"
