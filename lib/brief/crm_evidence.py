"""Role instructions for the first isolated CRM verification, scoped to the enrolled PR."""

from __future__ import annotations


def isolated_evidence(repo: object, pr: object, role: str) -> list[str]:
    if repo != "aut0-code/aut0-crm" or str(pr) != "414":
        return []
    task = {
        "builder": "In your handoff, separate your own local checks from the hosted run. If publication comes "
                   "after handoff, mark hosted proof pending.",
        "reviewer": "First derive your own expected behavior. Challenge the approver and ordinary-member split "
                    "against the independent GET after reload and both viewport results. Check regression and "
                    "teardown separately even if the settings journey failed.",
    }[role]
    return [
        "## Isolated CRM evidence\n\n" + task + " Look for Settings and independent regression in "
        "https://github.com/aut0-code/aut0-crm/pull/414/checks on the exact PR head. Cite the run and "
        "revision if available. Missing, skipped, stale or incomplete evidence proves nothing. "
        "Do not launch another run, wait for post-review QA, release the hold or infer a QA verdict."
    ]
