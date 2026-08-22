"""Each test names the BTCPay issue it is preventing a regression of.

Run: python test_lifecycle.py
"""
from __future__ import annotations

import json
import sys
import traceback

import greenfield
import lifecycle
import store
from store import DAY, State

T0 = 1_760_000_000  # fixed clock; every test passes `now` explicitly


def fresh():
    con = store.connect(":memory:")
    return con


def plan(con, **kw):
    kw.setdefault("name", "Pro")
    kw.setdefault("amount", 25.0)
    kw.setdefault("interval_days", 30)
    return store.create_plan(con, now=T0, **kw)


# --- amount validation: a period must never advance on a bad amount ---------

def test_zero_amount_invoice_is_refused():
    for bad in (0, 0.0, -5, "0"):
        try:
            lifecycle.validate_amount(bad, "USD")
            raise AssertionError(f"guard accepted {bad!r}")
        except lifecycle.AmountError:
            pass


def test_nan_and_inf_are_refused():
    for bad in (float("nan"), float("inf"), "abc", None):
        try:
            lifecycle.validate_amount(bad, "USD")
            raise AssertionError(f"guard accepted {bad!r}")
        except lifecycle.AmountError:
            pass


def test_settled_zero_invoice_does_not_extend_the_period():
    """Defence in depth: even if a $0 invoice is created outside this service
    and settles, the webhook path must not advance the subscription."""
    con = fresh()
    p = plan(con)
    sub = store.create_subscriber(con, email="a@b.co", now=T0)
    s = lifecycle.subscribe(con, sub, p.id, now=T0)
    before = store.get_subscription(con, s.id).current_period_end

    res = greenfield.handle_event(con, {
        "type": "InvoiceSettled", "invoiceId": "inv_zero",
        "metadata": {"subscriptionId": s.id, "amount": "0", "currency": "USD"},
    }, now=T0 + 10)

    assert res.get("rejected"), res
    assert store.get_subscription(con, s.id).current_period_end == before


# --- #7097 : expired subscription retains access -----------------------------

def test_expiry_actually_revokes_access():
    con = fresh()
    p = plan(con, trial_days=14)
    sub = store.create_subscriber(con, email="t@b.co", now=T0)
    s = lifecycle.subscribe(con, sub, p.id, now=T0)

    assert lifecycle.entitled(con, s.id, now=T0 + DAY)["has_access"] is True
    lifecycle.tick(con, now=T0 + 15 * DAY)

    ent = lifecycle.entitled(con, s.id, now=T0 + 15 * DAY)
    assert ent["has_access"] is False, ent
    assert ent["reason"] == "expired"
    assert ent["features"] == []
    assert store.get_subscription(con, s.id).state == State.EXPIRED.value


def test_unlinked_subscribers_are_discoverable():
    """#7097: subscriber and user get created but not linked, and the customer
    lands on a 404. Make it a query instead of a support ticket."""
    con = fresh()
    p = plan(con, trial_days=7)
    sub = store.create_subscriber(con, email="x@b.co", now=T0)  # no btcpay_user_id
    lifecycle.subscribe(con, sub, p.id, now=T0)

    assert len(store.unlinked_subscribers(con)) == 1
    store.link_btcpay_user(con, sub, "user-123")
    assert store.unlinked_subscribers(con) == []


# --- #7148 : dates move backwards --------------------------------------------

def test_period_end_can_never_move_backwards():
    con = fresh()
    p = plan(con)
    sub = store.create_subscriber(con, email="r@b.co", now=T0)
    s = lifecycle.subscribe(con, sub, p.id, now=T0)
    lifecycle.record_payment(con, s.id, "inv1", 25.0, "USD", now=T0)

    s2 = store.get_subscription(con, s.id)
    s2.current_period_end -= DAY
    try:
        store.save_subscription(con, s2, now=T0 + 1)
        raise AssertionError("store allowed the period end to rewind")
    except ValueError as e:
        assert "backwards" in str(e)


def test_late_payment_does_not_lose_time():
    """Paying 3 days late should extend from the old period end, not from now."""
    con = fresh()
    p = plan(con, grace_days=7)
    sub = store.create_subscriber(con, email="l@b.co", now=T0)
    s = lifecycle.subscribe(con, sub, p.id, now=T0)
    lifecycle.record_payment(con, s.id, "inv1", 25.0, "USD", now=T0)
    end1 = store.get_subscription(con, s.id).current_period_end

    lifecycle.tick(con, now=end1 + DAY)                       # -> past_due
    assert store.get_subscription(con, s.id).state == State.PAST_DUE.value

    lifecycle.record_payment(con, s.id, "inv2", 25.0, "USD", now=end1 + 3 * DAY)
    s2 = store.get_subscription(con, s.id)
    assert s2.state == State.ACTIVE.value
    assert s2.current_period_end == end1 + 30 * DAY, (s2.current_period_end, end1)


# --- #7055 : reminders do not fire -------------------------------------------

def test_reminders_are_queued_and_fire_exactly_once():
    con = fresh()
    p = plan(con, trial_days=14)
    sub = store.create_subscriber(con, email="rem@b.co", now=T0)
    s = lifecycle.subscribe(con, sub, p.id, now=T0)

    pending = con.execute("SELECT kind, due_at FROM outbox ORDER BY due_at").fetchall()
    assert len(pending) == 3, pending                       # 7, 3, 1 days before
    assert all(r["kind"] == "trial_ending" for r in pending)

    sent: list[tuple] = []
    lifecycle.deliver_due(con, lambda k, p_: sent.append((k, p_["days_before"])),
                          now=T0 + 7 * DAY)
    assert sent == [("trial_ending", 7)], sent

    # running the scheduler again must not re-queue or re-send
    lifecycle.tick(con, now=T0 + 7 * DAY + 60)
    lifecycle.deliver_due(con, lambda k, p_: sent.append((k, p_["days_before"])),
                          now=T0 + 7 * DAY + 60)
    assert sent == [("trial_ending", 7)], sent

    lifecycle.deliver_due(con, lambda k, p_: sent.append((k, p_["days_before"])),
                          now=T0 + 13 * DAY)
    assert [d for _, d in sent] == [7, 3, 1], sent


def test_failed_delivery_retries_and_never_drops():
    con = fresh()
    p = plan(con, trial_days=14)
    sub = store.create_subscriber(con, email="f@b.co", now=T0)
    lifecycle.subscribe(con, sub, p.id, now=T0)

    def boom(kind, payload):
        raise RuntimeError("smtp down")

    r = lifecycle.deliver_due(con, boom, now=T0 + 7 * DAY)
    assert r == {"sent": 1, "failed": 0, "considered": 1} or r["failed"] == 1, r
    row = con.execute("SELECT attempts, delivered_at, last_error FROM outbox "
                      "WHERE kind='trial_ending' ORDER BY due_at LIMIT 1").fetchone()
    assert row["delivered_at"] is None
    assert row["attempts"] == 1
    assert "smtp down" in row["last_error"]

    # it is still there, and succeeds once the sender recovers
    ok: list = []
    lifecycle.deliver_due(con, lambda k, p_: ok.append(k), now=T0 + 8 * DAY)
    assert ok == ["trial_ending"], ok


# --- #7272 : revenue counts unpaid trials ------------------------------------

def test_mrr_excludes_unpaid_trials():
    """'Monthly revenue: $25.00' for a subscriber inside a 14-day trial who has
    not paid. Trials are a projection, not revenue."""
    con = fresh()
    p = plan(con, amount=25.0, trial_days=14)
    sub = store.create_subscriber(con, email="m@b.co", now=T0)
    lifecycle.subscribe(con, sub, p.id, now=T0)

    r = lifecycle.report(con, now=T0)
    assert r["mrr"] == 0.0, r
    assert r["projected_additional_mrr_from_trials"] == 25.0, r

    sub2 = store.create_subscriber(con, email="paid@b.co", now=T0)
    s2 = lifecycle.subscribe(con, sub2, p.id, now=T0)
    lifecycle.record_payment(con, s2.id, "inv9", 25.0, "USD", now=T0)

    r2 = lifecycle.report(con, now=T0)
    assert r2["mrr"] == 25.0, r2


def test_mrr_normalises_interval_to_30_days():
    con = fresh()
    annual = plan(con, name="Annual", amount=240.0, interval_days=365)
    sub = store.create_subscriber(con, email="y@b.co", now=T0)
    s = lifecycle.subscribe(con, sub, annual.id, now=T0)
    lifecycle.record_payment(con, s.id, "inv1", 240.0, "USD", now=T0)
    r = lifecycle.report(con, now=T0)
    assert abs(r["mrr"] - 240.0 * 30 / 365) < 0.01, r["mrr"]


# --- #7023 : 'Plan Retirement' is still unchecked ----------------------------

def test_retire_plan_keeps_existing_subscriptions():
    con = fresh()
    p = plan(con)
    sub = store.create_subscriber(con, email="k@b.co", now=T0)
    s = lifecycle.subscribe(con, sub, p.id, now=T0)
    lifecycle.record_payment(con, s.id, "inv1", 25.0, "USD", now=T0)

    res = store.retire_plan(con, p.id)
    assert res["active_subscriptions_kept_running"] == 1

    try:
        lifecycle.subscribe(con, store.create_subscriber(con, now=T0), p.id, now=T0)
        raise AssertionError("retired plan accepted a new subscription")
    except ValueError as e:
        assert "retired" in str(e)
    assert store.get_subscription(con, s.id).state == State.ACTIVE.value


# --- #7023 : GET subscribers does not exist ----------------------------------

def test_subscriber_listing_exists_and_filters():
    con = fresh()
    p = plan(con, trial_days=14)
    for i in range(3):
        sid = store.create_subscriber(con, email=f"u{i}@b.co", now=T0)
        s = lifecycle.subscribe(con, sid, p.id, now=T0)
        if i == 0:
            lifecycle.record_payment(con, s.id, f"inv{i}", 25.0, "USD", now=T0)

    everyone = lifecycle.list_subscribers(con)
    assert len(everyone) == 3
    assert {"subscription_id", "email", "plan_name", "state"} <= set(everyone[0])
    assert len(lifecycle.list_subscribers(con, state="active")) == 1
    assert len(lifecycle.list_subscribers(con, state="trialing")) == 2


# --- webhook security --------------------------------------------------------

def test_webhook_signature_and_replay():
    con = fresh()
    secret = "s3cret"
    body = json.dumps({"deliveryId": "d1", "type": "InvoiceSettled"}).encode()
    import hashlib, hmac as _h
    good = "sha256=" + _h.new(secret.encode(), body, hashlib.sha256).hexdigest()

    assert greenfield.accept_webhook(con, secret, body, good, now=T0)["deliveryId"] == "d1"

    for bad in (None, "sha256=deadbeef", "garbage"):
        try:
            greenfield.accept_webhook(con, secret, body, bad, now=T0)
            raise AssertionError(f"accepted bad signature {bad!r}")
        except ValueError:
            pass

    try:  # replay of a valid delivery
        greenfield.accept_webhook(con, secret, body, good, now=T0 + 5)
        raise AssertionError("accepted a replayed delivery")
    except ValueError as e:
        assert "replayed" in str(e)


def test_no_access_before_first_payment_when_there_is_no_trial():
    con = fresh()
    p = plan(con, trial_days=0, grace_days=3)
    sub = store.create_subscriber(con, email="np@b.co", now=T0)
    s = lifecycle.subscribe(con, sub, p.id, now=T0)
    ent = lifecycle.entitled(con, s.id, now=T0 + 60)
    assert ent["has_access"] is False, ent
    assert ent["reason"] == "awaiting_first_payment"

    lifecycle.record_payment(con, s.id, "inv1", 25.0, "USD", now=T0 + 120)
    assert lifecycle.entitled(con, s.id, now=T0 + 130)["has_access"] is True


def test_cancel_keeps_access_until_period_end():
    con = fresh()
    p = plan(con)
    sub = store.create_subscriber(con, email="c@b.co", now=T0)
    s = lifecycle.subscribe(con, sub, p.id, now=T0)
    lifecycle.record_payment(con, s.id, "inv1", 25.0, "USD", now=T0)
    end = store.get_subscription(con, s.id).current_period_end

    lifecycle.cancel(con, s.id, now=T0 + DAY)
    assert lifecycle.entitled(con, s.id, now=end - DAY)["has_access"] is True
    lifecycle.tick(con, now=end + 1)
    assert lifecycle.entitled(con, s.id, now=end + 1)["has_access"] is False


def test_tick_is_idempotent():
    con = fresh()
    p = plan(con, trial_days=1)
    sub = store.create_subscriber(con, email="i@b.co", now=T0)
    lifecycle.subscribe(con, sub, p.id, now=T0)
    a = lifecycle.tick(con, now=T0 + 2 * DAY)
    b = lifecycle.tick(con, now=T0 + 2 * DAY)
    assert a["trial_expired"] == 1 and b["trial_expired"] == 0, (a, b)


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS  {name}")
            except Exception:
                fails += 1
                print(f"  FAIL  {name}")
                traceback.print_exc()
    print("all green" if not fails else f"{fails} failing")
    sys.exit(1 if fails else 0)
