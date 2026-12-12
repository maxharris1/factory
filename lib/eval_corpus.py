"""Score offline classifier predictions against a labeled escaped-defect corpus."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

LABELS = frozenset({"positive", "negative"})
SOURCES = frozenset({"revert", "main-fix", "regression-fix", "overruled-hold", "clean-shipped"})
RATIOS = ("recall", "precision", "f1", "fp_rate")


class EvalCorpusError(Exception):
    pass


@dataclass(frozen=True)
class Score:
    tp: int
    fp: int
    tn: int
    fn: int
    recall: float | None
    precision: float | None
    f1: float | None
    fp_rate: float | None
    missing: tuple[str, ...]
    extra: tuple[str, ...]

    @property
    def total(self) -> int:
        return self.tp + self.fp + self.tn + self.fn


def read_jsonl(path: Path, kind: Literal["corpus", "predictions"]) -> dict[str, dict]:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise EvalCorpusError(f"{path}: {exc}") from exc
    lines = data.split(b"\n")
    while lines and not lines[-1].strip():
        lines.pop()
    records: dict[str, dict] = {}
    for number, line in enumerate(lines, start=1):
        try:
            record = _record(line, kind, records)
        except ValueError as exc:
            raise EvalCorpusError(f"{path}:{number}: {exc}") from None
        records[record["id"]] = record
    return records


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


def _record(raw: bytes, kind: str, seen: dict[str, dict]) -> dict:
    try:
        line = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"not UTF-8: {exc.reason} at byte {exc.start}") from None
    try:
        record = json.loads(line, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(f"bad JSON: {exc.msg}") from None
    except ValueError as exc:
        raise ValueError(f"bad JSON: {exc}") from None
    except RecursionError:
        raise ValueError("bad JSON: nested too deeply") from None
    if not isinstance(record, dict):
        raise ValueError("not a JSON object")
    if not isinstance(record.get("id"), str):
        raise ValueError("missing or non-string id")
    if not _encodable(record["id"]):
        raise ValueError("id is not valid Unicode")
    if record["id"] in seen:
        raise ValueError(f"duplicate id {record['id']!r}")
    if kind == "predictions":
        if not isinstance(record.get("flagged"), bool):
            raise ValueError("flagged must be true or false")
    elif not _member(record.get("label"), LABELS):
        raise ValueError(f"label must be one of {', '.join(sorted(LABELS))}")
    elif not _member(record.get("source"), SOURCES):
        raise ValueError(f"source must be one of {', '.join(sorted(SOURCES))}")
    return record


def _encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _member(value: object, allowed: frozenset[str]) -> bool:
    return isinstance(value, str) and value in allowed


def score(corpus: dict[str, dict], predictions: dict[str, dict]) -> Score:
    tp = fp = tn = fn = 0
    for id_, record in corpus.items():
        flagged = predictions.get(id_, {}).get("flagged", False)
        positive = record["label"] == "positive"
        if positive and flagged:
            tp += 1
        elif positive:
            fn += 1
        elif flagged:
            fp += 1
        else:
            tn += 1
    recall = _ratio(tp, tp + fn)
    precision = _ratio(tp, tp + fp)
    f1 = None
    if recall is not None and precision is not None and recall + precision > 0:
        f1 = 2 * recall * precision / (recall + precision)
    return Score(
        tp=tp,
        fp=fp,
        tn=tn,
        fn=fn,
        recall=_round(recall),
        precision=_round(precision),
        f1=_round(f1),
        fp_rate=_round(_ratio(fp, fp + tn)),
        missing=tuple(sorted(corpus.keys() - predictions.keys())),
        extra=tuple(sorted(predictions.keys() - corpus.keys())),
    )


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def check(result: Score, min_recall: float | None, max_fp_rate: float | None) -> list[str]:
    failures = []
    if min_recall is not None and (result.recall is None or result.recall < min_recall):
        failures.append(f"recall {_text(result.recall)} is below --min-recall {min_recall}")
    if max_fp_rate is not None and (result.fp_rate is None or result.fp_rate > max_fp_rate):
        failures.append(f"fp_rate {_text(result.fp_rate)} is above --max-fp-rate {max_fp_rate}")
    return failures


def render_score(result: Score) -> str:
    lines = [f"{name}: {getattr(result, name)}" for name in ("total", "tp", "fp", "tn", "fn")]
    lines += [f"{name}: {_text(getattr(result, name))}" for name in RATIOS]
    lines.append(f"missing: {', '.join(result.missing) or 'none'}")
    lines.append(f"extra: {', '.join(result.extra) or 'none'}")
    return "\n".join(lines) + "\n"


def render_score_json(
    result: Score, min_recall: float | None, max_fp_rate: float | None, passed: bool
) -> str:
    payload = {
        "total": result.total,
        "tp": result.tp,
        "fp": result.fp,
        "tn": result.tn,
        "fn": result.fn,
        **{name: getattr(result, name) for name in RATIOS},
        "missing": list(result.missing),
        "extra": list(result.extra),
        "thresholds": {"min_recall": min_recall, "max_fp_rate": max_fp_rate},
        "passed": passed,
    }
    return json.dumps(payload, sort_keys=True) + "\n"


def _text(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4f}"
