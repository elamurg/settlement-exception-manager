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
rejected, so the drafter can't suggest cancelling a trade over a missing confirmation.

Below a classifier confidence of 0.6 (`ESCALATE_BELOW`), ESCALATE is the *only* action
allowed. If the classifier isn't sure what's wrong, the drafter can't be sure of the fix, and
that's a code rule, not a line in the prompt. SE-25's supervisor uses the same constant.

| Root cause | Allowed (besides ESCALATE) |
|---|---|
| SSI_MISMATCH | AMEND_SSI, REINSTRUCT, CHASE_COUNTERPARTY |
| STATIC_DATA | AMEND_SSI |
| QUANTITY_BREAK, PRICE_BREAK, DATE_MISMATCH | nothing yet: see "Whose side is wrong" below |
| MISSING_CONFIRMATION | CHASE_COUNTERPARTY |
| UNMATCHED_INSTRUCTION | REINSTRUCT, CHASE_COUNTERPARTY |
| DUPLICATE_BOOKING | CANCEL: the extra booking goes, nothing is rebooked |
| FUNDING_SHORTFALL | nothing: a person decides |
| CORPORATE_ACTION | CANCEL_AND_REBOOK |

**Whose side is wrong.** For a quantity, price or date break, the right fix depends on which
side made the mistake. If theirs is wrong, we chase them. If our instruction is wrong, we
reinstruct. If our booking is wrong, we cancel and rebook. A `Break` only says that the two
sides differ, not which one is wrong, and nothing in the system can tell yet. So for these
three causes ESCALATE is the only action allowed, however sure the classifier is. Otherwise
the drafter could propose rebooking a correct trade over a mistake on the counterparty's
side. When SE-21's investigator can say whose side is wrong, the policy takes that as an
input and the other actions come back.

**Code writes the facts; the model writes the words around them.** For every field the
proposal cites, code puts a line above the rationale and above the email, taken straight
from the break:

```
quantity: ours 1000, theirs 900      (in the rationale, for our operator)
quantity: ours 1000, yours 900       (in the email to the counterparty)
```

The model never writes either side's value, so it can't credit our quantity to them or
theirs to us. Every number would still be real, but the sentence would say the opposite of
the evidence. The model writes only what the difference means and what to do about it, and
it can name the trade with `{trade_id}`, `{isin}` and `{intended_settlement_date}`, which code
fills in. The answer is rejected if it:

- writes a side's value as a placeholder, such as `{quantity.ours}`
- uses a placeholder the break doesn't have
- has any digit outside a placeholder, such as `900` typed directly
- has a broken placeholder

A rejected answer gets one re-ask saying exactly what was wrong, then `InvalidAgentOutput`.
So every fact containing a digit (quantities, prices, amounts, dates, trade ids, ISINs) comes
from the break, next to the side it belongs to: for those, "unsupported claims fail" is a
rule code checks, not one a reviewer has to spot.

**Not covered yet: claims with no digits.** A made-up BIC like `DEUTDEFF`, a counterparty
name, or a sentence like "your quantity is too low" passes every check. For an SSI break a
BIC is exactly what the email would mention. Until there's a check for those, the approver
has to read the model's words against the facts above them.

## One id per proposal

`to_resolution(brk, result, resolution_id=...)` takes the id from the caller. A break can be
drafted again after a rejection, so an id built from the break (`R-<break_id>`) would give two
proposals the same name. SE-24's node makes a fresh id each time; `break_id` ties them all to
the break.

## Where the email goes

`Resolution` has no field for it, so the drafted query stays on the `Proposal`. SE-23's state
holds it next to the proposal.

## Later tickets

- SE-21: the investigator's findings become an extra input, once its output shape is agreed in SE-23.
- SE-25: the supervisor can route an ESCALATE proposal straight to a person.
- SE-27 and SE-28: the approval gate and four-eyes resume act on the `Resolution`.
- SE-29: rejected and amended proposals feed the resolution acceptance metric.
