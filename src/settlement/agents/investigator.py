"""SE-21 investigator: a break and its related records in, the likely cause in context out.

Code has already found the facts in domain/investigation.py, including which recent change
caused the break. The model weighs them and explains. Two rules keep it honest:
- grounded: every id it cites must be one it was shown
- no new causes: it can blame a static data change only if code linked that change
"""

import json
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Any

from settlement.agents.prompts import Prompt, load_prompt
from settlement.agents.runner import AgentContext, AgentResult, AgentSpec, run_agent
from settlement.domain.errors import InvalidModel
from settlement.domain.investigation import RelatedRecords
from settlement.domain.models import Break, require_text, require_type

INVESTIGATOR = "investigator"
PROMPTS = Path("prompts")


class Pattern(StrEnum):
    STATIC_DATA_CHANGE = "STATIC_DATA_CHANGE"
    COUNTERPARTY_WIDE = "COUNTERPARTY_WIDE"
    THIS_TRADE_ONLY = "THIS_TRADE_ONLY"
    UNCLEAR = "UNCLEAR"


SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "pattern": {"type": "string", "enum": [p.value for p in Pattern]},
        "cited_change_ids": {"type": "array", "items": {"type": "string"}},
        "cited_break_ids": {"type": "array", "items": {"type": "string"}},
        "explanation": {"type": "string"},
    },
    "required": ["pattern", "cited_change_ids", "cited_break_ids", "explanation"],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class Investigation:
    """The investigator's answer for one break."""

    pattern: Pattern
    cited_change_ids: tuple[str, ...]
    cited_break_ids: tuple[str, ...]
    # Code's finding, copied from RelatedRecords: the link never depends on the model.
    linked_change_ids: tuple[str, ...]
    explanation: str

    def __post_init__(self) -> None:
        require_type("pattern", self.pattern, Pattern)
        for name in ("cited_change_ids", "cited_break_ids", "linked_change_ids"):
            if not isinstance(getattr(self, name), tuple):
                raise InvalidModel(f"{name} must be a tuple.")
        require_text("explanation", self.explanation)


def load_investigator_prompt(version: str, root: Path = PROMPTS) -> Prompt:
    return load_prompt(root, INVESTIGATOR, version)


def describe_investigation(brk: Break, related: RelatedRecords) -> str:
    """The break and its related records as the model sees them, as JSON."""
    linked = {change.change_id for change in related.linked_changes}
    data = {
        "break": {
            "break_id": brk.break_id,
            "break_type": brk.break_type.value,
            "evidence": [
                {"field": item.field, "ours": item.ours, "theirs": item.theirs}
                for item in brk.evidence
            ],
            "intended_settlement_date": brk.intended_settlement_date.isoformat(),
        },
        "other_breaks_today": [
            {
                "break_id": other.break_id,
                "break_type": other.break_type.value,
                "evidence_fields": [item.field for item in other.evidence],
            }
            for other in related.other_breaks
        ],
        "ssi_history": [
            {
                "valid_from": ssi.valid_from.isoformat(),
                "custodian_bic": ssi.custodian_bic,
                "safekeeping_account": ssi.safekeeping_account,
                "cash_account": ssi.cash_account,
            }
            for ssi in related.ssi_history
        ],
        "recent_changes": [
            {
                "change_id": change.change_id,
                "field": change.field,
                "old_value": change.old_value,
                "new_value": change.new_value,
                "changed_at": change.changed_at.isoformat(),
                "changed_by": change.changed_by,
                "linked": change.change_id in linked,
            }
            for change in related.recent_changes
        ],
    }
    return json.dumps(data, indent=2)


def parse_investigation(data: dict[str, Any], related: RelatedRecords) -> Investigation:
    """The model's JSON as an Investigation. A ValueError's message goes back to the model
    in the re-ask, so each one says exactly what was wrong."""
    raw_pattern = data.get("pattern")
    allowed = [p.value for p in Pattern]
    if raw_pattern not in allowed:
        raise ValueError(f"pattern must be one of {allowed}, got {raw_pattern!r}")
    pattern = Pattern(raw_pattern)

    cited_changes = _ids(data, "cited_change_ids")
    cited_breaks = _ids(data, "cited_break_ids")
    shown_changes = {change.change_id for change in related.recent_changes}
    shown_breaks = {other.break_id for other in related.other_breaks}
    linked = [change.change_id for change in related.linked_changes]

    unknown = sorted(set(cited_changes) - shown_changes)
    if unknown:
        raise ValueError(f"you cited changes {unknown}, which you were not shown")
    unknown = sorted(set(cited_breaks) - shown_breaks)
    if unknown:
        raise ValueError(f"you cited breaks {unknown}, which you were not shown")

    if pattern is Pattern.STATIC_DATA_CHANGE and not set(linked) & set(cited_changes):
        raise ValueError(
            f"STATIC_DATA_CHANGE must cite a linked change, one of {linked}"
            if linked
            else "no change is linked to this break, so it can't be STATIC_DATA_CHANGE"
        )
    if pattern is Pattern.COUNTERPARTY_WIDE and not cited_breaks:
        raise ValueError("COUNTERPARTY_WIDE must cite at least one of the other breaks")
    if pattern is Pattern.THIS_TRADE_ONLY and linked:
        raise ValueError(f"change {linked} is linked to this break, so it isn't THIS_TRADE_ONLY")

    explanation = data.get("explanation")
    if not isinstance(explanation, str):
        raise ValueError("explanation must be a string")

    return Investigation(
        pattern=pattern,
        cited_change_ids=tuple(cited_changes),
        cited_break_ids=tuple(cited_breaks),
        linked_change_ids=tuple(linked),
        explanation=explanation,
    )


def _ids(data: dict[str, Any], key: str) -> list[str]:
    value = data.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{key} must be a list of ids")
    if len(set(value)) != len(value):
        raise ValueError(f"{key} must not repeat an id")
    return value


def investigator_spec(related: RelatedRecords, prompt: Prompt) -> AgentSpec[Investigation]:
    """A spec for this one break: the checks need its related records, so parse holds them."""
    return AgentSpec(
        name=INVESTIGATOR,
        prompt=prompt,
        schema=SCHEMA,
        parse=partial(parse_investigation, related=related),
        effort="medium",  # weighing several records is more judgment than classifying
        max_tokens=16000,  # thinking is always on and counts towards this; 8000 can cut it off
    )


def investigate(
    brk: Break, related: RelatedRecords, *, prompt: Prompt, context: AgentContext
) -> AgentResult[Investigation]:
    return run_agent(
        investigator_spec(related, prompt),
        describe_investigation(brk, related),
        subject=brk.break_id,
        context=context,
    )
