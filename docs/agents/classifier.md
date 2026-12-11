# Break classifier (SE-20)

The engine finds breaks and labels what it can see. The classifier reads each break and
names the root cause, citing the evidence it used. It lives in
[`src/settlement/agents/classifier.py`](../../src/settlement/agents/classifier.py) and runs on
the agent base from SE-19 ([agent-base.md](agent-base.md)).

## Two rules

**Constrained.** The root cause must be a `BreakType`. The schema's `enum` is built from the
enum in `domain/models.py`, so the API cannot return anything else, and the parse function
checks again. No free-text categories: a label nobody defined can't be routed, counted or
audited.

**Grounded.** Every field in `evidence_fields` must be one of the break's own evidence
fields. An answer citing anything else is rejected, the model gets one re-ask naming the
fields it may cite, and a second miss raises `InvalidAgentOutput`. A classification you
can't trace back to the data is a guess.

## What the model sees

The evidence, both sides and the settlement date, as JSON. Not the engine's `break_type`,
and not `break_id`, which contains it (`B-QUANTITY_BREAK-T-1`). Shown either, the model
would copy it and the evaluation would score the engine twice.

## Relabelling a break

`classified(brk, result, event_id=..., at=...)` returns the relabelled break **and** a
`BREAK_CLASSIFIED` audit event, the way `transition` in `domain/lifecycle.py` returns one. The
event's `before` is the engine's type and `after` is the classifier's, with the actor
`classifier/<prompt version>`. It is written even when the two agree: a confirmation is a
decision too.

`break_id` doesn't change, so a break can carry the id `B-QUANTITY_BREAK-T-1` and the type
`CORPORATE_ACTION`. That's deliberate. The id is the break's identity: resolutions
(`R-<break_id>`) and its audit history refer to it, and renaming it would cut the break off
from both. Read the type from `break_type`, never from the id.

## Scoring a prompt

```bash
python -m settlement.evaluation.runner --name classifier-v1 --classifier v1 --limit 20
```

This calls the Claude API and costs money. `--limit N` classifies only the first N records
with breaks, hand-written cases first. The report adds a section scoring the engine's labels
and the classifier's answers on the same records, plus the total cost and cost per break.

To change the prompt, copy `prompts/classifier/v1.md` to `v2.md`, edit that, and compare
the two runs.

## Known limits

- No corporate-action notices reach the classifier, so it is told to prefer
  `QUANTITY_BREAK` over `CORPORATE_ACTION` and lower its confidence. SE-21's investigator
  brings the notices.
- `effort` is `low`. Raise it only if a run shows accuracy needs it.
