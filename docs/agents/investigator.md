# Investigator (SE-21)

Before deciding what to do about a break, an operator looks around it: has this
counterparty broken anything else today? Did anyone change their settlement instructions
recently? The investigator does the same, then explains the likely cause in context.

It has two halves, and the split is the point:

| Half | File | Model? |
|---|---|---|
| Find the related records and link a change to the break | [`domain/investigation.py`](../../src/settlement/domain/investigation.py) | No |
| Weigh them and explain the cause | [`agents/investigator.py`](../../src/settlement/agents/investigator.py) | Yes |

Finding records and deciding "this change caused this break" are facts, so code does
them. The model only explains what code found.

## The related records

`gather(brk, todays_breaks=..., ssis=..., changes=...)` returns `RelatedRecords`:

- `other_breaks`: the counterparty's other breaks raised the same day (compared in UTC).
- `ssi_history`: every SSI we've held for the counterparty in this currency, oldest first.
- `recent_changes`: `StaticDataChange`s to those SSIs in the last 5 days, newest first.
- `linked_changes`: the recent changes that caused the break.

"Today" and "recent" are measured from the break's `raised_at`, not the clock, so
investigating an old break again gives the same answer.

## The link

A change is linked to a break when it **put on file the value the break disagrees about**:
same counterparty and currency, the same SSI field as the evidence
(`counterparty_bic` → `custodian_bic`, `counterparty_account` → `safekeeping_account`),
the change's `new_value` equals our side of the evidence, and it was made before the break
was raised.

Example: on Monday someone moves a counterparty's BIC from `DEUTDEFFXXX` to `COBADEFFXXX`.
On Tuesday we instruct `COBADEFFXXX`, their custodian still has `DEUTDEFFXXX`, and the
trade breaks. The break is linked to Monday's change. That's the ticket's Done-when:
`test_an_ssi_break_is_linked_to_the_recent_change_that_caused_it`.

## The agent

The model sees the break and its related records as JSON, with each change marked
`linked: true/false`, and answers with one `Pattern`:

| Pattern | Rule, checked in code |
|---|---|
| `STATIC_DATA_CHANGE` | must cite at least one **linked** change |
| `COUNTERPARTY_WIDE` | must cite at least one of the other breaks |
| `THIS_TRADE_ONLY` | rejected when any change is linked |
| `UNCLEAR` | always allowed |

Every id it cites must be one it was shown. A broken rule gets one re-ask naming the
problem, and a second miss raises `InvalidAgentOutput` (the SE-19 runner does this).

`Investigation.linked_change_ids` is copied from code, never from the model, so the link
survives even when the model answers `UNCLEAR`.

`max_tokens` is 16000: thinking is always on and counts towards the limit, so the base's
default of 8000 can cut an answer off. `effort` is `medium`.

## Known limits

- **Nothing produces `StaticDataChange`s yet.** The generator and the golden set have none,
  so the Done-when is proven by unit tests, not an evaluation run. Next: have the generator
  record a change for some SSI breaks and add a golden case.
- **Only our changes are linked.** If the counterparty moved custodian and told nobody,
  there is no change record on our side to link; the model should answer
  `COUNTERPARTY_WIDE` or `UNCLEAR`.
- **The explanation is free text.** The ids it cites are checked; values it types in the
  sentence (a BIC, an account) are not. Same limit as the drafter's digit rule.
- **The counterparty comes from our side.** A break with only their statement line has no
  party id, so it gets empty related records.
- **No corporate-action notices yet.** The classifier guide expects the investigator to
  bring them; that's a follow-up.
- **Not yet run against the real API.**
