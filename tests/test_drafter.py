"""Tests for the resolution drafter (SE-22). The model is always FakeModelClient: no API calls."""

import ast
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from settlement.agents import drafter as drafter_module
from settlement.agents.classifier import Classification
from settlement.agents.drafter import (
    SCHEMA,
    DraftQuery,
    Proposal,
    describe_for_drafter,
    draft,
    facts,
    load_drafter_prompt,
    parse_proposal,
    placeholders,
    render,
    to_resolution,
)
from settlement.agents.errors import InvalidAgentOutput
from settlement.agents.fake import FakeModelClient, reply
from settlement.agents.ledger import InMemoryLedger
from settlement.agents.pricing import parse_price_list
from settlement.agents.prompts import Prompt
from settlement.agents.records import Outcome
from settlement.agents.runner import AgentContext
from settlement.domain.errors import InvalidModel
from settlement.domain.identifiers import ISIN, LEI
from settlement.domain.models import (
    Break,
    BreakType,
    FieldDifference,
    Party,
    ResolutionAction,
    ResolutionStatus,
    SettlementMethod,
    Side,
    StatementLine,
    Trade,
)

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
PRICES = parse_price_list(
    """
version: "test"
currency: "USD"
models:
  claude-opus-5-5: {input: "4.00", output: "20.00", cache_read: "0.20", cache_write: "5.00"}
"""
)
PROMPT = Prompt(name="drafter", version="v1", text="Draft a resolution.")
LEI_OURS = LEI("5493001KJTIIGC8Y1R12")

TRADE = Trade(
    trade_id="T-1",
    isin=ISIN("US0378331005"),
    side=Side.BUY,
    quantity=Decimal("1000"),
    price=Decimal("150.25"),
    consideration=Decimal("150250.00"),
    currency="USD",
    counterparty=Party("P1", "Barclays", LEI_OURS),
    trade_date=date(2026, 11, 30),
    intended_settlement_date=date(2026, 12, 1),
    settlement_method=SettlementMethod.DVP,
)
LINE = StatementLine(
    line_id="L-1",
    source="CUSTODIAN",
    isin=ISIN("US0378331005"),
    side=Side.BUY,
    quantity=Decimal("900"),
    consideration=Decimal("150250.00"),
    currency="USD",
    counterparty_lei=LEI_OURS,
    intended_settlement_date=date(2026, 12, 1),
    reference="T-1",
)
BREAK = Break(
    break_id="B-QUANTITY_BREAK-T-1",
    break_type=BreakType.QUANTITY_BREAK,
    ours=TRADE,
    theirs=LINE,
    evidence=(FieldDifference("quantity", ours="1000", theirs="900"),),
    intended_settlement_date=date(2026, 12, 1),
    raised_at=NOW,
)
CLASSIFIED = Classification(
    root_cause=BreakType.QUANTITY_BREAK,
    evidence_fields=("quantity",),
    confidence=Decimal("0.9"),
    explanation="We booked 1000 shares; the custodian shows 900.",
)
# The custodian shows a trade we never booked. Chasing the counterparty is allowed here, so
# the tests about CHASE_COUNTERPARTY use this break: on a quantity break only ESCALATE is.
ORPHAN = Break(
    break_id="B-UNMATCHED_INSTRUCTION-L-1",
    break_type=BreakType.UNMATCHED_INSTRUCTION,
    ours=None,
    theirs=LINE,
    evidence=(FieldDifference("trade", ours="missing", theirs="present"),),
    intended_settlement_date=date(2026, 12, 1),
    raised_at=NOW,
)
ORPHAN_CLASSIFIED = Classification(
    root_cause=BreakType.UNMATCHED_INSTRUCTION,
    evidence_fields=("trade",),
    confidence=Decimal("0.9"),
    explanation="The custodian shows a trade we have no booking for.",
)


def answer(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "action": "ESCALATE",
        "evidence_fields": ["quantity"],
        "rationale": "We can't tell whose quantity is wrong, so a person should decide.",
        "query_subject": "Quantity on trade {trade_id}",
        "query_body": "Please confirm the correct quantity for trade {trade_id} in {isin}.",
    }
    return data | overrides


def chase(**overrides: Any) -> dict[str, Any]:
    """A CHASE_COUNTERPARTY answer for ORPHAN."""
    data: dict[str, Any] = {
        "action": "CHASE_COUNTERPARTY",
        "evidence_fields": ["trade"],
        "rationale": "The custodian shows trade {trade_id}, which we have not booked.",
        "query_subject": "Trade {trade_id}",
        "query_body": "Your statement shows trade {trade_id} in {isin}. We have no matching "
        "booking. Please confirm the trade details.",
    }
    return data | overrides


def context(client: FakeModelClient, ledger: InMemoryLedger | None = None) -> AgentContext:
    return AgentContext(
        client=client, ledger=ledger or InMemoryLedger(), prices=PRICES, clock=lambda: NOW
    )


def parse(**overrides: Any) -> Proposal:
    return parse_proposal(answer(**overrides), BREAK, CLASSIFIED)


def test_schema_allows_exactly_the_fixed_actions() -> None:
    assert SCHEMA["properties"]["action"]["enum"] == [a.value for a in ResolutionAction]


def test_schema_requires_every_field_and_nothing_extra() -> None:
    assert set(SCHEMA["required"]) == set(SCHEMA["properties"])
    assert SCHEMA["additionalProperties"] is False


def test_the_model_may_only_name_the_trade_never_a_side() -> None:
    """No {quantity.ours}: the model can't credit our value to them, because it never writes
    either side's value. Code does, in facts()."""
    assert placeholders(BREAK) == {
        "trade_id": "T-1",
        "isin": "US0378331005",
        "intended_settlement_date": "2026-12-01",
    }


def test_a_custodian_line_with_no_booking_still_has_a_trade_id() -> None:
    assert placeholders(ORPHAN)["trade_id"] == "T-1"  # their reference


def test_render_fills_in_the_real_values() -> None:
    text = render("Trade {trade_id} in {isin}", placeholders(BREAK), "rationale")

    assert text == "Trade T-1 in US0378331005"


def test_code_writes_each_sides_value_next_to_the_right_side() -> None:
    assert facts(BREAK, ("quantity",), "theirs") == "quantity: ours 1000, theirs 900"
    assert facts(BREAK, ("quantity",), "yours") == "quantity: ours 1000, yours 900"


def test_writing_one_sides_value_is_rejected() -> None:
    """The finding: {quantity.theirs} where we mean ours. Every value is real, but the
    sentence credits it to the wrong side. So the model may not write side values at all."""
    with pytest.raises(ValueError, match=r"uses \{quantity\.theirs\}; don't write either side"):
        render("We booked {quantity.theirs} shares.", placeholders(BREAK), "query_body")


def test_a_number_typed_by_the_model_is_an_unsupported_claim() -> None:
    with pytest.raises(ValueError, match=r"rationale states \['900'\] directly"):
        render("They hold 900 shares.", placeholders(BREAK), "rationale")


def test_a_placeholder_the_break_lacks_is_rejected() -> None:
    with pytest.raises(ValueError, match=r"uses \{account\}, which this break doesn't have"):
        render("Our account is {account}.", placeholders(BREAK), "query_body")


def test_a_malformed_placeholder_is_rejected() -> None:
    with pytest.raises(ValueError, match="malformed placeholder"):
        render("Trade {trade_id is late.", placeholders(BREAK), "rationale")


def test_a_good_answer_becomes_a_proposal_with_values_filled_in() -> None:
    proposal = parse()

    assert proposal.action == ResolutionAction.ESCALATE
    assert proposal.rationale == (
        "quantity: ours 1000, theirs 900\n\n"
        "We can't tell whose quantity is wrong, so a person should decide."
    )
    assert proposal.query == DraftQuery(
        subject="Quantity on trade T-1",
        body="quantity: ours 1000, yours 900\n\n"
        "Please confirm the correct quantity for trade T-1 in US0378331005.",
    )


def test_an_action_the_policy_forbids_for_this_cause_is_rejected() -> None:
    with pytest.raises(ValueError, match="REINSTRUCT is not allowed for a QUANTITY_BREAK break"):
        parse(action="REINSTRUCT")


def test_a_date_mismatch_is_not_rebooked_when_nobody_knows_whose_date_is_wrong() -> None:
    """The break shows our date and theirs differ. If theirs is wrong, rebooking our trade
    would break a correct booking, and nothing says which one is wrong, so code refuses."""
    dates = replace(
        BREAK,
        break_id="B-DATE_MISMATCH-T-1",
        break_type=BreakType.DATE_MISMATCH,
        evidence=(
            FieldDifference("intended_settlement_date", ours="2026-12-01", theirs="2026-12-02"),
        ),
    )
    classified = replace(
        CLASSIFIED,
        root_cause=BreakType.DATE_MISMATCH,
        evidence_fields=("intended_settlement_date",),
    )
    answer_ = answer(
        action="CANCEL_AND_REBOOK",
        evidence_fields=["intended_settlement_date"],
        rationale="We settle on {intended_settlement_date.ours}, they on "
        "{intended_settlement_date.theirs}.",
        query_subject="",
        query_body="",
    )

    with pytest.raises(ValueError, match=r"CANCEL_AND_REBOOK is not allowed .* \['ESCALATE'\]"):
        parse_proposal(answer_, dates, classified)


def test_below_the_confidence_threshold_only_escalate_is_accepted() -> None:
    """'Escalate when unsure' is a code rule, not a line in the prompt."""
    unsure = replace(ORPHAN_CLASSIFIED, confidence=Decimal("0.5"))

    parse_proposal(chase(), ORPHAN, ORPHAN_CLASSIFIED)  # sure enough: chasing is fine
    with pytest.raises(ValueError, match="confidence 0.5 is below 0.6, so only ESCALATE"):
        parse_proposal(chase(), ORPHAN, unsure)
    escalated = parse_proposal(chase(action="ESCALATE"), ORPHAN, unsure)

    assert escalated.action == ResolutionAction.ESCALATE


def test_the_model_is_told_when_only_escalate_is_allowed() -> None:
    unsure = replace(CLASSIFIED, confidence=Decimal("0.5"))

    sent = json.loads(describe_for_drafter(BREAK, unsure))

    assert sent["allowed_actions"] == ["ESCALATE"]


def test_an_action_outside_the_fixed_set_is_rejected() -> None:
    with pytest.raises(ValueError, match="action must be one of the fixed actions"):
        parse(action="WRITE_OFF")


def test_citing_a_field_the_break_does_not_have_is_rejected() -> None:
    with pytest.raises(ValueError, match=r"you cited \['price'\]"):
        parse(evidence_fields=["quantity", "price"])


def test_chasing_the_counterparty_needs_a_query() -> None:
    with pytest.raises(InvalidModel, match="CHASE_COUNTERPARTY needs a query"):
        parse_proposal(chase(query_subject="", query_body=""), ORPHAN, ORPHAN_CLASSIFIED)


def test_a_chase_carries_its_email_with_values_filled_in() -> None:
    proposal = parse_proposal(chase(), ORPHAN, ORPHAN_CLASSIFIED)

    assert proposal.action == ResolutionAction.CHASE_COUNTERPARTY
    assert proposal.query == DraftQuery(
        subject="Trade T-1",
        body="trade: ours missing, yours present\n\n"
        "Your statement shows trade T-1 in US0378331005. We have no matching booking. "
        "Please confirm the trade details.",
    )


def test_other_actions_may_leave_the_query_empty() -> None:
    proposal = parse(action="ESCALATE", query_subject="", query_body="")

    assert proposal.query is None


def test_half_a_query_is_rejected() -> None:
    with pytest.raises(ValueError, match="both be filled in, or both be empty"):
        parse(query_body="")


def test_draft_sends_the_break_the_classification_and_the_placeholders() -> None:
    client = FakeModelClient(reply(json.dumps(answer())))

    result = draft(BREAK, CLASSIFIED, prompt=PROMPT, context=context(client))

    (request,) = client.requests
    sent = json.loads(request.messages[0].text)
    assert request.agent == "drafter"
    assert request.schema == SCHEMA
    assert sent["classification"]["root_cause"] == "QUANTITY_BREAK"
    assert sent["allowed_actions"] == ["ESCALATE"]  # whose quantity is wrong is unknown
    assert sent["placeholders"] == ["{intended_settlement_date}", "{isin}", "{trade_id}"]
    assert request.messages[0].text == describe_for_drafter(BREAK, CLASSIFIED)
    assert result.output.action == ResolutionAction.ESCALATE


def test_an_unsupported_claim_gets_one_reask_saying_what_was_wrong() -> None:
    client = FakeModelClient(
        reply(json.dumps(answer(query_body="Your statement shows 900 shares."))),
        reply(json.dumps(answer())),
    )

    result = draft(BREAK, CLASSIFIED, prompt=PROMPT, context=context(client))

    assert [r.outcome for r in result.records] == [Outcome.INVALID, Outcome.OK]
    assert "states ['900'] directly" in client.requests[1].messages[-1].text


def test_done_when_unsupported_claims_fail() -> None:
    """A claim the break can't back up, twice: a clear domain error, both calls costed."""
    ledger = InMemoryLedger()
    unsupported = json.dumps(answer(rationale="Our price {price.ours} was wrong."))
    client = FakeModelClient(reply(unsupported), reply(unsupported))

    with pytest.raises(InvalidAgentOutput, match="drafter: answer still invalid"):
        draft(BREAK, CLASSIFIED, prompt=PROMPT, context=context(client, ledger))

    assert len(client.requests) == 2
    assert ledger.total_cost() == Decimal("0.028")


def test_done_when_every_proposal_traces_to_break_evidence() -> None:
    """Everything a proposal states comes from the break: its cited fields are the break's
    evidence fields, and every value in its text is one of the break's values."""
    client = FakeModelClient(reply(json.dumps(answer())))

    proposal = draft(BREAK, CLASSIFIED, prompt=PROMPT, context=context(client)).output

    assert set(proposal.evidence_fields) <= {item.field for item in BREAK.evidence}
    assert proposal.query is not None
    texts = [proposal.rationale, proposal.query.subject, proposal.query.body]
    evidence = {value for item in BREAK.evidence for value in (item.ours, item.theirs)}
    values = set(placeholders(BREAK).values()) | evidence
    stated = {
        word.strip(".;,")
        for text in texts
        for word in text.split()
        if any(c.isdigit() for c in word)
    }
    assert stated <= values


def test_the_resolution_waits_for_a_person() -> None:
    client = FakeModelClient(reply(json.dumps(answer())))
    result = draft(BREAK, CLASSIFIED, prompt=PROMPT, context=context(client))

    resolution = to_resolution(BREAK, result, resolution_id="R-1")

    assert resolution.status == ResolutionStatus.PROPOSED
    assert resolution.approved_by is None
    assert resolution.proposed_by == "drafter/v1"  # so SE-14 makes someone else approve it
    assert resolution.break_id == "B-QUANTITY_BREAK-T-1"
    assert resolution.rationale.startswith("quantity: ours 1000, theirs 900\n\n")


def test_drafting_a_break_again_gives_a_new_resolution_id() -> None:
    """After a rejection the same break is drafted again; each proposal keeps its own id."""
    client = FakeModelClient(reply(json.dumps(answer())), reply(json.dumps(answer())))
    first = draft(BREAK, CLASSIFIED, prompt=PROMPT, context=context(client))
    second = draft(BREAK, CLASSIFIED, prompt=PROMPT, context=context(client))

    ids = {
        to_resolution(BREAK, first, resolution_id="R-1").resolution_id,
        to_resolution(BREAK, second, resolution_id="R-2").resolution_id,
    }

    assert ids == {"R-1", "R-2"}


def test_the_drafter_cannot_reach_anything_that_applies_a_fix() -> None:
    """approve/reject/amend live in domain.controls, and writes live in storage. The drafter
    imports neither, so it has no way to act on its own proposal."""
    source = Path(drafter_module.__file__).read_text(encoding="utf-8")
    imported = {
        node.module
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module
    } | {
        alias.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Import)
        for alias in node.names
    }

    forbidden = {
        name
        for name in imported
        if name.startswith(("settlement.domain.controls", "settlement.storage"))
    }
    assert forbidden == set()


def test_prompt_v1_loads_and_names_every_action() -> None:
    prompt = load_drafter_prompt("v1")

    assert [a.value for a in ResolutionAction if a.value not in prompt.text] == []
