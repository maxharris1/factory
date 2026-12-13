# Mission Control

Snapshots read SQLite with `mode=ro` and select only allowlisted columns.
Rendering a page must never write to the dispatcher database. Keep page
assembly behind `lib.dashboard_page` so initial HTML and live updates use
the same scripts and styles.

Treat free text as untrusted. Run `redact` on original and decoded text,
strip multiline keys from logs with `redact_key_blocks`, and redact the
finished snapshot again. No raw tokens, URLs or credentials from free text
may reach HTML or JSON. Escape values with `common._e` in HTML and use text
nodes for live updates so a log line cannot inject markup.

Keep status, navigation and long ticket titles readable on narrow screens.
Without a usable `/api/session`, pages must still display snapshots in
read-only mode. Keep write controls disabled or hidden and send no mutations.
