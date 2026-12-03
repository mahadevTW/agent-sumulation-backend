"""SQLite-backed state for sim-admin: faults, deployment registry, scenario run."""
import json
import os
import sqlite3
import threading
import time
import uuid

from service.catalog import BASELINE_VERSIONS

DB_PATH = os.getenv("SIM_DB_PATH", "/data/sim.db")
_lock = threading.RLock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row

DAY = 86400

# (days_ago, version, author, changelog) oldest first; last entry is the baseline version currently running
SEED = {
    "order-service": [
        (14, "5.6.8", "arjun.k", "Add idempotency key header to POST /orders"),
        (9, "5.7.0", "meera.s", "Cart total rounding fix; bump httpx"),
        (5, "5.7.1", "arjun.k", "Reduce log verbosity for 4xx responses"),
        (2, "5.7.2", "rohan.d", "Tune payment client timeout to 4s"),
    ],
    "payment-service": [
        (13, "2.12.9", "priya.n", "Add wallet refund support"),
        (8, "2.13.0", "sana.q", "Gateway circuit breaker thresholds from config"),
        (6, "2.13.2", "priya.n", "Fix decline reason mapping for do_not_honor"),
        (3, "2.13.4", "sana.q", "Dependency bumps, no functional change"),
    ],
    "payment-gateway": [
        (12, "1.7.5", "vendor", "Provider SDK update (acmepay)"),
        (4, "1.8.0", "vendor", "Provider SDK update: new decline taxonomy"),
    ],
    "db-simulator": [
        (11, "3.2.0", "meera.s", "Index on payments(order_id)"),
        (7, "3.2.1", "meera.s", "Autovacuum tuning"),
    ],
    "kafka-simulator": [
        (10, "2.3.9", "rohan.d", "Increase settlement topic partitions to 3"),
        (6, "2.4.0", "rohan.d", "Consumer max.poll.records tuning"),
    ],
}


def init() -> None:
    with _lock:
        _conn.executescript("""
        CREATE TABLE IF NOT EXISTS faults (
          id TEXT PRIMARY KEY, kind TEXT, target TEXT, params TEXT, ramp_seconds REAL,
          started_at REAL, scenario TEXT);
        CREATE TABLE IF NOT EXISTS deployments (
          id TEXT PRIMARY KEY, service TEXT, version TEXT, sha TEXT, author TEXT, changelog TEXT,
          deployed_at REAL, status TEXT);
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        """)
        _conn.commit()
        if not _conn.execute("SELECT 1 FROM deployments LIMIT 1").fetchone():
            seed_deployments()


def seed_deployments() -> None:
    now = time.time()
    with _lock:
        _conn.execute("DELETE FROM deployments")
        for svc, rows in SEED.items():
            for i, (days, ver, author, change) in enumerate(rows):
                last = i == len(rows) - 1
                _conn.execute("INSERT INTO deployments VALUES (?,?,?,?,?,?,?,?)",
                              ("dep_" + uuid.uuid4().hex[:8], svc, ver, uuid.uuid4().hex[:7], author, change,
                               now - days * DAY, "active" if last else "superseded"))
        _conn.commit()


def add_deployment(service: str, version: str, author: str, changelog: str) -> dict:
    with _lock:
        _conn.execute("UPDATE deployments SET status='superseded' WHERE service=? AND status='active'", (service,))
        dep = {"id": "dep_" + uuid.uuid4().hex[:8], "service": service, "version": version,
               "sha": uuid.uuid4().hex[:7], "author": author, "changelog": changelog,
               "deployed_at": time.time(), "status": "active"}
        _conn.execute("INSERT INTO deployments VALUES (:id,:service,:version,:sha,:author,:changelog,:deployed_at,:status)", dep)
        _conn.commit()
        return dep


def current_version(service: str) -> str | None:
    with _lock:
        row = _conn.execute("SELECT version FROM deployments WHERE service=? AND status='active' "
                            "ORDER BY deployed_at DESC LIMIT 1", (service,)).fetchone()
    return row["version"] if row else BASELINE_VERSIONS.get(service)


def list_deployments(service: str | None = None, since: float | None = None, limit: int = 50) -> list[dict]:
    q, args = "SELECT * FROM deployments WHERE 1=1", []
    if service:
        q += " AND service=?"; args.append(service)
    if since:
        q += " AND deployed_at>=?"; args.append(since)
    q += " ORDER BY deployed_at DESC LIMIT ?"; args.append(limit)
    with _lock:
        return [dict(r) for r in _conn.execute(q, args)]


def get_deployment(dep_id: str) -> dict | None:
    with _lock:
        r = _conn.execute("SELECT * FROM deployments WHERE id=?", (dep_id,)).fetchone()
    return dict(r) if r else None


def rollback(service: str) -> dict | None:
    """Redeploy the previous version as a new deployment record."""
    with _lock:
        rows = _conn.execute("SELECT * FROM deployments WHERE service=? ORDER BY deployed_at DESC LIMIT 2",
                             (service,)).fetchall()
        if len(rows) < 2:
            return None
        prev = rows[1]
        return add_deployment(service, prev["version"], "ops-rollback",
                              f"Rollback of {rows[0]['version']} to {prev['version']}")


def add_fault(kind: str, target: str, params: dict, ramp_seconds: float, scenario: str | None) -> dict:
    f = {"id": "flt_" + uuid.uuid4().hex[:8], "kind": kind, "target": target, "params": json.dumps(params),
         "ramp_seconds": ramp_seconds, "started_at": time.time(), "scenario": scenario}
    with _lock:
        _conn.execute("INSERT INTO faults VALUES (:id,:kind,:target,:params,:ramp_seconds,:started_at,:scenario)", f)
        _conn.commit()
    return _fault_row(f)


def _fault_row(r) -> dict:
    d = dict(r)
    d["params"] = json.loads(d["params"]) if isinstance(d["params"], str) else d["params"]
    return d


def list_faults() -> list[dict]:
    with _lock:
        return [_fault_row(r) for r in _conn.execute("SELECT * FROM faults ORDER BY started_at")]


def delete_faults(where: str = "1=1", args: tuple = ()) -> int:
    with _lock:
        n = _conn.execute(f"DELETE FROM faults WHERE {where}", args).rowcount
        _conn.commit()
    return n


def reset_all() -> None:
    with _lock:
        _conn.execute("DELETE FROM faults")
        _conn.commit()
        seed_deployments()
