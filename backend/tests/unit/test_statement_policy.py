"""Границы штатной политики и отдельные полномочия учебного офиса."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.core.deps import User
from app.core.errors import ApiError
from app.integrations.access import AccessClient
from app.integrations.access_stub import StubAccessProvider, StubGrant, StubPolicy, StubPrincipal
from app.schemas.statements import SourceStatement, StatementMutation, StatementRow
from app.services.statement_policy import StatementWorkflowPolicy


@pytest.mark.parametrize(
    "grants,allowed", [((), False), (("offering",), False), (("offering", "group"), True)]
)
async def test_methodist_submit_requires_separate_scoped_office_grants(grants, allowed):
    actor, offering = uuid4(), uuid4()
    provider = StubAccessProvider(
        StubPolicy(
            principals=(
                StubPrincipal(id=actor, login="methodist", roles=("methodist",), managed_group_ids=("g",)),
            ),
            token_hashes={},
            grants=tuple(
                StubGrant(
                    user_id=actor,
                    resource=kind,
                    resource_id=str(offering) if kind == "offering" else "g",
                    actions=("statement_submit",),
                )
                for kind in grants
            ),
        )
    )
    policy = StatementWorkflowPolicy(AccessClient(provider))
    current = SourceStatement(
        source_guid=uuid4(),
        offering_id=offering,
        period_id=uuid4(),
        kind="regular",
        version=1,
        source_status="draft",
        discipline="Алгебра",
        period="Осень",
        rows=[
            StatementRow(
                source_slot_id="1",
                student_id=uuid4(),
                group_id="g",
                student_name="Синтетический студент",
                final_mark="5",
            )
        ],
    )
    if allowed:
        decision = await policy.apply(
            User(str(actor), "methodist", ("methodist",)), current, "submit", StatementMutation(revision=1)
        )
        assert decision.snapshot.workflow_state == "formed" and decision.event_type == "statement.formed"
    else:
        with pytest.raises(ApiError) as error:
            await policy.apply(
                User(str(actor), "methodist", ("methodist",), managed_group_ids=("g",)),
                current,
                "submit",
                StatementMutation(revision=1),
            )
        assert error.value.status_code == 403


@pytest.mark.parametrize("proof,allowed", [(False, False), (True, True)])
async def test_ready_close_requires_separate_source_signature_proof(proof, allowed):
    actor = uuid4()
    policy = StatementWorkflowPolicy(AccessClient())
    current = SourceStatement(
        source_guid=uuid4(),
        offering_id=uuid4(),
        period_id=uuid4(),
        kind="regular",
        version=1,
        source_status="readyClose",
        source_signature_confirmed=proof,
        fixed_at=datetime.now(UTC),
        discipline="Алгебра",
        period="Осень",
        rows=[],
    )
    user = User(str(actor), "admin", ("admin",))
    if allowed:
        decision = await policy.apply(user, current, "close", StatementMutation(revision=1))
        assert decision.snapshot.closed_at is not None and decision.event_type == "statement.closed"
        assert decision.snapshot.signed_at is None and decision.snapshot.signature_stub is False
    else:
        with pytest.raises(ApiError) as error:
            await policy.apply(user, current, "close", StatementMutation(revision=1))
        assert error.value.code == "statement_signature_required"
