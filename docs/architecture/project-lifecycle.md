# Project lifecycle

A project owner can start from a working repository or from only a product goal. Both paths end at a verifiable pilot, and an operator still decides whether to activate it. `tests/test_project_lifecycle.py` rehearses both paths on disposable repositories, offline, and never edits `orch.yml`.

## Two starting points

| Start with | Discovery | Initialization |
| --- | --- | --- |
| Only a product goal | `orch project init --record <record.md> --manifest <manifest.yml> --state <dir>` checks the discovery record and the manifest. The repository must not be registered yet. | `orch project plan --profile <profile> --visibility private --create-owner <owner>` previews the skeleton. `orch project apply --approver <login> --digest <plan digest> --rehearse <dir>` writes it to a local directory. |
| A working repository | `orch project adopt --checkout <path> --manifest <manifest.yml> --record <record.md>` reads the checkout at its trusted ref and never writes to it. | `orch project plan --mode adopt` previews the pull request and label. `apply` lists them as operator steps and writes nothing remote. |

Both paths then run `orch project doctor`. It reports readiness, the pilot steps and whether to recommend activation. It never activates.

## Interrupted work resumes

`apply` saves what it completed. If it halts partway, for example on a tracker error, it lists the remaining steps. The next run with the same digest finishes only those steps and leaves completed files untouched. Rerunning a finished or operator-only apply prints the same result and changes no progress.

## Ready means verified at this revision

A ready claim needs two things: `doctor` recommends activation, and `doctor --checkout <path>` finds no drift.

- An unverified journey blocks it. When a manifest journey's feature file or source paths are missing at the trusted ref, `doctor --checkout` reports a `journey` finding and exits 1, even with fresh evidence. A verification rehearsal that has no negative control is not `demonstrated`, so it cannot back the claim either.
- A source change invalidates it. Evidence names the revision it tested. Once the trusted ref moves, `doctor --checkout` reports `trusted-ref` drift. A `demonstrated` receipt also covers only its own revision. To restore the claim, record new evidence at the new revision and rehearse the journey there again.

## Knowledge stays with its project

Each project's approved onboarding record is seeded under that project's own scope. The first brief for a ticket selects only that project's facts, even when two projects use the same ticket number and the ticket text matches both. It selects the same facts whether the brief asks by project id or by repository.

## Pilot checklist for existing projects

This checklist is authorized for projects already registered in `orch.yml`. It rehearses adoption without enrolling the project: it changes no registration, gate or label, and opens no pull request. Run it on the factory host from a scratch state directory.

1. `orch project adopt --checkout <checkout> --manifest <manifest.yml> --record <record.md> --state <scratch>`: confirm the reported revision is the trusted ref you expect, and answer each question it raises.
2. `orch project plan --mode adopt --state <scratch> --profile <profile> --visibility private`: read the dry run, then note the digest.
3. `orch project apply --state <scratch> --approver <login> --digest <digest> --rehearse <scratch-dir>`: confirm it lists only operator steps and exits 1. Do not carry them out.
4. `orch project doctor --state <scratch> --evidence <evidence.yml> --features-dir <feature map>`: link each readiness proof and the pilot run, and fix every remedy it prints.
5. `orch project doctor --state <scratch> --evidence <evidence.yml> --features-dir <feature map> --checkout <checkout>`: confirm it reports no drift at the revision your evidence names.

Stop here. Activation, registration changes and `qa.gate` promotion are separate operator decisions that need Max's approval. The checklist never makes them.
