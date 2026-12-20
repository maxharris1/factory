import argparse
import hashlib
import json
import math
import re
import sys
from datetime import datetime
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.project_identity import ProjectIdentityError, normalize_repo, project_id
from lib.qa_trial_readiness import _PRIVATE_PATH, _UNGROUPED_HEX
from lib.redact import redact

_EXPORT_FIELDS = {"provenance", "parent_number", "issues", "initiative", "artifacts", "followups", "combined_acceptance"}
_PROVENANCE = {"schema_version", "source_kind", "project_id", "repo", "exported_at"}
_FORBIDDEN = {
    "prompt", "raw_prompt", "system_prompt", "user_prompt", "messages", "transcript",
    "author", "login", "email", "user", "assignee", "assignees", "committer", "actor", "display_name",
}
_SECRET_FIELD = re.compile(
    r"(?:^|[-_])(?:token|secret|passw(?:or)?d|pwd|api[-_]?key|auth(?:orization)?|cookie|credentials?)$", re.I
)
_UTC = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", re.ASCII)
_INPUT_HASH = re.compile(r"(?<![\w+-])[0-9a-f]{40}(?:[0-9a-f]{24})?(?![\w+-])")


class Refused(Exception):
    pass


def _unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise Refused("duplicate-field")
    return record


def _finite(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise Refused("invalid-export")
    return number


def _entries(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key, child
            yield from _entries(child)
    elif isinstance(value, list):
        for child in value:
            yield "", child
            yield from _entries(child)


def _check_timestamp(value) -> datetime:
    if not isinstance(value, str) or not _UTC.fullmatch(value):
        raise Refused("invalid-timestamp")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise Refused("invalid-timestamp") from None


def _validate_export_shape(export):
    if not isinstance(export, dict) or export.keys() - _EXPORT_FIELDS:
        raise Refused("invalid-export")
    parent, issues, source = export.get("parent_number"), export.get("issues"), export.get("provenance")
    if type(parent) is not int or parent <= 0:
        raise Refused("invalid-export")
    if not isinstance(issues, list) or not all(isinstance(issue, dict) for issue in issues):
        raise Refused("invalid-export")
    if not isinstance(source, dict) or source.keys() != _PROVENANCE:
        raise Refused("invalid-export")
    if type(source["schema_version"]) is not int or source["schema_version"] != 1:
        raise Refused("schema-version")
    if source["source_kind"] not in ("synthetic-fixture", "redacted-tracker-export"):
        raise Refused("invalid-export")
    try:
        return project_id(source["project_id"]), normalize_repo(source["repo"])
    except ProjectIdentityError:
        raise Refused("invalid-export") from None


def _check_project(export, expected, repo):
    try:
        for key, value in _entries(export):
            if key == "project_id" and value != expected:
                raise Refused("project-mismatch")
            if key == "repo" and normalize_repo(value) != repo:
                raise Refused("project-mismatch")
    except ProjectIdentityError:
        raise Refused("project-mismatch") from None


def _unsafe(text: str) -> bool:
    return bool(_PRIVATE_PATH.search(text) or _UNGROUPED_HEX.search(text)) or redact(text) != text


def _check_input(export):
    for key, value in _entries(export):
        if key.casefold() in _FORBIDDEN:
            raise Refused("forbidden-field")
        if _SECRET_FIELD.search(key):
            raise Refused("unsafe-input")
        for item in (key, value):
            if isinstance(item, str) and _unsafe(_INPUT_HASH.sub("hash0000", item)):
                raise Refused("unsafe-input")


def load_export(text: str, *, project: str | None = None) -> dict:
    try:
        export = json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_finite, parse_float=_finite)
        expected, repo = _validate_export_shape(export)
        for key, value in _entries(export):
            if key.endswith("_at"):
                _check_timestamp(value)
        if project is not None and project != expected:
            raise Refused("project-mismatch")
        _check_project(export, expected, repo)
        _check_input(export)
    except (ValueError, RecursionError):
        raise Refused("invalid-export") from None
    return export


def input_digest(export: dict) -> str:
    canonical = json.dumps(export, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode()).digest().hex(":", 8)


def apply_as_of(export: dict, as_of: str) -> tuple[dict, int]:
    cutoff = _check_timestamp(as_of)
    if cutoff > datetime.fromisoformat(export["provenance"]["exported_at"]):
        raise Refused("as-of-after-export")
    excluded = 0

    def later(record, key):
        return key in record and datetime.fromisoformat(record[key]) > cutoff

    def visit(value):
        nonlocal excluded
        if isinstance(value, list):
            kept = []
            for item in value:
                if isinstance(item, dict) and (later(item, "created_at") or later(item, "observed_at")):
                    excluded += 1
                else:
                    kept.append(visit(item))
            return kept
        if isinstance(value, dict):
            record = {key: visit(child) for key, child in value.items()}
            if later(value, "closed_at"):
                record.update(state="open", reason=None, closed_at=None)
                excluded += 1
            if later(value, "merged_at"):
                record["merged_at"] = None
                excluded += 1
            return record
        return value

    return visit(export), excluded


def build_report(export: dict, as_of: str | None = None) -> dict:
    if as_of is None:
        as_of = export["provenance"]["exported_at"]
    digest = input_digest(export)
    filtered, excluded = apply_as_of(export, as_of)
    provenance = {
        **filtered["provenance"],
        "as_of": as_of,
        "as_of_excluded": excluded,
        "input_digest": digest,
        "mode": "offline-read-only",
    }
    return {"provenance": provenance}


def check_output(text: str) -> None:
    if _unsafe(text):
        raise Refused("unsafe-output")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a frozen parent verification export offline.")
    parser.add_argument("--export", type=Path, required=True, help="redacted v1 project export JSON")
    parser.add_argument("--project", required=True, help="expected project ID")
    parser.add_argument("--as-of", help="inclusive UTC cutoff (defaults to exported_at)")
    parser.add_argument("--digest", help="expected colon-grouped input digest")
    args = parser.parse_args(argv)
    try:
        try:
            text = args.export.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise Refused("unreadable") from None
        export = load_export(text, project=args.project)
        result = build_report(export, as_of=args.as_of)
        if args.digest is not None and args.digest != result["provenance"]["input_digest"]:
            raise Refused("digest-mismatch")
        out = json.dumps(result, sort_keys=True, indent=2, allow_nan=False)
        check_output(out)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
