# Resolution drafter (SE-22)

The drafter takes a classified break and proposes what to do about it: one action from a
fixed set, a rationale for the operator, and, when the counterparty needs to act, an email
to send them. It lives in
[`src/settlement/agents/drafter.py`](../../src/settlement/agents/drafter.py).

**It proposes. It never applies.** Its output is a `Resolution` with status `PROPOSED` and
`proposed_by="drafter/v1"`. SE-14's maker-checker means someone other than the proposer must
approve it, and SE-27 pauses the graph until a person does. A test checks that the drafter
doesn't import `domain.controls` or `storage`, so it has no way to act on its own proposal.

## Two rules

**The action fits the cause.** [`domain/resolution_policy.py`](../../src/settlement/domain/resolution_policy.py)
lists which actions each root cause allows. ESCALATE is always allowed. Anything else is
rejected, so the drafter can't suggest cancelling and rebooking a trade over a date mismatch.

**The model never types a fact.** It writes templates such as
`We booked {quantity.ours} shares; your statement shows {quantity.theirs}.` and code fills in
the values from the break. The answer is rejected if it:

- uses a placeholder for a field the break doesn't have, such as `{price.ours}` on a quantity break
- has any digit outside a placeholder, such as `900` typed directly
- has a broken placeholder

A rejected answer gets one re-ask saying exactly what was wrong, then `InvalidAgentOutput`.
So every number, identifier and date in a proposal comes from the break: "unsupported
claims fail" is a rule code checks, not one a reviewer has to spot.

Placeholders available on every break: `{field.ours}` and `{field.theirs}` for each evidence
field, plus `{trade_id}`, `{isin}` and `{intended_settlement_date}`.

## Where the email goes

`Resolution` has no field for it, so the drafted query stays on the `Proposal`. SE-23's state
holds it next to the proposal.

## Later tickets

- SE-21: the investigator's findings become an extra input, once its output shape is agreed in SE-23.
- SE-25: the supervisor can route an ESCALATE proposal straight to a person.
- SE-27 and SE-28: the approval gate and four-eyes resume act on the `Resolution`.
- SE-29: rejected and amended proposals feed the resolution acceptance metric.
