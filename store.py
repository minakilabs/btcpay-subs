"""Persistence and the subscription state machine's data model.

Every table here exists because BTCPay's own Subscriptions feature is missing it.
See README for the issue numbers.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
from dataclasses import dataclass, field, asdict
from enum import Enum

SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    id                TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    amount            REAL NOT NULL,
    currency          TEXT NOT NULL DEFAULT 'USD',
    interval_days     INTEGER NOT NULL,
    trial_days        INTEGER NOT NULL DEFAULT 0,
    grace_days        INTEGER NOT NULL DEFAULT 3,
    features          TEXT NOT NULL DEFAULT '[]',
    -- 'active' = sellable, 'retired' = no new signups, existing keep running.
    -- "Plan Retirement" is still an unchecked box on BTCPay's own tracking
    -- issue #7023; we make retirement an explicit, documented state instead.
    status            TEXT NOT NULL DEFAULT 'active',
    created_at        INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS subscribers (
    id                TEXT PRIMARY KEY,
    email             TEXT,
    -- The BTCPay application-user id. #7097: the reporter's diagnosis was that
    -- the user and the subscriber are both created but not linked when an admin
    -- invites the account by hand, which strands the customer on a 404 billing
    -- page. We store the link explicitly and surface the unlinked ones.
    btcpay_user_id    TEXT,
    external_ref      TEXT,
    metadata          TEXT NOT NULL DEFAULT '{}',
    created_at        INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS subscribers_email ON subscribers(email)
    WHERE email IS NOT NULL;

CREATE TABLE IF NOT EXISTS subscriptions (
    id                    TEXT PRIMARY KEY,
    subscriber_id         TEXT NOT NULL REFERENCES subscribers(id),
    plan_id               TEXT NOT NULL REFERENCES plans(id),
    state                 TEXT NOT NULL,
    current_period_start  INTEGER NOT NULL,
    current_period_end    INTEGER NOT NULL,
    trial_end             INTEGER,
    canceled_at           INTEGER,
    ended_at              INTEGER,
    -- monotonic guard: a state's period end must never move backwards.
    -- #7148: in the subscriber portal's test controls, "Move to expired" moved
    -- the next-charge date BACKWARD — the reporter saw it become today's date
    -- rather than the next period. We assert forward motion and test it.
    revision              INTEGER NOT NULL DEFAULT 0,
    created_at            INTEGER NOT NULL,
    updated_at            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS subs_state ON subscriptions(state);
CREATE INDEX IF NOT EXISTS subs_period_end ON subscriptions(current_period_end);
CREATE INDEX IF NOT EXISTS subs_subscriber ON subscriptions(subscriber_id);

CREATE TABLE IF NOT EXISTS invoices (
    id                TEXT PRIMARY KEY,          -- BTCPay invoice id
    subscription_id   TEXT REFERENCES subscriptions(id),
    amount            REAL NOT NULL,
    currency          TEXT NOT NULL,
    status            TEXT NOT NULL,
    period_start      INTEGER,
    period_end        INTEGER,
    created_at        INTEGER NOT NULL,
    settled_at        INTEGER
);
CREATE INDEX IF NOT EXISTS invoices_sub ON invoices(subscription_id);

-- Durable, idempotent outbox. #7055: BTCPay's reminder emails simply do not
-- fire on schedule; manual sending works. That is the signature of a job that
-- runs in-process with no persistence. Every notification is a row here first,
-- claimed exactly once, retried with backoff.
CREATE TABLE IF NOT EXISTS outbox (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    kind              TEXT NOT NULL,
    subscription_id   TEXT,
    dedupe_key        TEXT NOT NULL UNIQUE,
    payload           TEXT NOT NULL,
    due_at            INTEGER NOT NULL,
    attempts          INTEGER NOT NULL DEFAULT 0,
    delivered_at      INTEGER,
    last_error        TEXT,
    created_at        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(delivered_at, due_at);

CREATE TABLE IF NOT EXISTS events (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id   TEXT,
    kind              TEXT NOT NULL,
    detail            TEXT NOT NULL DEFAULT '{}',
    at                INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS events_sub ON events(subscription_id, at);

-- Replay protection for inbound BTCPay webhooks.
CREATE TABLE IF NOT EXISTS webhook_seen (
    delivery_id       TEXT PRIMARY KEY,
    at                INTEGER NOT NULL
);
"""


class State(str, Enum):
    TRIALING = "trialing"
    ACTIVE = "active"
    PAST_DUE = "past_due"
    CANCELED = "canceled"   # will not renew, retains access until period end
    EXPIRED = "expired"     # access revoked


ACCESS_STATES = {State.TRIALING, State.ACTIVE, State.PAST_DUE}
DAY = 86400


@dataclass
class Plan:
    id: str
    name: str
    amount: float
    currency: str = "USD"
    interval_days: int = 30
    trial_days: int = 0
    grace_days: int = 3
    features: list[str] = field(default_factory=list)
    status: str = "active"
    created_at: int = 0


@dataclass
class Subscription:
    id: str
    subscriber_id: str
    plan_id: str
    state: str
    current_period_start: int
    current_period_end: int
    trial_end: int | None = None
    canceled_at: int | None = None
    ended_at: int | None = None
    revision: int = 0
    created_at: int = 0
    updated_at: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    return con


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(10)}"


# --- plans -------------------------------------------------------------------

def create_plan(con, name, amount, interval_days=30, currency="USD",
                trial_days=0, grace_days=3, features=None, now=None) -> Plan:
    now = now or int(time.time())
    if amount <= 0:
        # The bug that lets $0 invoices settle starts with a $0 plan.
        raise ValueError("plan amount must be > 0")
    p = Plan(new_id("plan"), name, float(amount), currency, int(interval_days),
             int(trial_days), int(grace_days), features or [], "active", now)
    con.execute(
        "INSERT INTO plans (id,name,amount,currency,interval_days,trial_days,"
        "grace_days,features,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (p.id, p.name, p.amount, p.currency, p.interval_days, p.trial_days,
         p.grace_days, json.dumps(p.features), p.status, p.created_at),
    )
    con.commit()
    return p


def get_plan(con, plan_id: str) -> Plan | None:
    r = con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["features"] = json.loads(d["features"])
    return Plan(**d)


def retire_plan(con, plan_id: str) -> dict:
    """Explicit alternative to deletion. BTCPay refuses to delete a plan with
    active subscriptions, but the rule is not documented and 'Plan Retirement'
    remains unchecked on BTCPay's tracking issue #7023."""
    n = con.execute(
        "SELECT COUNT(*) FROM subscriptions WHERE plan_id=? AND state IN "
        "('trialing','active','past_due')", (plan_id,)
    ).fetchone()[0]
    con.execute("UPDATE plans SET status='retired' WHERE id=?", (plan_id,))
    con.commit()
    return {
        "plan_id": plan_id,
        "status": "retired",
        "active_subscriptions_kept_running": n,
        "note": "Retired plans accept no new subscriptions. Existing ones renew "
                "until cancelled or migrated with migrate_subscribers().",
    }


# --- subscribers -------------------------------------------------------------

def create_subscriber(con, email=None, btcpay_user_id=None, external_ref=None,
                      metadata=None, now=None):
    now = now or int(time.time())
    sid = new_id("sub")
    con.execute(
        "INSERT INTO subscribers (id,email,btcpay_user_id,external_ref,metadata,"
        "created_at) VALUES (?,?,?,?,?,?)",
        (sid, email, btcpay_user_id, external_ref, json.dumps(metadata or {}), now),
    )
    con.commit()
    return sid


def link_btcpay_user(con, subscriber_id: str, btcpay_user_id: str) -> None:
    con.execute("UPDATE subscribers SET btcpay_user_id=? WHERE id=?",
                (btcpay_user_id, subscriber_id))
    con.commit()


def unlinked_subscribers(con) -> list[dict]:
    """#7097's failure mode, surfaced as a queryable list instead of a support
    ticket. Run it in a health check."""
    rows = con.execute(
        "SELECT s.id, s.email, s.created_at FROM subscribers s "
        "JOIN subscriptions sub ON sub.subscriber_id = s.id "
        "WHERE s.btcpay_user_id IS NULL AND sub.state IN "
        "('trialing','active','past_due') GROUP BY s.id"
    ).fetchall()
    return [dict(r) for r in rows]


# --- subscriptions -----------------------------------------------------------

def get_subscription(con, sub_id: str) -> Subscription | None:
    r = con.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    return Subscription(**dict(r)) if r else None


def save_subscription(con, s: Subscription, now: int | None = None) -> None:
    now = now or int(time.time())
    prev = con.execute(
        "SELECT current_period_end, revision FROM subscriptions WHERE id=?", (s.id,)
    ).fetchone()
    if prev is not None and s.current_period_end < prev["current_period_end"]:
        # Guard against #7148: a transition must never rewind the period.
        raise ValueError(
            f"refusing to move current_period_end backwards for {s.id}: "
            f"{prev['current_period_end']} -> {s.current_period_end}"
        )
    s.revision = (prev["revision"] + 1) if prev else 0
    s.updated_at = now
    con.execute(
        """INSERT OR REPLACE INTO subscriptions
           (id,subscriber_id,plan_id,state,current_period_start,current_period_end,
            trial_end,canceled_at,ended_at,revision,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (s.id, s.subscriber_id, s.plan_id, s.state, s.current_period_start,
         s.current_period_end, s.trial_end, s.canceled_at, s.ended_at,
         s.revision, s.created_at, s.updated_at),
    )


def log_event(con, subscription_id: str | None, kind: str, detail: dict | None = None,
              now: int | None = None) -> None:
    con.execute(
        "INSERT INTO events (subscription_id,kind,detail,at) VALUES (?,?,?,?)",
        (subscription_id, kind, json.dumps(detail or {}), now or int(time.time())),
    )


def enqueue(con, kind: str, dedupe_key: str, payload: dict,
            due_at: int, subscription_id: str | None = None,
            now: int | None = None) -> bool:
    """Idempotent enqueue. Returns False if this exact notification already
    exists — which is what makes reminders fire exactly once even if the
    scheduler runs twice, restarts, or overlaps."""
    try:
        con.execute(
            "INSERT INTO outbox (kind,subscription_id,dedupe_key,payload,due_at,"
            "created_at) VALUES (?,?,?,?,?,?)",
            (kind, subscription_id, dedupe_key, json.dumps(payload), due_at,
             now or int(time.time())),
        )
        return True
    except sqlite3.IntegrityError:
        return False
