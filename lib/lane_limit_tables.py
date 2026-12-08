TABLE = "lane_limits"

DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    recipient TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    bot TEXT NOT NULL,
    limited_at REAL NOT NULL,
    until INTEGER NOT NULL,
    source TEXT NOT NULL,
    job_id TEXT NOT NULL
)
"""

EVIDENCE_TABLE = "lane_limit_evidence"
EVIDENCE_DDL = f"""
CREATE TABLE IF NOT EXISTS {EVIDENCE_TABLE} (
    harness TEXT NOT NULL,
    bot TEXT NOT NULL,
    window TEXT NOT NULL,
    observed_at REAL NOT NULL,
    free_at REAL NOT NULL,
    PRIMARY KEY (harness, bot, window)
)
"""

ACCOUNT_TABLE = "lane_account_limits"
ACCOUNT_DDL = f"""
CREATE TABLE IF NOT EXISTS {ACCOUNT_TABLE} (
    account TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    bot TEXT NOT NULL,
    recipient TEXT NOT NULL,
    limited_at REAL NOT NULL,
    until INTEGER NOT NULL,
    source TEXT NOT NULL,
    job_id TEXT NOT NULL
)
"""

ACCOUNT_EVIDENCE_TABLE = "lane_account_evidence"
ACCOUNT_EVIDENCE_DDL = f"""
CREATE TABLE IF NOT EXISTS {ACCOUNT_EVIDENCE_TABLE} (
    account TEXT NOT NULL,
    window TEXT NOT NULL,
    observed_at REAL NOT NULL,
    free_at REAL NOT NULL,
    PRIMARY KEY (account, window)
)
"""
