"""Resolution drafter (SE-22): a classified break in, a proposed action and a counterparty
query out. It proposes. It never applies: approving is a person's job.

Code checks every answer:
- the action must be one the policy allows for the root cause and the classifier's
  confidence (domain/resolution_policy.py);
- cited evidence fields must be the break's own;
- code writes the facts: for each cited field, a line with our value and theirs, so a value
  can't be credited to the wrong side. The model writes only the words around them;
- the model's words may name the trade with {trade_id}, {isin} and
  {intended_settlement_date}, and code fills those in. Any other placeholder, or any digit
  outside one, is rejected; the runner re-asks once, then gives up.

Not covered yet: claims with no digits, such as a BIC (DEUTDEFF), a counterparty name, or
"your quantity is too low". See docs/agents/drafter.md."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from settlement.agents.classifier import Classification, describe_break
from settlement.agents.prompts import Prompt, load_prompt
from settlement.agents.runner import AgentContext, AgentResult, AgentSpec, run_agent
from settlement.domain.errors import InvalidModel
from settlement.domain.models import (
    Break,
    Resolution,
    ResolutionAction,
    require_text,
    require_type,
)
from settlement.domain.resolution_policy import ESCALATE_BELOW, allowed_actions

DRAFTER = "drafter"
PROMPTS = Path("prompts")

_PLACEHOLDER = re.compile(r"\{([a-z_]+)(?:\.(ours|theirs))?\}")
_DIGITS = re.compile(r"\S*[0-9]\S*")

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": [a.value for a in ResolutionAction]},
        "evidence_fields": {"type": "array", "items": {"type": "string"}},
        "rationale": {"type": "string"},
        "query_subject": {"type": "string"},  # empty when no query is needed
        "query_body": {"type": "string"},
    },
    "required": ["action", "evidence_fields", "rationale", "query_subject", "query_body"],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class DraftQuery:
    """An email to the counterparty, with every fact already filled in from the break."""

    subject: str
    body: str

    def __post_init__(self) -> None:
        require_text("query subject", self.subject)
        require_text("query body", self.body)


@dataclass(frozen=True, slots=True)
class Proposal:
    """The drafter's answer for one break, with placeholders already filled in."""

    action: ResolutionAction
    evidence_fields: tuple[str, ...]
    rationale: str
    query: DraftQuery | None

    def __post_init__(self) -> None:
        require_type("action", self.action, ResolutionAction)
        if not isinstance(self.evidence_fields, tuple) or not self.evidence_fields:
            raise InvalidModel("evidence_fields must be non-empty tuple.")
        for field in self.evidence_fields:
            require_text("evidence_fields", field)
        if len(set(self.evidence_fields)) != len(self.evidence_fields):
            raise InvalidModel("evidence_fields must not repeat a field.")
        require_text("rationale", self.rationale)
        if self.query is not None:
            require_type("query", self.query, DraftQuery)
        if self.action == ResolutionAction.CHASE_COUNTERPARTY and self.query is None:
            raise InvalidModel("CHASE_COUNTERPARTY needs a query to send to the counterparty")


def load_drafter_prompt(version: str, root: Path = PROMPTS) -> Prompt:
    return load_prompt(root, DRAFTER, version)


def placeholders(brk: Break) -> dict[str, str]:
    """The placeholders the model may use, and the value code will put in its place. They
    name the trade, never one side's value: those go in facts(), written by code."""
    values: dict[str, str] = {}
    if brk.ours is not None:
        values["trade_id"] = brk.ours.trade_id
        values["isin"] = str(brk.ours.isin)
    elif brk.theirs is not None:
        values["trade_id"] = brk.theirs.reference
        values["isin"] = str(brk.theirs.isin)
    values["intended_settlement_date"] = brk.intended_settlement_date.isoformat()
    return values


def facts(brk: Break, fields: tuple[str, ...], theirs: str) -> str:
    """Our value and their value for each cited field, written by code from the break, so
    neither can end up credited to the other side. 'theirs' is the word for their side:
    "theirs" for our operator, "yours" in an email to the counterparty."""
    by_field = {item.field: item for item in brk.evidence}
    return "\n".join(
        f"{field}: ours {by_field[field].ours}, {theirs} {by_field[field].theirs}"
        for field in fields
    )


def render(template: str, values: dict[str, str], where: str) -> str:
    """Fill in a template's placeholders. Raises ValueError for anything that would let a
    fact in that didn't come from the break."""

    def fill(match: re.Match[str]) -> str:
        key = match.group(0)[1:-1]  # "{trade_id}" -> "trade_id"
        if match.group(2):  # {quantity.ours}: one side's value
            raise ValueError(
                f"{where} uses {match.group(0)}; don't write either side's value: code adds "
                f"ours and theirs for every field in evidence_fields"
            )
        if key not in values:
            raise ValueError(
                f"{where} uses {match.group(0)}, which this break doesn't have; "
                f"use only {sorted('{' + k + '}' for k in values)}"
            )
        return values[key]

    rest = _PLACEHOLDER.sub("", template)
    if "{" in rest or "}" in rest:
        raise ValueError(f"{where} has a malformed placeholder; write one such as {{trade_id}}")
    found = _DIGITS.findall(rest)
    if found:
        raise ValueError(
            f"{where} states {found} directly; write every number, identifier and date "
            f"as a placeholder so it comes from the break"
        )
    return _PLACEHOLDER.sub(fill, template)


def parse_proposal(data: dict[str, Any], brk: Break, classification: Classification) -> Proposal:
    """The model's JSON as a Proposal. A ValueError's message goes back to the model in the
    re-ask, so each one says exactly what was wrong."""
    raw_action = data.get("action")
    if raw_action not in [a.value for a in ResolutionAction]:
        raise ValueError(f"action must be one of the fixed actions, got {raw_action!r}")
    action = ResolutionAction(raw_action)
    root_cause, confidence = classification.root_cause, classification.confidence
    allowed = allowed_actions(root_cause, confidence)
    if action not in allowed:
        if confidence < ESCALATE_BELOW:
            raise ValueError(
                f"the classification's confidence {confidence} is below {ESCALATE_BELOW}, "
                f"so only ESCALATE is allowed"
            )
        raise ValueError(
            f"{action.value} is not allowed for a {root_cause.value} break; "
            f"choose from {sorted(a.value for a in allowed)}"
        )

    fields = data.get("evidence_fields")
    if not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
        raise ValueError("evidence_fields must be a list of field names")
    available = {item.field for item in brk.evidence}
    ungrounded = sorted(set(fields) - available)
    if ungrounded:
        raise ValueError(
            f"you cited {ungrounded}, which this break's evidence does not contain; "
            f"cite only from {sorted(available)}"
        )

    texts = {key: data.get(key) for key in ("rationale", "query_subject", "query_body")}
    for key, text in texts.items():
        if not isinstance(text, str):
            raise ValueError(f"{key} must be a string")
    rationale, subject, body = (str(texts[k]) for k in texts)
    if bool(subject.strip()) != bool(body.strip()):
        raise ValueError("query_subject and query_body must both be filled in, or both be empty")

    values = placeholders(brk)
    cited = tuple(fields)
    query = None
    if subject.strip():
        query = DraftQuery(
            subject=render(subject, values, "query_subject"),
            body=facts(brk, cited, "yours") + "\n\n" + render(body, values, "query_body"),
        )
    # Proposal checks the rest (an empty field list, CHASE_COUNTERPARTY with no query) and
    # raises InvalidModel, which the runner also treats as a broken answer.
    return Proposal(
        action=action,
        evidence_fields=cited,
        rationale=facts(brk, cited, "theirs") + "\n\n" + render(rationale, values, "rationale"),
        query=query,
    )


def describe_for_drafter(brk: Break, classification: Classification) -> str:
    """What the drafter sees: the break (as the classifier saw it), the classifier's answer,
    and the placeholders it may use"""
    data = {
        "break": json.loads(describe_break(brk)),
        "classification": {
            "root_cause": classification.root_cause.value,
            "confidence": str(classification.confidence),
            "explanation": classification.explanation,
        },
        "allowed_actions": sorted(
            a.value for a in allowed_actions(classification.root_cause, classification.confidence)
        ),
        "placeholders": sorted("{" + key + "}" for key in placeholders(brk)),
    }
    return json.dumps(data, indent=2)


def drafter_spec(brk: Break, classification: Classification, prompt: Prompt) -> AgentSpec[Proposal]:
    """A spec for this one break: the checks need the break and its classification."""

    def parse(data: dict[str, Any]) -> Proposal:
        return parse_proposal(data, brk, classification)

    return AgentSpec(name=DRAFTER, prompt=prompt, schema=SCHEMA, parse=parse)


def draft(
    brk: Break, classification: Classification, *, prompt: Prompt, context: AgentContext
) -> AgentResult[Proposal]:
    """Propose a resolution for one classified break. Raises an AgentError subclass if no answer
    comes back. Nothing is applied: the result is data for a person to judge."""
    return run_agent(
        drafter_spec(brk, classification, prompt),
        describe_for_drafter(brk, classification),
        subject=brk.break_id,
        context=context,
    )


def to_resolution(brk: Break, result: AgentResult[Proposal], *, resolution_id: str) -> Resolution:
    """The proposal as a Resolution waiting for a human decision. Status is always PROPOSED,
    and the proposer is the drafter, so SE-14's maker-checker makes a person approve it.

    The caller supplies resolution_id, the way classified() takes an event_id: a break can be
    drafted again after a rejection, and each proposal needs its own id for the audit trail
    and SE-29. break_id is what ties them all to the break."""
    return Resolution(
        resolution_id=resolution_id,
        break_id=brk.break_id,
        action=result.output.action,
        rationale=result.output.rationale,
        proposed_by=f"{DRAFTER}/{result.prompt_version}",
    )
