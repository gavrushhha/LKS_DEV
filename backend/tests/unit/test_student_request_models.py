"""Проверки ограничений моделей заявок в изолированной базе."""

from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.student_requests import RequestBase, RequestTemplate, StudentRequest


def test_template_version_and_request_state_constraints() -> None:
    engine = create_engine("sqlite://").execution_options(schema_translate_map={"app": None})
    RequestBase.metadata.create_all(engine)
    with Session(engine) as session:
        template = RequestTemplate(
            id=uuid4(),
            code="study",
            version=1,
            title="Справка",
            kind="study_certificate",
            fields={"fields": []},
            is_active=True,
        )
        session.add(template)
        session.commit()
        session.add(
            RequestTemplate(
                id=uuid4(),
                code="study",
                version=1,
                title="Повтор",
                kind="study_certificate",
                fields={"fields": []},
                is_active=True,
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()
        session.add(
            StudentRequest(
                id=uuid4(),
                template_id=template.id,
                student_id=uuid4(),
                scope_id="group-a",
                status="unknown",
                template_snapshot={},
                answers={},
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
    engine.dispose()
