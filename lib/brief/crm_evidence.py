"""Role instructions for the first isolated CRM verification, scoped to the enrolled PR."""

from __future__ import annotations


def isolated_evidence(repo: object, pr: object, role: str) -> list[str]:
    if repo != "aut0-code/aut0-crm" or str(pr) != "414":
        return []
    task = {
        "builder": "In your handoff, separate your own local checks from the hosted run. Never claim hosted proof "
                   "without that verdict. If no trusted run is published before handoff, or you cannot run the "
                   "verifier, mark hosted proof pending. The reviewer collects a separate bundle.",
        "reviewer": "First derive your own expected behavior. Challenge the approver and ordinary-member split "
                    "against the independent GET after reload and both viewport results. Collect the bundle from "
                    "GitHub yourself with read-only calls, and never credit one the candidate or builder supplied. "
                    "Check regression and cleanup even if the settings scenario failed.",
    }[role]
    return [
        "## Isolated CRM evidence\n\nThe candidate controls its own caller workflow, so a check name, green status "
        "or job summary alone proves nothing. Credit hosted evidence only when "
        "`python -m lib.isolated_proof <bundle.json>`, run from the deployed Factory checkout, prints "
        "`provenance=trusted` and `credit=yes`, and the bundle's `pr.headRefOid` is the exact PR head. The bundle "
        "holds GitHub's own `pr`, `run`, `jobs`, `execution`, `callers`, `workflow` and `log` records, as that "
        "module's docstring describes. " + task + " Report scenario, regression and cleanup separately, each as "
        "passed, failed or unverified. Cite the run ID and revision if available. Unverified provenance or "
        "missing, skipped, stale or incomplete evidence credits nothing. "
        "Do not launch another run, wait for post-review QA, release the hold or infer a QA verdict."
    ]
