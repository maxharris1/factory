# Knowledge store schema

`lib/knowledge_store.py` owns every `knowledge_*` table and index in the state DB (`orch.db`) and nothing else. `knowledge_schema` holds one row with the module's schema version. `knowledge_claims` holds one row per claim, with its scope flattened into columns and its source, revision, evidence and supersedes stored as JSON. `idx_knowledge_claims_scope` serves scoped reads. Version 0 means none of these objects exist.

`StateSchema.initialize()` calls `knowledge_store.upgrade()` last, on its own connection. The migrations never touch another table, row or index, and they do not use `PRAGMA user_version`.

## Locking

Each version step runs under one `BEGIN IMMEDIATE`, and its DDL and version row commit or roll back together. The runner re-reads the version after it takes the lock, so two processes that upgrade at once apply each step once. An upgrade of a DB already at the target version only reads, so poller restarts take no write lock. The poller gives its own writes a 2-second busy budget (`BOOKKEEPING_BUSY_SECONDS`). `tests/test_knowledge_store.py` checks that each step, run against 5,000 `jobs` rows while another connection keeps reading, holds the lock for under 500 ms and that the reader never pauses for 500 ms or more. In WAL mode readers never wait for the migration.

The runner refuses to start inside an open transaction. Commit or roll back first.

## Reads

`KnowledgeStore.read(query, *, registry, now=None)` authorizes the query through `_authorize_query(registry, query)` before opening SQLite, so unscoped, unknown-project, or unauthorized cross-project reads fail before any SQL runs. Default reads open the DB with `?mode=ro` (`uri=True`) under a deferred `BEGIN` snapshot, verify `schema_version == LATEST_VERSION`, and never create a missing file or take a write lock.

Rows are fetched in one `UNION ALL` of disjoint equality seeks over `idx_knowledge_claims_scope` (`project_id`, `scope_kind`, `ticket_id`), emitting only the branches the query requests and binding `project_id` to the authorized project (or `IS NULL` for global and unscoped personal claims). Foreign projects are excluded in SQL and never enter `active` or `withheld`; `resolve_claims` then applies exact `repo_key`, subsystem prefix, expiry, and supersession rules.

`state_backup.backup` copies through a read-only online backup connection (including uncheckpointed WAL frames), and `state_backup.restore` preserves all `knowledge_claims` rows, fingerprints, and supersession lineage alongside the rest of `orch.db`.

## Retrieval

`lib/knowledge_retrieval.py` keeps a separate, derived SQLite FTS5 index file outside `orch.db` (no state DB migration). `write_index(path, claims, guidance)` builds `index_meta`, `docs`, `idx_docs_scope`, and external-content `docs_fts` (over `headings` and `text`) into a sibling temporary file and swaps it into place with `os.replace`.

`retrieve(request, *, index_path, store, registry, now=None)` runs `_authorize_query(registry, request.query)` before opening either SQLite file, then opens the index with `?mode=ro` (`uri=True`) and checks `index_meta.format_version == INDEX_FORMAT_VERSION` (raising `KnowledgeIndexMissingError` without creating a missing file, or `KnowledgeIndexFormatError` on mismatch). Candidate SQL quotes word tokens into a literal FTS5 `MATCH` expression and binds the authorized `project_id`, `repo_key`, `owner_id`, and `include_global` predicates before ranking, snippeting, or counting, so an unrelated project with matching terms receives `FactPacket(facts=(), omitted=0)`.

Every candidate is cross-checked against authoritative state before scoring: claim hits must still appear in `store.read(query).active` with an unchanged `claim_fingerprint`, and guidance hits must pass `_evaluate_scope` and match `request.trusted_revisions[repo]`. Verified hits are ranked by FTS5 BM25, scope/subsystem specificity, role-weighted source and evidence kinds, freshness decay, and direct evidence (breaking ties on `doc_id`), then packed greedily into `request.budget_chars` with source links and exact `omitted` accounting over authorized current hits only.

### Rebuild and evaluation

The index is disposable. The poller reads it beside the state DB, at `orch.knowledge.sqlite` for `orch.db`. When it is missing or stale, dispatch falls back to factory.md read at the project's `factory_ref` commit. To rebuild a lost or stale index, an operator runs `python -m lib.knowledge_retrieval rebuild --db <orch.db> --index <path>`, which prints `rebuilt <path>: <n> claims, <m> guidance sections`. Dispatch never runs it. It reads every claim through `KnowledgeStore.all_claims()` (the same read-only snapshot and schema check as `read`) and writes through `write_index`. A failed rebuild therefore leaves the previous index in place. `rebuild_index(index_path, store=..., guidance=...)` also takes `index_guidance` results at trusted revisions. The CLI indexes claims only, because no production loader for guidance inputs exists yet. Dispatch serves such an index: it retrieves claims from it and adds the trusted factory.md sections as `trusted-fallback` facts for any repo the index holds no guidance for. An index that holds a repo's guidance at any revision other than the trusted one is stale.

`evaluate(cases, *, index_path, store, registry, now=None)` runs fixed `EvalCase(name, request, expected_ids, stale_ids)` queries through `retrieve` and returns an `EvalReport`. The report gives `recall` over the expected ids, `stale_hits` (stale ids returned), `p95_ms` retrieve latency and `empty_ok` (every case with no expected ids returned nothing and omitted nothing). `tests/test_knowledge_retrieval.py` holds the fixed set. It has 10 queries over 2,010 documents in two projects, with superseded, expired and old-revision decoys, plus empty-store and no-term cases.

## Rollback

1. Stop the poller so nothing writes to the DB.
2. Back up the DB: `orch db-backup pre-knowledge-rollback --db <path>`.
3. Remove the knowledge schema: `python -m lib.knowledge_store downgrade --db <path> --to 0`. It prints `knowledge schema version 0`. `python -m lib.knowledge_store status --db <path>` prints the current version at any time.
4. Check the rest of the DB: `orch db check-invariants --db <path>`.
5. Deploy the previous revision and start the poller. A revision that still calls `upgrade()` from `StateSchema.initialize()` will create the schema again on startup, so deploy one that predates the knowledge store.
6. If any step fails, restore the backup. `orch restore-db` refuses to overwrite a DB, so first move `<path>`, `<path>-wal` and `<path>-shm` aside (SQLite replays a leftover `-wal` onto the restored file), then run `orch restore-db --db <path> --backup <backup>`.

Downgrading to version 0 drops every claim. Restore the step-2 backup to get claims back.
