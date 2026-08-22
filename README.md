# btcpay-subs

A subscription lifecycle service that sits beside BTCPay Server: it owns the
state machine, the renewal clock, the reminder outbox and the access check, and
uses BTCPay only for invoices and webhooks.

## What breaks

BTCPay's Subscriptions feature is the only in-product recurring path — Payment
Requests are one-shot — and its lifecycle work (expiry, reminders, date
arithmetic, revenue reporting, subscriber listing) has been reported broken
repeatedly, with parts of it still unbuilt on BTCPay's own tracking issue.

## The specific reports

Every row was checked against the live issue on 2026-08-22. **Status matters:
most of these were fixed.** This project is not a claim that BTCPay is broken
today; it is a lifecycle you run yourself, with a regression test named for each
failure below.

| # | Reported | Status | What this project does |
|---|---|---|---|
| [#7055](https://github.com/btcpayserver/btcpayserver/issues/7055) | Reminder emails do not send automatically at the configured date; manual send works. (@NowStrongPassword, v2.3.1) | **closed / completed** 2025-12-31 | Reminders are rows in a persisted outbox with a dedupe key, claimed once, retried with exponential backoff. A restart cannot lose one; a double run cannot duplicate one. |
| [#7097](https://github.com/btcpayserver/btcpayserver/issues/7097) | Invited user with an expired subscription keeps dashboard and app access, and gets a 404 on Manage Billing. Reporter's diagnosis: user and subscriber created but never linked. (@golyalpha, v2.3.2) | **closed / completed** 2026-01-11 | Access is computed from state and clock on every call — there is no `is_active` column to go stale. The BTCPay user link is an explicit column, and unlinked subscribers are listed in `/healthz`. |
| [#7148](https://github.com/btcpayserver/btcpayserver/issues/7148) | Subscriber-portal test buttons move the next-charge date backwards; "Move to expired" set it to today. (@Ou7law007, v2.3.3) | **closed / completed** 2026-01-29 | The store rejects any write that rewinds `current_period_end`. Period arithmetic is anchored to the previous period end, so a late payment neither gains nor loses days. |
| [#7196](https://github.com/btcpayserver/btcpayserver/issues/7196) | New user, email confirmed, active trial — cannot log in. (@Technomad41, v2.3.4) | **closed / completed** 2026-03-10 | Not addressed. This project does not touch BTCPay authentication. Listed because it is part of the same lifecycle cluster. |
| [#7272](https://github.com/btcpayserver/btcpayserver/issues/7272) | Monthly revenue counts a subscriber who is inside an unpaid 14-day trial. (@boo9ie, v2.3.6) | **closed / completed** 2026-04-01 | `GET /v1/report` counts MRR only from subscriptions with at least one settled invoice. Trial value is reported separately and labelled a projection. |
| [#7499](https://github.com/btcpayserver/btcpayserver/issues/7499) | Server settings → Manage Billing returns 404 on v2.4.2. (@TChukwuleta) | **open** | Same 404 as #7097, reported seven months after #7097 was closed as completed. Nothing here fixes BTCPay's page; the billing state your app needs is available from this service instead. |
| [#7023](https://github.com/btcpayserver/btcpayserver/issues/7023) | BTCPay's own tracking issue. Still unchecked: `GET subscribers`, subscriber migration, Plan Retirement, Reports, customer logs, and every subscriber-portal renewal-payment option. Its Customers section reads in full: "Need more thought about integrating customers features." (@NicolasDorier) | **open** | Provides `GET /v1/subscribers`, `GET /v1/report`, and `retire_plan()`. Does not provide migration, portal payment options, or customer logs. |

## What this does not do

- **It is not a BTCPay plugin and does not patch BTCPay.** It runs as a separate
  process and talks to Greenfield over HTTP.
- **It does not fix any of the bugs above inside BTCPay.** Five of them are
  already closed as completed upstream. #7499 is open and this project does not
  fix it — it gives you a billing state that does not depend on that page.
- **It does not handle authentication or login** (#7196). Your app decides what
  to do with the entitlement answer.
- **It does not do zero-amount / store-minimum invoice validation as an upstream
  workaround.** It validates that an amount is numeric, finite and positive
  before advancing a period, which is ordinary input validation. The store
  minimum belongs in BTCPay's Greenfield request construction, not here.
- **No Lightning-specific handling, no proration, no dunning, no metered
  billing, no tax.**
- **No migration from BTCPay's own subscriber records.** You start fresh.
- **SQLite, single node, one worker.** No clustering. The outbox is claimed with
  a single-writer assumption; do not run two workers against one database.
- **The HTTP server binds 127.0.0.1 and has no authentication.** Put it behind
  something, or keep it on localhost.

## Install and run

No dependencies — standard library only.

Verified on **Python 3.9.2** and **Python 3.12.3**. Nothing older than 3.9
has been tested, and versions between those two were not tested individually.

```bash
git clone https://github.com/MinakiLabs/btcpay-subs.git
cd btcpay-subs
python3 test_lifecycle.py
```

Run it:

```bash
export BTCPAY_WEBHOOK_SECRET='paste-the-secret-btcpay-shows-you'
export NOTIFY_WEBHOOK_URL='https://example.com/hook'   # optional; logs to stdout if unset

python3 service.py serve  --db subs.sqlite --port 8081 &
python3 service.py worker --db subs.sqlite &
```

Create a plan, a subscriber, and a subscription:

```bash
curl -s -X POST localhost:8081/v1/plans \
  -d '{"name":"Pro","amount":25,"interval_days":30,"trial_days":14,"features":["api"]}'

curl -s -X POST localhost:8081/v1/subscribers -d '{"email":"a@example.com"}'

curl -s -X POST localhost:8081/v1/subscriptions \
  -d '{"subscriber_id":"sub_...","plan_id":"plan_..."}'
```

The first two calls return the `plan_...` and `sub_...` ids you paste into the
third. The third returns the `sb_...` subscription id.

The one call your application makes:

```bash
curl -s 'localhost:8081/v1/entitlement?subscription_id=sb_...'
```

```json
{"has_access": true, "reason": "trial", "features": ["api"],
 "state": "trialing", "expires_at": 1788616863}
```

In BTCPay, add a webhook pointing at `http://your-host:8081/webhooks/btcpay`
and paste the same secret you exported. The service refuses unsigned or
replayed deliveries.

## States

```
trialing  --ends, paid------> active        active   --cancels----> canceled
          --ends, unpaid----> expired       canceled --period end-> expired
active    --period ends-----> past_due      past_due --paid-------> active
                                            past_due --grace out--> expired
```

`expired` is the only state that revokes. `past_due` grants access only if an
invoice has ever settled, so a never-paid signup gets nothing while a customer
three days late keeps working.

## Health

`GET /healthz` returns 503 when it finds subscribers with no linked BTCPay user,
notifications that exhausted their retries, or a backed-up outbox (meaning the
worker is not running).

A brand-new install returns **503**, because the subscriber you just created has
no `btcpay_user_id` yet. That is the check working — it is the condition behind
the #7097 404. Pass `btcpay_user_id` when creating a subscriber, or call
`store.link_btcpay_user()`, and it goes green.

## Tests

```bash
python3 test_lifecycle.py
```

17 tests, stdlib `assert`, no test runner needed. Each one is named for the
behaviour it protects.

## Unofficial

This is not affiliated with, endorsed by, or supported by BTCPay Server. It is a
third-party tool that uses the public Greenfield API. Issue numbers are cited to
identify specific reports, not to imply any relationship with the project or its
maintainers.

MIT licensed.
