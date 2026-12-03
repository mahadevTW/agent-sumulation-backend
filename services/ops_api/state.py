"""ops-api local state: tickets, actions/approvals, seeded incident history (SQLite on a volume)."""
import json
import os
import sqlite3
import threading
import time
import uuid

DB_PATH = os.getenv("OPS_DB_PATH", "/data/ops.db")
_lock = threading.RLock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row
DAY = 86400

# Historical incidents an on-call engineer could search. Mix of causes so pattern matching is useful but not a giveaway.
INCIDENTS = [
    (21, "INC-1042", "Checkout latency elevated, p99 > 4s", "sev2", "payment-gateway",
     "Provider degraded performance during their maintenance window. Latency recovered when provider finished.",
     "Contacted vendor; no action on our side. Added alert on gateway dependency latency.", 47),
    (17, "INC-1051", "Payment 5xx spike after release", "sev1", "payment-service",
     "Release 2.12.7 introduced a null-handling bug for wallet payments.",
     "Rolled back to 2.12.6. Added wallet payment integration test.", 22),
    (12, "INC-1063", "Orders failing with 503, DB connection errors", "sev1", "db-simulator",
     "Long-running analytics query held locks and starved the connection pool.",
     "Killed offending query, resized pool temporarily. Moved analytics to read replica.", 35),
    (9, "INC-1070", "Settlement events delayed by 20 minutes", "sev3", "kafka-simulator",
     "Consumer group rebalanced repeatedly after a deploy; lag accumulated.",
     "Restarted consumers; tuned session timeout.", 41),
    (5, "INC-1081", "Elevated 502 from payment-service to gateway", "sev2", "payment-gateway",
     "Provider TLS certificate rotation caused intermittent connection resets.",
     "Provider fixed on their side; added retry with jitter.", 63),
    (3, "INC-1088", "order-service 5xx at 3% for 10 minutes", "sev3", "order-service",
     "Memory pressure on a single pod, OOM-killed and restarted by orchestrator.",
     "Raised memory limit; no code change.", 14),
]


def init() -> None:
    with _lock:
        _conn.executescript("""
        CREATE TABLE IF NOT EXISTS incidents (id TEXT PRIMARY KEY, title TEXT, severity TEXT, service TEXT,
          started_at REAL, duration_min INTEGER, root_cause TEXT, resolution TEXT, status TEXT);
        CREATE TABLE IF NOT EXISTS tickets (id TEXT PRIMARY KEY, title TEXT, description TEXT, severity TEXT,
          service TEXT, status TEXT, created_at REAL, updated_at REAL, evidence TEXT);
        CREATE TABLE IF NOT EXISTS actions (id TEXT PRIMARY KEY, action TEXT, params TEXT, justification TEXT,
          risk TEXT, status TEXT, result TEXT, requested_at REAL, decided_at REAL, executed_at REAL);
        """)
        _conn.commit()
        if not _conn.execute("SELECT 1 FROM incidents LIMIT 1").fetchone():
            seed_incidents()


def seed_incidents() -> None:
    now = time.time()
    with _lock:
        _conn.execute("DELETE FROM incidents")
        for days, iid, title, sev, svc, cause, resolution, dur in INCIDENTS:
            _conn.execute("INSERT INTO incidents VALUES (?,?,?,?,?,?,?,?,?)",
                          (iid, title, sev, svc, now - days * DAY, dur, cause, resolution, "resolved"))
        _conn.commit()


def reset() -> None:
    with _lock:
        for t in ("tickets", "actions"):
            _conn.execute(f"DELETE FROM {t}")
        _conn.commit()
        seed_incidents()


def _rows(sql: str, args: tuple = ()) -> list[dict]:
    with _lock:
        return [dict(r) for r in _conn.execute(sql, args)]


def list_incidents(service: str | None = None, q: str | None = None, limit: int = 50) -> list[dict]:
    sql, args = "SELECT * FROM incidents WHERE 1=1", []
    if service:
        sql += " AND service=?"; args.append(service)
    if q:
        sql += " AND (title LIKE ? OR root_cause LIKE ? OR resolution LIKE ?)"; args += [f"%{q}%"] * 3
    return _rows(sql + " ORDER BY started_at DESC LIMIT ?", (*args, limit))


def get_incident(iid: str) -> dict | None:
    r = _rows("SELECT * FROM incidents WHERE id=?", (iid,))
    return r[0] if r else None


def create_ticket(title: str, description: str, severity: str, service: str | None, evidence: list[str]) -> dict:
    t = {"id": "TKT-" + uuid.uuid4().hex[:6].upper(), "title": title, "description": description,
         "severity": severity, "service": service, "status": "open", "created_at": time.time(),
         "updated_at": time.time(), "evidence": json.dumps(evidence)}
    with _lock:
        _conn.execute("INSERT INTO tickets VALUES (:id,:title,:description,:severity,:service,:status,"
                      ":created_at,:updated_at,:evidence)", t)
        _conn.commit()
    return _ticket(t)


def _ticket(r) -> dict:
    d = dict(r)
    d["evidence"] = json.loads(d["evidence"])
    return d


def list_tickets(status: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM tickets", ()
    if status:
        sql, args = sql + " WHERE status=?", (status,)
    return [_ticket(r) for r in _rows(sql + " ORDER BY created_at DESC", args)]


def update_ticket(tid: str, fields: dict) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
        if not row:
            return None
        d = dict(row)
        for k in ("status", "description", "severity"):
            if fields.get(k) is not None:
                d[k] = fields[k]
        if fields.get("evidence") is not None:
            d["evidence"] = json.dumps(json.loads(d["evidence"]) + fields["evidence"])
        d["updated_at"] = time.time()
        _conn.execute("UPDATE tickets SET description=:description, severity=:severity, status=:status, "
                      "evidence=:evidence, updated_at=:updated_at WHERE id=:id", d)
        _conn.commit()
    return _ticket(d)


def create_action(action: str, params: dict, justification: str, risk: str, status: str) -> dict:
    a = {"id": "act_" + uuid.uuid4().hex[:8], "action": action, "params": json.dumps(params),
         "justification": justification, "risk": risk, "status": status, "result": None,
         "requested_at": time.time(), "decided_at": None, "executed_at": None}
    with _lock:
        _conn.execute("INSERT INTO actions VALUES (:id,:action,:params,:justification,:risk,:status,:result,"
                      ":requested_at,:decided_at,:executed_at)", a)
        _conn.commit()
    return _action(a)


def _action(r) -> dict:
    d = dict(r)
    d["params"] = json.loads(d["params"])
    d["result"] = json.loads(d["result"]) if d["result"] else None
    return d


def get_action(aid: str) -> dict | None:
    r = _rows("SELECT * FROM actions WHERE id=?", (aid,))
    return _action(r[0]) if r else None


def list_actions(status: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM actions", ()
    if status:
        sql, args = sql + " WHERE status=?", (status,)
    return [_action(r) for r in _rows(sql + " ORDER BY requested_at DESC", args)]


def set_action(aid: str, **fields) -> dict:
    with _lock:
        for k, v in fields.items():
            if k == "result":
                v = json.dumps(v)
            _conn.execute(f"UPDATE actions SET {k}=? WHERE id=?", (v, aid))
        _conn.commit()
    return get_action(aid)
