"""Проверки адаптера реальных структур ведомостей без записи в источник."""

import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.errors import ApiError
from app.schemas.statements import SourceStatement, StatementRow
from app.source.tandem.statement_reader import TandemStatementSource


async def test_reader_requires_verified_bindings():
    source = TandemStatementSource(MagicMock(), None)
    with pytest.raises(ApiError) as error:
        await source.get(uuid4(), session=MagicMock())
    assert error.value.code == "statement_mapping_unavailable"


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "duplicate_path",
        "student_id",
        "student_guid",
        "wpe_id",
        "journal_guid",
        "period_guid",
        "academic_group_id",
        "missing_path",
        "extra_slot",
        "history_false",
        "history_selection",
        "history_conflict",
        "history_unknown_date",
        "current_group_changed",
    ],
)
async def test_reader_uses_real_shape_and_explicit_mapping(tmp_path, defect):
    guid, offering, period, student = (uuid4() for _ in range(4))
    journal, wpe, group_guid = uuid4(), uuid4(), uuid4()
    path = tmp_path / "bindings.json"
    binding = {
        "source_journal_guid": str(journal),
        "source_period_guid": str(period),
        "source_slots": {
            "10": {"wpe_id": "40", "wpe_guid": str(wpe), "academic_group_guid": str(group_guid)}
        },
        "offering_id": str(offering),
        "period_id": str(period),
        "version": 7,
        "kind": "regular",
        "discriminator": 664,
        "discipline": "Алгебра",
        "period": "Осень",
        "student_ids": {"20": str(student)},
        "student_groups": {"20": "1"},
        "source_utc_offset_minutes": 180,
        "mark_values": {"30": "5"},
        "rating_part_number": 1,
        "rating_divisor": "1000",
        "total_divisor": "1000",
    }
    path.write_text(json.dumps({str(guid): binding}), encoding="utf-8")
    client = SimpleNamespace(
        connect=AsyncMock(),
        fetch=AsyncMock(
            return_value=[
                {
                    "discriminator": 664,
                    "source_status": "fixDocument",
                    "number_p": "42",
                    "formingdate_p": date(2026, 12, 1),
                    "fixationdate_p": None,
                    "closedate_p": None,
                    "slots": [
                        {
                            "slot_id": "10",
                            "student_id": "20",
                            "identity_paths": [
                                {
                                    "student_id": "20",
                                    "student_guid": str(student),
                                    "wpe_id": "40",
                                    "wpe_guid": str(wpe),
                                    "journal_guid": str(journal),
                                    "period_guid": str(period),
                                    "academic_group_id": "1",
                                    "history_confirmed": True,
                                    "academic_group_guid": str(group_guid),
                                }
                            ],
                            "ratings": [{"part_number": 1, "rating": "35500", "admitted": True}],
                            "marks": [{"value_id": "30", "totals": ["80000"]}],
                        }
                    ],
                }
            ]
        ),
    )
    session = MagicMock()
    session.scalars = AsyncMock(return_value=[SimpleNamespace(id=student, name="Студент", group_id="1")])
    reader = TandemStatementSource(client, str(path))
    slot = client.fetch.return_value[0]["slots"][0]
    if defect == "current_group_changed":
        session.scalars.return_value[0].group_id = "999"
    elif defect == "duplicate_path":
        slot["identity_paths"] *= 2
    elif defect and defect.startswith("history_"):
        if defect == "history_false":
            slot["identity_paths"][0]["history_confirmed"] = False
        else:
            alternative = dict(slot["identity_paths"][0])
            alternative.update(
                academic_group_id="999",
                academic_group_guid=str(uuid4()),
                history_confirmed=defect == "history_conflict",
            )
            slot["identity_paths"].append(alternative)
            if defect == "history_unknown_date":
                client.fetch.return_value[0]["formingdate_p"] = None
    elif defect == "missing_path":
        slot["identity_paths"] = []
    elif defect == "extra_slot":
        slot["slot_id"] = "999"
    elif defect:
        path_value = slot["identity_paths"][0]
        changed = dict(path_value)
        changed[defect] = "999" if defect in {"student_id", "wpe_id", "academic_group_id"} else str(uuid4())
        slot["identity_paths"].append(changed)
    if defect not in {None, "duplicate_path", "history_selection", "current_group_changed"}:
        with pytest.raises(ApiError) as failure:
            await reader.get(guid, session=session)
        assert failure.value.code == "statement_mapping_unavailable"
        return
    result = await reader.get(guid, session=session)
    assert result.version == 7 and result.source_guid == guid
    assert result.rows[0].current_rating == "35.5" and result.rows[0].total is None
    assert result.rows[0].final_points == 80 and result.rows[0].final_points_entered
    assert result.rows[0].final_mark == "5"
    assert client.fetch.call_args.args[1] == str(guid)
    assert client.fetch.call_args.args[0].lstrip().startswith("SELECT")
    client.fetch.return_value[0]["slots"][0]["marks"].append({"value_id": "30", "totals": ["1"]})
    with pytest.raises(ApiError) as error:
        await reader.get(guid, session=session)
    assert error.value.code == "statement_mapping_unavailable"


def test_nonrating_kind_does_not_coerce_rating_to_zero():
    row = StatementRow(
        source_slot_id="10", student_id=uuid4(), group_id="1", student_name="Студент", current_rating="0"
    )
    with pytest.raises(ValidationError):
        SourceStatement(
            source_guid=uuid4(),
            offering_id=uuid4(),
            period_id=uuid4(),
            version=1,
            kind="retake_2",
            source_status="noMark",
            discipline="Алгебра",
            period="Осень",
            rows=[row],
        )


async def test_s3_store_has_no_public_link_or_acl():
    from app.integrations.statement_files import S3StatementFiles

    client = MagicMock()
    store = S3StatementFiles(client, "private-statements")
    await store.put("statements/test.pdf", b"pdf", "application/pdf")
    client.put_object.assert_called_once_with(
        Bucket="private-statements", Key="statements/test.pdf", Body=b"pdf", ContentType="application/pdf"
    )
    client.put_object.side_effect = OSError("недоступно")
    with pytest.raises(ApiError) as error:
        await store.put("statements/test.pdf", b"pdf", "application/pdf")
    assert error.value.status_code == 503 and error.value.code == "statement_files_unavailable"


def test_unknown_export_template_is_not_silently_replaced():
    from datetime import UTC, datetime

    from app.schemas.statements import StatementResponse
    from app.services.statement_export import render_statement

    snapshot = StatementResponse(
        id=uuid4(),
        imported_at=datetime.now(UTC),
        source_guid=uuid4(),
        offering_id=uuid4(),
        period_id=uuid4(),
        version=1,
        kind="regular",
        source_status="noMark",
        discipline="Алгебра",
        period="Осень",
        rows=[],
        template_id="not_connected",
    )
    with pytest.raises(ApiError) as error:
        render_statement(snapshot, "pdf")
    assert error.value.status_code == 503 and error.value.code == "statement_template_unavailable"


@pytest.mark.parametrize("kind", ["date", "naive", "aware"])
def test_source_timestamp_normalizes_to_utc(kind):
    from datetime import UTC, datetime, timedelta, timezone

    from app.source.tandem.statement_reader import _timestamp

    value = date(2026, 12, 12) if kind == "date" else datetime(2026, 12, 12)
    if kind == "aware":
        value = value.replace(tzinfo=timezone(timedelta(hours=3)))
    result = _timestamp(value, 180)
    assert result == datetime(2026, 12, 11, 21, tzinfo=UTC) and result.tzinfo is UTC
