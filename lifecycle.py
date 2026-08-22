"""The subscription state machine, the scheduler, and the entitlement oracle.

Every behaviour in here is a direct answer to a documented BTCPay Subscriptions
failure. Issue numbers are cited inline so the reasoning survives contact with
future maintainers (including you, in six months).

States
------
    trialing  --trial ends, paid------> active
              --trial ends, unpaid----> expired
    active    --period ends-----------> past_due
    past_due  --paid-----------------> active
              --grace elapsed--------> expired
    active    --user cancels---------> canceled  (access until period end)
    canceled  --period ends----------> expired

`expired` is terminal and is the ONLY state that revokes access.
"""
from __future__ import annotations

import json
import time

from store import (
    DAY, ACCESS_STATES, State, Subscription,
    enqueue, get_plan, get_subscription, log_event, new_id, save_subscription,
)

# Days before period end at which to remind. BTCPay's equivalent silently
# fails to fire (#7055); ours is a persisted outbox row, so a restart cannot
# lose it and a double-run cannot duplicate it.
DEFAULT_REMINDER_DAYS = (7, 3, 1)


class AmountError(ValueError):
    """Raised when a monetary amount is not something a billing system may act on.

    Ordinary input validation, deliberately strict: a period must never be
    advanced on an amount that is missing, non-numeric, non-finite, or <= 0.
    """


# --- amount validation -------------------------------------------------------

def validate_amount(amount, currency: str, plan_id: str | None = None) -> float:
    """Reject amounts a billing system must never act on.

    This is ordinary input validation, not a workaround for anything upstream.
    It exists because every path that advances a billing period runs through
    here, and advancing a paid period on a null, NaN or negative amount is
    silent corruption rather than a visible error.
    """
    try:
        amt = float(amount)
    except (TypeError, ValueError):
        raise AmountError(f"amount is not a number: {amount!r}")
    if amt != amt or amt in (float("inf"), float("-inf")):
        raise AmountError(f"amount is not finite: {amount!r}")
    if amt <= 0:
        raise AmountError(
            f"refusing to act on a {amt} {currency} amount"
            + (f" for plan {plan_id}" if plan_id else "")
            + " — a period must not be advanced by a zero or negative payment"
        )
    return amt


# --- creation ----------------------------------------------------------------

def subscribe(con, subscriber_id: str, plan_id: str, now: int | None = None) -> Subscription:
    now = now or int(time.time())
    plan = get_plan(con, plan_id)
    if plan is None:
        raise ValueError(f"unknown plan {plan_id}")
    if plan.status != "active":
        raise ValueError(f"plan {plan_id} is retired and accepts no new subscriptions")

    if plan.trial_days > 0:
        trial_end = now + plan.trial_days * DAY
        s = Subscription(
            id=new_id("sb"), subscriber_id=subscriber_id, plan_id=plan_id,
            state=State.TRIALING.value, current_period_start=now,
            current_period_end=trial_end, trial_end=trial_end, created_at=now,
        )
    else:
        # No trial: no access until the first invoice settles. We express that
        # as past_due with a period that has already ended; `entitled()` refuses
        # access to a past_due subscription that has never been paid.
        s = Subscription(
            id=new_id("sb"), subscriber_id=subscriber_id, plan_id=plan_id,
            state=State.PAST_DUE.value, current_period_start=now,
            current_period_end=now, trial_end=None, created_at=now,
        )
    save_subscription(con, s, now)
    log_event(con, s.id, "subscription.created",
              {"plan": plan_id, "state": s.state}, now)
    _schedule_reminders(con, s, plan, now)
    con.commit()
    return s


# --- payment -----------------------------------------------------------------

def has_settled_invoice(con, subscription_id: str) -> bool:
    return con.execute(
        "SELECT 1 FROM invoices WHERE subscription_id=? AND status='settled' LIMIT 1",
        (subscription_id,),
    ).fetchone() is not None


def record_payment(con, subscription_id: str, invoice_id: str, amount: float,
                   currency: str, now: int | None = None) -> Subscription:
    """Settle an invoice and advance the billing period.

    Period arithmetic is anchored to the previous period end, not to `now`, so
    a customer who pays three days late does not silently gain three free days
    — and, critically, never LOSES time. Compare BTCPay #7148, where the
    subscriber portal's "Move to expired" test control moved the next-charge
    date *backwards*, to today.
    """
    now = now or int(time.time())
    s = get_subscription(con, subscription_id)
    if s is None:
        raise ValueError(f"unknown subscription {subscription_id}")
    plan = get_plan(con, s.plan_id)

    validate_amount(amount, currency, plan_id=s.plan_id)

    con.execute(
        "INSERT OR REPLACE INTO invoices (id,subscription_id,amount,currency,"
        "status,period_start,period_end,created_at,settled_at) "
        "VALUES (?,?,?,?,'settled',?,?,?,?)",
        (invoice_id, subscription_id, amount, currency,
         s.current_period_start, s.current_period_end, now, now),
    )

    if s.state == State.EXPIRED.value:
        # Reactivation starts a fresh period from now.
        start = now
    else:
        start = max(s.current_period_end, s.current_period_start)
    s.current_period_start = start
    s.current_period_end = start + plan.interval_days * DAY
    s.state = State.ACTIVE.value
    s.ended_at = None
    save_subscription(con, s, now)
    log_event(con, s.id, "payment.settled",
              {"invoice": invoice_id, "amount": amount,
               "period_end": s.current_period_end}, now)
    _schedule_reminders(con, s, plan, now)
    con.commit()
    return s


def cancel(con, subscription_id: str, now: int | None = None,
           immediate: bool = False) -> Subscription:
    now = now or int(time.time())
    s = get_subscription(con, subscription_id)
    if s is None:
        raise ValueError(f"unknown subscription {subscription_id}")
    s.canceled_at = now
    if immediate:
        s.state = State.EXPIRED.value
        s.ended_at = now
        _enqueue_revocation(con, s, "canceled_immediately", now)
    else:
        s.state = State.CANCELED.value
    save_subscription(con, s, now)
    log_event(con, s.id, "subscription.canceled", {"immediate": immediate}, now)
    con.commit()
    return s


# --- entitlement -------------------------------------------------------------

def entitled(con, subscription_id: str, now: int | None = None) -> dict:
    """The authoritative access answer. Your app asks this and nothing else.

    #7097: a BTCPay user with an EXPIRED subscription retained access to the
    dashboard and its apps, while simultaneously getting a 404 on the billing
    page they would have used to fix it. That happens when expiry is a display
    concern rather than a computed one. Here, access is derived from state and
    clock on every call — there is no cached flag to go stale.
    """
    now = now or int(time.time())
    s = get_subscription(con, subscription_id)
    if s is None:
        return {"has_access": False, "reason": "no such subscription", "features": []}
    plan = get_plan(con, s.plan_id)
    features = plan.features if plan else []

    if s.state == State.EXPIRED.value:
        return {"has_access": False, "reason": "expired", "features": [],
                "state": s.state, "ended_at": s.ended_at}

    if s.state == State.TRIALING.value:
        ok = now < (s.trial_end or 0)
        return {"has_access": ok, "reason": "trial" if ok else "trial_ended",
                "features": features if ok else [], "state": s.state,
                "expires_at": s.trial_end}

    if s.state == State.ACTIVE.value:
        ok = now < s.current_period_end
        return {"has_access": ok, "reason": "active" if ok else "period_ended",
                "features": features if ok else [], "state": s.state,
                "expires_at": s.current_period_end}

    if s.state == State.CANCELED.value:
        ok = now < s.current_period_end
        return {"has_access": ok,
                "reason": "canceled_but_paid_through" if ok else "canceled",
                "features": features if ok else [], "state": s.state,
                "expires_at": s.current_period_end}

    if s.state == State.PAST_DUE.value:
        if not has_settled_invoice(con, subscription_id):
            return {"has_access": False, "reason": "awaiting_first_payment",
                    "features": [], "state": s.state}
        grace_end = s.current_period_end + (plan.grace_days if plan else 0) * DAY
        ok = now < grace_end
        return {"has_access": ok, "reason": "grace_period" if ok else "grace_elapsed",
                "features": features if ok else [], "state": s.state,
                "expires_at": grace_end}

    return {"has_access": False, "reason": f"unknown state {s.state}", "features": []}


# --- scheduling --------------------------------------------------------------

def _schedule_reminders(con, s: Subscription, plan, now: int,
                        reminder_days=DEFAULT_REMINDER_DAYS) -> None:
    """Queue period-scoped reminders. The dedupe key includes the period end, so
    renewing a subscription queues a fresh set and re-running the scheduler
    queues nothing."""
    if s.state not in (State.TRIALING.value, State.ACTIVE.value):
        return
    anchor = s.trial_end if s.state == State.TRIALING.value else s.current_period_end
    if not anchor:
        return
    kind = "trial_ending" if s.state == State.TRIALING.value else "renewal_due"
    for d in reminder_days:
        due = anchor - d * DAY
        if due <= now:
            continue
        enqueue(
            con, kind,
            dedupe_key=f"{kind}:{s.id}:{anchor}:{d}",
            payload={"subscription_id": s.id, "days_before": d,
                     "anchor": anchor, "plan": plan.name if plan else s.plan_id,
                     "amount": plan.amount if plan else None,
                     "currency": plan.currency if plan else None},
            due_at=due, subscription_id=s.id, now=now,
        )


def _enqueue_revocation(con, s: Subscription, reason: str, now: int) -> None:
    enqueue(
        con, "access_revoked",
        dedupe_key=f"revoked:{s.id}:{s.current_period_end}:{reason}",
        payload={"subscription_id": s.id, "subscriber_id": s.subscriber_id,
                 "reason": reason},
        due_at=now, subscription_id=s.id, now=now,
    )


def tick(con, now: int | None = None) -> dict:
    """Advance every subscription whose clock has run out. Idempotent: running
    it twice in the same second changes nothing. Run it every minute."""
    now = now or int(time.time())
    moved = {"trial_converted": 0, "trial_expired": 0, "to_past_due": 0,
             "expired": 0, "canceled_expired": 0, "reminders_queued": 0}

    rows = con.execute(
        "SELECT * FROM subscriptions WHERE state IN "
        "('trialing','active','past_due','canceled')"
    ).fetchall()

    for row in rows:
        s = Subscription(**dict(row))
        plan = get_plan(con, s.plan_id)
        if plan is None:
            continue

        if s.state == State.TRIALING.value and (s.trial_end or 0) <= now:
            if has_settled_invoice(con, s.id):
                s.current_period_start = s.trial_end or now
                s.current_period_end = s.current_period_start + plan.interval_days * DAY
                s.state = State.ACTIVE.value
                moved["trial_converted"] += 1
                log_event(con, s.id, "trial.converted", {}, now)
            else:
                # #7097 in reverse: expiry must actually revoke.
                s.state = State.EXPIRED.value
                s.ended_at = now
                s.current_period_end = max(s.current_period_end, s.trial_end or now)
                _enqueue_revocation(con, s, "trial_expired_unpaid", now)
                moved["trial_expired"] += 1
                log_event(con, s.id, "trial.expired_unpaid", {}, now)
            save_subscription(con, s, now)

        elif s.state == State.ACTIVE.value and s.current_period_end <= now:
            s.state = State.PAST_DUE.value
            moved["to_past_due"] += 1
            log_event(con, s.id, "subscription.past_due", {}, now)
            save_subscription(con, s, now)
            enqueue(con, "payment_overdue",
                    dedupe_key=f"overdue:{s.id}:{s.current_period_end}",
                    payload={"subscription_id": s.id,
                             "grace_ends": s.current_period_end + plan.grace_days * DAY},
                    due_at=now, subscription_id=s.id, now=now)

        elif s.state == State.PAST_DUE.value:
            grace_end = s.current_period_end + plan.grace_days * DAY
            if grace_end <= now and has_settled_invoice(con, s.id):
                s.state = State.EXPIRED.value
                s.ended_at = now
                _enqueue_revocation(con, s, "grace_elapsed", now)
                moved["expired"] += 1
                log_event(con, s.id, "subscription.expired", {"reason": "grace_elapsed"}, now)
                save_subscription(con, s, now)

        elif s.state == State.CANCELED.value and s.current_period_end <= now:
            s.state = State.EXPIRED.value
            s.ended_at = now
            _enqueue_revocation(con, s, "canceled_period_ended", now)
            moved["canceled_expired"] += 1
            log_event(con, s.id, "subscription.expired", {"reason": "canceled"}, now)
            save_subscription(con, s, now)

        if s.state in (State.TRIALING.value, State.ACTIVE.value):
            before = con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
            _schedule_reminders(con, s, plan, now)
            moved["reminders_queued"] += (
                con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] - before
            )

    con.commit()
    return moved


# --- delivery ----------------------------------------------------------------

def deliver_due(con, sender, now: int | None = None, limit: int = 100,
                max_attempts: int = 8) -> dict:
    """Drain the outbox. `sender(kind, payload) -> None` raises to signal failure.

    Failures back off exponentially and stay in the table. Nothing is ever
    dropped, which is the difference between this and a reminder that silently
    does not fire.
    """
    now = now or int(time.time())
    rows = con.execute(
        "SELECT * FROM outbox WHERE delivered_at IS NULL AND due_at <= ? "
        "AND attempts < ? ORDER BY due_at ASC LIMIT ?",
        (now, max_attempts, limit),
    ).fetchall()
    sent = failed = 0
    for r in rows:
        try:
            sender(r["kind"], json.loads(r["payload"]))
            con.execute("UPDATE outbox SET delivered_at=?, attempts=attempts+1 "
                        "WHERE id=?", (now, r["id"]))
            sent += 1
        except Exception as exc:
            backoff = min(3600, 30 * (2 ** r["attempts"]))
            con.execute(
                "UPDATE outbox SET attempts=attempts+1, last_error=?, due_at=? "
                "WHERE id=?", (str(exc)[:500], now + backoff, r["id"])
            )
            failed += 1
    con.commit()
    return {"sent": sent, "failed": failed, "considered": len(rows)}


def dead_letters(con, max_attempts: int = 8) -> list[dict]:
    rows = con.execute(
        "SELECT * FROM outbox WHERE delivered_at IS NULL AND attempts >= ?",
        (max_attempts,)
    ).fetchall()
    return [dict(r) for r in rows]


# --- reporting ---------------------------------------------------------------

def report(con, now: int | None = None) -> dict:
    """The reports BTCPay's tracking issue #7023 still lists as unchecked.

    #7272: BTCPay displays 'Monthly revenue: $25.00' for a single subscriber
    inside a 14-day trial who has never paid. Recurring revenue here counts only
    subscriptions that have actually settled an invoice; trial value is reported
    separately and labelled as projection, never as revenue.
    """
    now = now or int(time.time())
    by_state: dict[str, int] = {}
    for r in con.execute("SELECT state, COUNT(*) n FROM subscriptions GROUP BY state"):
        by_state[r["state"]] = r["n"]

    mrr = 0.0
    projected = 0.0
    for r in con.execute(
        "SELECT s.id, s.state, p.amount, p.interval_days FROM subscriptions s "
        "JOIN plans p ON p.id = s.plan_id WHERE s.state IN "
        "('trialing','active','past_due','canceled')"
    ):
        monthly = float(r["amount"]) * (30.0 / max(1, r["interval_days"]))
        if r["state"] in ("active", "canceled") or (
            r["state"] == "past_due" and has_settled_invoice(con, r["id"])
        ):
            mrr += monthly
        else:
            projected += monthly

    settled = con.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(amount),0) total FROM invoices "
        "WHERE status='settled' AND settled_at >= ?", (now - 30 * DAY,)
    ).fetchone()

    return {
        "as_of": now,
        "subscriptions_by_state": by_state,
        "mrr": round(mrr, 2),
        "mrr_basis": "subscriptions with at least one settled invoice",
        "projected_additional_mrr_from_trials": round(projected, 2),
        "projected_basis": "trialing and never-paid subscriptions — NOT revenue",
        "settled_invoices_30d": settled["n"],
        "settled_amount_30d": round(float(settled["total"]), 2),
        "outbox_pending": con.execute(
            "SELECT COUNT(*) FROM outbox WHERE delivered_at IS NULL").fetchone()[0],
        "outbox_dead": len(dead_letters(con)),
    }


def list_subscribers(con, state: str | None = None, limit: int = 200,
                     offset: int = 0) -> list[dict]:
    """`GET subscribers` — listed as unchecked on BTCPay's own tracking issue
    #7023, which is why anyone integrating has to scrape the admin UI."""
    q = """
        SELECT sub.id AS subscription_id, sub.state, sub.current_period_end,
               sub.trial_end, sub.canceled_at, s.id AS subscriber_id, s.email,
               s.btcpay_user_id, s.external_ref, p.id AS plan_id, p.name AS plan_name,
               p.amount, p.currency
          FROM subscriptions sub
          JOIN subscribers s ON s.id = sub.subscriber_id
          JOIN plans p ON p.id = sub.plan_id
    """
    params: list = []
    if state:
        q += " WHERE sub.state = ?"
        params.append(state)
    q += " ORDER BY sub.created_at DESC LIMIT ? OFFSET ?"
    params += [limit, offset]
    return [dict(r) for r in con.execute(q, params)]
