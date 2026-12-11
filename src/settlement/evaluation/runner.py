"""Run the pipeline over the golden set and write a timestamped report (SE-18).

Run it with: python -m settlement.evaluation.runner --name deterministic

Add the break classifier (SE-20) with --classifier v1. That calls the Claude API and costs
money, so --limit N classifies only the first N records with breaks: a cheap sample.

Each run writes <time>-<name>-<run id>.md for people and the matching .json for comparing
runs, into reports/ (ignored by git). The run id is random, so two runs in the same second
never share files, and a report is never overwritten. The recorded baseline is a run written
to docs/evaluation/ on purpose, so it's committed: every later change is judged against it.
"""

import argparse
import json
import subprocess
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any

from settlement.agents.anthropic_client import AnthropicModelClient
from settlement.agents.classifier import load_classifier_prompt
from settlement.agents.ledger import InMemoryLedger
from settlement.agents.pricing import PRICE_LIST_V1, load_price_list
from settlement.agents.runner import AgentContext
from settlement.domain.models import Break, BreakType
from settlement.evaluation.baseline import DEFAULT_TOLERANCES
from settlement.evaluation.classification import (
    ClassifierScores,
    ClassifierSetup,
    score_classifier,
)
from settlement.evaluation.golden import GOLDEN_V1, CaseKind, load_golden_set
from settlement.evaluation.metrics import Ratio, TypeAccuracy
from settlement.evaluation.outcomes import (
    Outcomes,
    actual_from_report,
    break_key,
    combine,
    expected_for_case,
    expected_for_generated,
)
from settlement.evaluation.scoring import Scores, describe, passed, score
from settlement.generation.files import BOOK_FILE, STATEMENT_FILE, write_all
from settlement.generation.generator import GENERATOR_VERSION, generate
from settlement.reconciliation.engine import reconcile, reconcile_files
from settlement.reconciliation.tolerances import load_tolerance_set

DEFAULT_OUT = Path("reports")


@dataclass(frozen=True, slots=True)
class RunConfig:
    """What is being evaluated. Grows when the agents arrive (prompt version, model)."""

    name: str
    tolerances: Path = DEFAULT_TOLERANCES
    golden: Path = GOLDEN_V1


@dataclass(frozen=True, slots=True)
class CaseResult:
    case_id: str
    kind: CaseKind
    passed: bool
    rows: tuple[tuple[str, str, str], ...]  # (record, expected, got) for every record it names


@dataclass(frozen=True, slots=True)
class RunResult:
    config: RunConfig
    run_at: datetime
    commit: str
    golden_version: str
    tolerance_set_version: str
    trades: int
    seed: int
    generated: Scores
    cases: Scores
    overall: Scores
    case_results: tuple[CaseResult, ...]
    classification: ClassifierScores | None = None  # only when the classifier was run


def run(
    config: RunConfig,
    run_at: datetime,
    commit: str,
    classifier: ClassifierSetup | None = None,
) -> RunResult:
    """Reconcile the generated part and every hand-written case, and score them.
    With a classifier, also classify the breaks the engine found and score that too."""
    golden = load_golden_set(config.golden)
    tolerance_set = load_tolerance_set(config.tolerances)
    # Fixed, not the wall clock, so the same code always gives the same scores.
    raised_at = datetime.combine(golden.generated.trade_date, time(18, 0), tzinfo=UTC)

    data = generate(golden.generated)
    with tempfile.TemporaryDirectory() as folder:
        # Through real files, so the SE-08 parsers are part of what's measured.
        out_dir = Path(folder)
        write_all(data, out_dir)
        report = reconcile_files(
            out_dir / BOOK_FILE, out_dir / STATEMENT_FILE, config.tolerances, raised_at=raised_at
        )
    generated_expected = expected_for_generated(data)
    generated_actual = actual_from_report(report, "generated")
    generated_found = [(break_key(brk, "generated"), brk) for brk in report.breaks]

    case_expected: list[Outcomes] = []
    case_actual: list[Outcomes] = []
    case_found: list[tuple[str, Break]] = []
    case_results = []
    for case in golden.cases:
        # The engine can't read corporate-action notices yet, so they aren't passed in.
        case_report = reconcile(case.book, case.statement, tolerance_set, raised_at=raised_at)
        expected = expected_for_case(case)
        actual = actual_from_report(case_report, case.case_id)
        case_expected.append(expected)
        case_actual.append(actual)
        case_found += [(break_key(brk, case.case_id), brk) for brk in case_report.breaks]
        rows = tuple(
            (record, describe(expected, record), describe(actual, record))
            for record in sorted(expected.records)
        )
        case_results.append(CaseResult(case.case_id, case.kind, passed(expected, actual), rows))

    all_expected = combine([generated_expected, *case_expected])
    all_actual = combine([generated_actual, *case_actual])
    classification = None
    if classifier is not None:
        # Hand-written cases first: they're the hard ones, so a small --limit still covers them.
        classification = score_classifier(case_found + generated_found, all_expected, classifier)
    return RunResult(
        config=config,
        run_at=run_at,
        commit=commit,
        golden_version=golden.version,
        tolerance_set_version=tolerance_set.version,
        trades=golden.generated.trades,
        seed=golden.generated.seed,
        generated=score(generated_expected, generated_actual),
        cases=score(combine(case_expected), combine(case_actual)),
        overall=score(all_expected, all_actual),
        case_results=tuple(case_results),
        classification=classification,
    )


def current_commit() -> str:
    """The commit being measured, and whether there were uncommitted changes on top."""
    try:
        commit = _git("rev-parse", "--short", "HEAD")
        changed = _git("status", "--porcelain")
    except (OSError, subprocess.CalledProcessError):
        return "unknown (not a git checkout)"
    return f"{commit} + uncommitted changes" if changed else commit


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()


# Reports


def format_markdown(result: RunResult, run_id: str | None = None) -> str:
    config = result.config
    passed_count = sum(case.passed for case in result.case_results)
    lines = [
        f"# Evaluation run: {config.name}",
        "",
        "| Setting | Value |",
        "|---|---|",
        f"| Run at | {result.run_at:%Y-%m-%d %H:%M} UTC |",
        *([f"| Run id | `{run_id}` |"] if run_id else []),
        f"| Commit | `{result.commit}` |",
        f"| Golden set | {result.golden_version} ({config.golden}) |",
        f"| Generated part | {result.trades} trades, seed {result.seed}, "
        f"generator v{GENERATOR_VERSION} |",
        f"| Tolerance set | {result.tolerance_set_version} ({config.tolerances}) |",
        f"| Pipeline | {_pipeline(result.classification)} |",
        "| Corporate-action notices | not given to the engine: it can't read them yet |",
        "",
        "## Scores",
        "",
        "| Metric | Generated | Hand-written cases | All |",
        "|---|---|---|---|",
    ]
    for label, attribute in [
        ("Match rate", "match_rate"),
        ("False break rate", "false_break_rate"),
        ("Left for a human", "left_for_human_rate"),
    ]:
        cells = [
            _ratio(getattr(scores, attribute))
            for scores in (result.generated, result.cases, result.overall)
        ]
        lines.append(f"| {label} | {' | '.join(cells)} |")
    lines += [
        "",
        "Prioritisation and resolution acceptance: not measured yet. They need an ideal queue",
        "and resolutions, which come with later agents.",
        "",
        "## By break type (all)",
        "",
        "| Break type | Precision | Recall |",
        "|---|---|---|",
    ]
    for break_type in BreakType:
        accuracy = result.overall.by_type.get(break_type)
        if accuracy is not None:
            lines.append(
                f"| {break_type.value} | {_ratio(accuracy.precision)} | {_ratio(accuracy.recall)} |"
            )
    lines += [
        "",
        f"## Hand-written cases: {passed_count} of {len(result.case_results)} passed",
        "",
        "| Case | Kind | Right answer | Engine | |",
        "|---|---|---|---|---|",
    ]
    for case in result.case_results:
        right = "; ".join(f"{_short(record)} {want}" for record, want, _ in case.rows)
        got = "; ".join(f"{_short(record)} {have}" for record, _, have in case.rows)
        mark = "✅" if case.passed else "❌"
        lines.append(f"| `{case.case_id}` | {case.kind.value} | {right} | {got} | {mark} |")
    if result.classification is not None:
        lines += _classifier_markdown(result.classification)
    return "\n".join(lines) + "\n"


def _pipeline(classification: ClassifierScores | None) -> str:
    deterministic = "exact match → tolerance → fuzzy pass"
    if classification is None:
        return f"{deterministic} (deterministic, no agents)"
    return f"{deterministic} → classifier {classification.prompt_version}"


def _classifier_markdown(scores: ClassifierScores) -> list[str]:
    sample = f", the first {scores.limit} only" if scores.limit else ""
    per_break = scores.cost_per_break
    lines = [
        "",
        f"## Classifier: prompt {scores.prompt_version} (`{scores.prompt_fingerprint}`)",
        "",
        f"{scores.breaks} breaks on {scores.records} records{sample}. "
        f"Cost ${scores.cost:.4f}"
        + (f", ${per_break:.4f} per break." if per_break is not None else ".")
        + f" {len(scores.failed)} got no answer.",
        *(
            [
                "",
                f"**Stopped early: {scores.stopped}.** The counts above cover only the records "
                "scored before it; the cost covers every call made.",
            ]
            if scores.stopped
            else []
        ),
        "",
        "Both columns are scored on the same records: the engine's label, and the classifier's",
        "answer for the same break without that label.",
        "",
        "| Break type | Engine precision | Engine recall | Classifier precision | "
        "Classifier recall |",
        "|---|---|---|---|---|",
    ]
    for break_type in BreakType:
        engine = scores.engine.get(break_type)
        model = scores.classifier.get(break_type)
        if engine is None and model is None:
            continue
        cells = [*_accuracy_cells(engine), *_accuracy_cells(model)]
        lines.append(f"| {break_type.value} | {' | '.join(cells)} |")
    if scores.failed:
        lines += ["", "### No answer", ""]
        lines += [f"- `{f.record}` (`{f.break_id}`): {f.why}" for f in scores.failed]
    return lines


def _accuracy_cells(accuracy: TypeAccuracy | None) -> list[str]:
    if accuracy is None:
        return ["n/a", "n/a"]
    return [_ratio(accuracy.precision), _ratio(accuracy.recall)]


def to_json(result: RunResult, run_id: str | None = None) -> dict[str, Any]:
    config = result.config
    return {
        "name": config.name,
        "run_id": run_id,
        "run_at": result.run_at.isoformat(),
        "commit": result.commit,
        "golden": {"version": result.golden_version, "path": str(config.golden)},
        "generated_part": {
            "trades": result.trades,
            "seed": result.seed,
            "generator_version": GENERATOR_VERSION,
        },
        "tolerance_set": {"version": result.tolerance_set_version, "path": str(config.tolerances)},
        "scores": {
            "generated": _scores_json(result.generated),
            "cases": _scores_json(result.cases),
            "all": _scores_json(result.overall),
        },
        "cases": [
            {
                "id": case.case_id,
                "kind": case.kind.value,
                "passed": case.passed,
                "records": [
                    {"record": record, "expected": want, "got": have}
                    for record, want, have in case.rows
                ],
            }
            for case in result.case_results
        ],
        "classifier": _classifier_json(result.classification),
    }


def _classifier_json(scores: ClassifierScores | None) -> dict[str, Any] | None:
    if scores is None:
        return None
    return {
        "prompt_version": scores.prompt_version,
        "prompt_fingerprint": scores.prompt_fingerprint,
        "limit": scores.limit,
        "records": scores.records,
        "breaks": scores.breaks,
        "cost": str(scores.cost),  # a string, so the Decimal isn't rounded through a float
        "stopped": scores.stopped,
        "failed": [
            {"record": f.record, "break_id": f.break_id, "why": f.why} for f in scores.failed
        ],
        "engine": _by_type_json(scores.engine),
        "classifier": _by_type_json(scores.classifier),
    }


def write_reports(result: RunResult, out_dir: Path, run_id: str | None = None) -> tuple[Path, Path]:
    """Write the Markdown and JSON report for one run, under a name no other run shares.

    The run id (random unless given) goes in the file names and inside both files, so a pair
    can be matched up and two runs started in the same second never write the same files.
    Files are opened with "x", which fails rather than replace one that already exists: a
    report may record paid model calls, and nothing should silently overwrite it."""
    run_id = run_id or uuid.uuid4().hex[:8]
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{result.run_at:%Y-%m-%dT%H%M%SZ}-{result.config.name}-{run_id}"
    markdown, data = out_dir / f"{stem}.md", out_dir / f"{stem}.json"
    with markdown.open("x", encoding="utf-8") as file:
        file.write(format_markdown(result, run_id))
    with data.open("x", encoding="utf-8") as file:
        file.write(json.dumps(to_json(result, run_id), indent=2) + "\n")
    return markdown, data


def _scores_json(scores: Scores) -> dict[str, Any]:
    return {
        "match_rate": _ratio_json(scores.match_rate),
        "false_break_rate": _ratio_json(scores.false_break_rate),
        "left_for_human_rate": _ratio_json(scores.left_for_human_rate),
        "by_type": _by_type_json(scores.by_type),
    }


def _by_type_json(by_type: Mapping[BreakType, TypeAccuracy]) -> dict[str, Any]:
    return {
        break_type.value: {
            "precision": _ratio_json(accuracy.precision),
            "recall": _ratio_json(accuracy.recall),
        }
        for break_type, accuracy in by_type.items()
    }


def _ratio_json(ratio: Ratio) -> dict[str, Any]:
    return {"count": ratio.count, "total": ratio.total, "value": ratio.value}


def _ratio(ratio: Ratio) -> str:
    if ratio.value is None:
        return "n/a (0 / 0)"
    return f"{ratio.value:.2%} ({ratio.count} / {ratio.total})"


def _short(record: str) -> str:
    """ "stock-split/T-1" -> "T-1": inside a case's own row, the prefix is noise."""
    return record.split("/", 1)[1]


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m settlement.evaluation.runner",
        description="Run the pipeline over the golden set and write a timestamped report.",
    )
    parser.add_argument("--name", required=True, help="what is being evaluated, e.g. deterministic")
    parser.add_argument("--tolerances", type=Path, default=DEFAULT_TOLERANCES)
    parser.add_argument("--golden", type=Path, default=GOLDEN_V1)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where to write reports")
    parser.add_argument(
        "--classifier",
        metavar="VERSION",
        help="also run the break classifier with this prompt, e.g. v1 (calls the API: costs money)",
    )
    parser.add_argument(
        "--limit", type=int, help="with --classifier: classify only the first N records"
    )
    args = parser.parse_args(argv)
    if args.limit is not None and (args.classifier is None or args.limit < 1):
        parser.error("--limit needs --classifier and must be at least 1")

    config = RunConfig(name=args.name, tolerances=args.tolerances, golden=args.golden)
    classifier = None
    if args.classifier is not None:
        context = AgentContext(
            client=AnthropicModelClient(),  # reads ANTHROPIC_API_KEY from the environment
            ledger=InMemoryLedger(),
            prices=load_price_list(PRICE_LIST_V1),
            clock=lambda: datetime.now(UTC),
        )
        classifier = ClassifierSetup(
            prompt=load_classifier_prompt(args.classifier), context=context, limit=args.limit
        )
    result = run(config, run_at=datetime.now(UTC), commit=current_commit(), classifier=classifier)
    markdown, data = write_reports(result, args.out)
    passed_count = sum(case.passed for case in result.case_results)
    print(
        f"{config.name}: match rate {_ratio(result.overall.match_rate)}, "
        f"{passed_count} of {len(result.case_results)} cases passed"
    )
    if result.classification is not None:
        spent = result.classification
        print(f"classifier {spent.prompt_version}: ${spent.cost:.4f} for {spent.breaks} breaks")
    print(f"Wrote {markdown} and {data}")
    if result.classification is not None and result.classification.stopped:
        # The reports are written first, so the engine's scores and the money spent are kept;
        # then fail loudly, because something like a bad API key needs fixing.
        raise SystemExit(f"classifier stopped early: {result.classification.stopped}")


if __name__ == "__main__":
    main()
