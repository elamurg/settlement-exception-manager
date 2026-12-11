"""Tests for SE-21, the investigator: the static data change model, gathering and linking,
then the agent that explains the result."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from settlement.agents.fake import FakeModelClient, reply
from settlement.agents.investigator import (
    Pattern,
    investigate,
    load_investigator_prompt,
    parse_investigation,
)
from settlement.agents.ledger import InMemoryLedger
from settlement.agents.pricing import parse_price_list
from settlement.agents.prompts import Prompt
from settlement.agents.runner import AgentContext
from settlement.domain.errors import InvalidModel
from settlement.domain.identifiers import ISIN, LEI
from settlement.domain.investigation import gather, links
from settlement.domain.models import (
    SSI,
    Break,
    BreakType,
    FieldDifference,
    Party,
    SettlementMethod,
    Side,
    StaticDataChange,
    Trade,
)

CHANGED_AT = datetime(2026, 10, 5, 16, 0, tzinfo=UTC)

CHANGE = StaticDataChange(
    change_id="C-1",
    party_id="P-001",
    currency="EUR",
    field="custodian_bic",
    old_value="DEUTDEFFXXX",
    new_value="COBADEFFXXX",
    changed_at=CHANGED_AT,
    changed_by="ops.user1",
)


def test_a_valid_change_is_accepted() -> None:
    assert CHANGE.field == "custodian_bic"


def test_a_change_must_touch_an_ssi_field() -> None:
    with pytest.raises(InvalidModel, match=r"field must be one of"):
        replace(CHANGE, field="custodian_bc")


def test_a_change_must_change_something() -> None:
    with pytest.raises(InvalidModel, match=r"doesn't change anything"):
        replace(CHANGE, new_value=CHANGE.old_value)


def test_a_new_bic_must_be_valid() -> None:
    with pytest.raises(InvalidModel, match=r"BIC must be valid"):
        replace(CHANGE, new_value="not a bic")


def test_an_account_change_is_not_checked_as_a_bic() -> None:
    change = replace(CHANGE, field="safekeeping_account", old_value="ACC-1", new_value="ACC-2")
    assert change.new_value == "ACC-2"


def test_changed_at_needs_a_timezone() -> None:
    with pytest.raises(InvalidModel, match=r"timezone-aware"):
        replace(CHANGE, changed_at=datetime(2026, 10, 5, 16, 0))


@pytest.mark.parametrize("field_name", ["change_id", "party_id", "changed_by"])
def test_text_fields_must_not_be_empty(field_name: str) -> None:
    blank: dict[str, Any] = {field_name: " "}
    with pytest.raises(InvalidModel, match=r"must not be empty"):
        replace(CHANGE, **blank)


# Gathering and linking. The break is raised the morning after CHANGE moved the
# counterparty's BIC from DEUTDEFFXXX to COBADEFFXXX.

RAISED_AT = datetime(2026, 10, 6, 9, 30, tzinfo=UTC)


def make_trade(trade_id: str = "T-1", party_id: str = "P-001") -> Trade:
    return Trade(
        trade_id=trade_id,
        isin=ISIN("DE0007164600"),
        side=Side.BUY,
        quantity=Decimal("1000"),
        price=Decimal("150.25"),
        consideration=Decimal("150250.00"),
        currency="EUR",
        counterparty=Party(
            party_id=party_id, name="Example Bank plc", lei=LEI("HWUPKR0MPOU8FGXBT394")
        ),
        trade_date=date(2026, 10, 5),
        intended_settlement_date=date(2026, 10, 6),
        settlement_method=SettlementMethod.DVP,
    )


def make_break(
    break_id: str = "B-SSI_MISMATCH-T-1",
    *,
    trade: Trade | None = None,
    evidence: tuple[FieldDifference, ...] = (
        # We instructed the new BIC; their custodian still has the old one.
        FieldDifference("counterparty_bic", ours="COBADEFFXXX", theirs="DEUTDEFFXXX"),
    ),
    raised_at: datetime = RAISED_AT,
) -> Break:
    return Break(
        break_id=break_id,
        break_type=BreakType.SSI_MISMATCH,
        ours=trade or make_trade(),
        theirs=None,  # the statement line isn't needed to find related records
        evidence=evidence,
        intended_settlement_date=date(2026, 10, 6),
        raised_at=raised_at,
    )


SSI_BREAK = make_break()


def make_ssi(bic: str, valid_from: date) -> SSI:
    return SSI(
        party_id="P-001",
        currency="EUR",
        custodian_bic=bic,
        safekeeping_account="SAFE-123",
        cash_account="CASH-456",
        valid_from=valid_from,
    )


def test_an_ssi_break_is_linked_to_the_recent_change_that_caused_it() -> None:
    """The ticket's Done-when."""
    related = gather(SSI_BREAK, todays_breaks=[SSI_BREAK], ssis=[], changes=[CHANGE])

    assert related.linked_changes == (CHANGE,)


def test_a_change_to_another_counterparty_is_not_linked() -> None:
    assert not links(SSI_BREAK, replace(CHANGE, party_id="P-002"))


def test_a_change_to_another_currency_is_not_linked() -> None:
    assert not links(SSI_BREAK, replace(CHANGE, currency="USD"))


def test_a_change_to_another_field_is_not_linked() -> None:
    change = replace(
        CHANGE, field="safekeeping_account", old_value="SAFE-1", new_value="COBADEFFXXX"
    )
    assert not links(SSI_BREAK, change)


def test_a_change_that_didnt_set_our_value_is_not_linked() -> None:
    """The change touched the BIC, but not to the value we instructed."""
    assert not links(SSI_BREAK, replace(CHANGE, new_value="BNPAFRPPXXX"))


def test_a_change_made_after_the_break_is_not_linked() -> None:
    assert not links(SSI_BREAK, replace(CHANGE, changed_at=RAISED_AT + timedelta(minutes=1)))


def test_an_old_change_is_neither_recent_nor_linked() -> None:
    old = replace(CHANGE, changed_at=RAISED_AT - timedelta(days=6))

    related = gather(SSI_BREAK, todays_breaks=[], ssis=[], changes=[old])

    assert related.recent_changes == ()
    assert related.linked_changes == ()


def test_recent_changes_are_newest_first_and_include_unlinked_ones() -> None:
    """The model sees every recent change, not only the linked one: context for judgment."""
    earlier = replace(
        CHANGE,
        change_id="C-0",
        field="cash_account",
        old_value="CASH-1",
        new_value="CASH-456",
        changed_at=CHANGED_AT - timedelta(days=1),
    )

    related = gather(SSI_BREAK, todays_breaks=[], ssis=[], changes=[earlier, CHANGE])

    assert related.recent_changes == (CHANGE, earlier)
    assert related.linked_changes == (CHANGE,)


def test_other_breaks_are_the_same_counterpartys_from_the_same_day() -> None:
    same = make_break("B-2", trade=make_trade("T-2"))
    other_counterparty = make_break("B-3", trade=make_trade("T-3", party_id="P-002"))
    yesterday = make_break("B-4", trade=make_trade("T-4"), raised_at=RAISED_AT - timedelta(days=1))

    related = gather(
        SSI_BREAK,
        todays_breaks=[SSI_BREAK, same, other_counterparty, yesterday],
        ssis=[],
        changes=[],
    )

    assert related.other_breaks == (same,)


def test_the_same_day_is_compared_in_utc() -> None:
    """01:00 in Paris on 7 October is still 6 October in UTC, so it's the same day."""
    paris = timezone(timedelta(hours=2))
    late = make_break(
        "B-2", trade=make_trade("T-2"), raised_at=datetime(2026, 10, 7, 1, 0, tzinfo=paris)
    )

    related = gather(SSI_BREAK, todays_breaks=[late], ssis=[], changes=[])

    assert related.other_breaks == (late,)


def test_ssi_history_is_the_counterpartys_oldest_first() -> None:
    new = make_ssi("COBADEFFXXX", date(2026, 10, 5))
    old = make_ssi("DEUTDEFFXXX", date(2026, 1, 1))
    other = replace(old, party_id="P-002")

    related = gather(SSI_BREAK, todays_breaks=[], ssis=[new, other, old], changes=[])

    assert related.ssi_history == (old, new)


# The investigator agent. The model is always FakeModelClient: no real calls, no cost.

NOW = datetime(2026, 10, 6, 10, 0, tzinfo=UTC)
PRICES = parse_price_list(
    """
version: "test"
currency: "USD"
models:
  claude-opus-5-5: {input: "4.00", output: "20.00", cache_read: "0.20", cache_write: "5.00"}
"""
)
PROMPT = Prompt(name="investigator", version="v1", text="Investigate the break.")
OTHER_BREAK = make_break("B-2", trade=make_trade("T-2"))
RELATED = gather(SSI_BREAK, todays_breaks=[OTHER_BREAK], ssis=[], changes=[CHANGE])


def answer(**overrides: Any) -> str:
    data: dict[str, Any] = {
        "pattern": "STATIC_DATA_CHANGE",
        "cited_change_ids": ["C-1"],
        "cited_break_ids": [],
        "explanation": "C-1 moved the BIC to COBADEFFXXX; their custodian still has DEUTDEFFXXX.",
    }
    return json.dumps(data | overrides)


def context(client: FakeModelClient) -> AgentContext:
    return AgentContext(client=client, ledger=InMemoryLedger(), prices=PRICES, clock=lambda: NOW)


def test_done_when_the_investigation_links_the_break_to_the_change() -> None:
    client = FakeModelClient(reply(answer()))

    result = investigate(SSI_BREAK, RELATED, prompt=PROMPT, context=context(client))

    assert result.output.pattern == Pattern.STATIC_DATA_CHANGE
    assert result.output.cited_change_ids == ("C-1",)
    assert result.output.linked_change_ids == ("C-1",)
    assert result.prompt_version == "v1"


def test_the_model_is_shown_the_records_and_which_change_is_linked() -> None:
    client = FakeModelClient(reply(answer()))

    investigate(SSI_BREAK, RELATED, prompt=PROMPT, context=context(client))

    request = client.requests[0]
    shown = json.loads(request.messages[0].text)
    assert shown["recent_changes"][0]["change_id"] == "C-1"
    assert shown["recent_changes"][0]["linked"] is True
    assert [b["break_id"] for b in shown["other_breaks_today"]] == ["B-2"]
    assert request.max_tokens == 16000


def test_a_cited_change_it_was_not_shown_gets_a_re_ask() -> None:
    client = FakeModelClient(reply(answer(cited_change_ids=["C-99"])), reply(answer()))

    result = investigate(SSI_BREAK, RELATED, prompt=PROMPT, context=context(client))

    assert "C-99" in client.requests[1].messages[-1].text
    assert result.output.cited_change_ids == ("C-1",)


def test_a_cited_break_it_was_not_shown_is_rejected() -> None:
    data = json.loads(answer(pattern="COUNTERPARTY_WIDE", cited_break_ids=["B-99"]))
    with pytest.raises(ValueError, match=r"breaks \['B-99'\]"):
        parse_investigation(data, RELATED)


def test_static_data_change_needs_a_linked_change() -> None:
    """The model can't blame a change that code didn't link."""
    unlinked = gather(
        SSI_BREAK, todays_breaks=[], ssis=[], changes=[replace(CHANGE, currency="USD")]
    )
    data = json.loads(answer(cited_change_ids=[]))
    with pytest.raises(ValueError, match=r"can't be STATIC_DATA_CHANGE"):
        parse_investigation(data, unlinked)


def test_static_data_change_must_cite_the_linked_change() -> None:
    data = json.loads(answer(cited_change_ids=[]))
    with pytest.raises(ValueError, match=r"must cite a linked change"):
        parse_investigation(data, RELATED)


def test_counterparty_wide_needs_a_cited_break() -> None:
    data = json.loads(answer(pattern="COUNTERPARTY_WIDE", cited_change_ids=[]))
    with pytest.raises(ValueError, match=r"at least one of the other breaks"):
        parse_investigation(data, RELATED)


def test_this_trade_only_is_rejected_when_a_change_is_linked() -> None:
    data = json.loads(answer(pattern="THIS_TRADE_ONLY", cited_change_ids=[]))
    with pytest.raises(ValueError, match=r"isn't THIS_TRADE_ONLY"):
        parse_investigation(data, RELATED)


def test_unclear_is_always_allowed() -> None:
    data = json.loads(answer(pattern="UNCLEAR", cited_change_ids=[]))
    assert parse_investigation(data, RELATED).pattern == Pattern.UNCLEAR


def test_an_unknown_pattern_is_rejected() -> None:
    with pytest.raises(ValueError, match=r"pattern must be one of"):
        parse_investigation(json.loads(answer(pattern="BAD_LUCK")), RELATED)


def test_a_repeated_id_is_rejected() -> None:
    with pytest.raises(ValueError, match=r"must not repeat"):
        parse_investigation(json.loads(answer(cited_change_ids=["C-1", "C-1"])), RELATED)


def test_prompt_v1_loads_and_names_every_pattern() -> None:
    prompt = load_investigator_prompt("v1")
    for pattern in Pattern:
        assert pattern.value in prompt.text
