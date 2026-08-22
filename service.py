"""HTTP service + scheduler daemon. Stdlib only.

  python service.py serve   --db subs.sqlite --port 8081
  python service.py worker  --db subs.sqlite     # tick + deliver, every 60s

Endpoints
  POST /webhooks/btcpay                     verified BTCPay webhook sink
  POST /v1/plans                            create a plan
  POST /v1/subscribers                      create a subscriber
  POST /v1/subscriptions                    subscribe
  POST /v1/subscriptions/{id}/cancel        cancel (immediate=true to revoke now)
  GET  /v1/entitlement?subscription_id=...  THE access check your app calls
  GET  /v1/subscribers[?state=active]       the listing BTCPay #7023 still lacks
  GET  /v1/report                           MRR that excludes unpaid trials
  GET  /healthz                             surfaces the silent failures
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import greenfield
import lifecycle
import store

WEBHOOK_SECRET = os.environ.get("BTCPAY_WEBHOOK_SECRET", "")
NOTIFY_URL = os.environ.get("NOTIFY_WEBHOOK_URL", "")  # where reminders go out


def default_sender(kind: str, payload: dict) -> None:
    """Ship the notification somewhere real.

    Deliberately a webhook rather than SMTP: you already have delivery
    infrastructure, and an outbound HTTP POST is trivially testable. Anything
    that raises here is retried with backoff and never dropped.
    """
    if not NOTIFY_URL:
        print(f"[notify:{kind}] {json.dumps(payload)}", flush=True)
        return
    body = json.dumps({"kind": kind, "payload": payload}).encode()
    req = urllib.request.Request(
        NOTIFY_URL, data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        if r.status >= 300:
            raise RuntimeError(f"notify endpoint returned {r.status}")


def healthz(con) -> dict:
    """The check that catches what BTCPay fails silently on."""
    unlinked = store.unlinked_subscribers(con)
    dead = lifecycle.dead_letters(con)
    pending = con.execute(
        "SELECT COUNT(*) FROM outbox WHERE delivered_at IS NULL AND due_at <= ?",
        (int(time.time()),)
    ).fetchone()[0]
    problems = []
    if unlinked:
        problems.append(f"{len(unlinked)} active subscriber(s) not linked to a "
                        f"BTCPay user — they will 404 on the billing page (#7097)")
    if dead:
        problems.append(f"{len(dead)} notification(s) exhausted their retries")
    if pending > 50:
        problems.append(f"{pending} notifications overdue — is the worker running?")
    return {
        "ok": not problems,
        "problems": problems,
        "unlinked_subscribers": unlinked,
        "dead_letters": len(dead),
        "overdue_notifications": pending,
    }


def make_handler(db_path: str):
    class H(BaseHTTPRequestHandler):
        server_version = "btcpay-subs/0.1"

        def _send(self, obj, code=200):
            body = json.dumps(obj, indent=2).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> bytes:
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def log_message(self, *_):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            con = store.connect(db_path)
            try:
                if u.path == "/healthz":
                    h = healthz(con)
                    return self._send(h, 200 if h["ok"] else 503)
                if u.path == "/v1/entitlement":
                    sid = q.get("subscription_id", [None])[0]
                    if not sid:
                        return self._send({"error": "subscription_id required"}, 400)
                    return self._send(lifecycle.entitled(con, sid))
                if u.path == "/v1/subscribers":
                    return self._send(lifecycle.list_subscribers(
                        con, q.get("state", [None])[0],
                        int(q.get("limit", ["200"])[0]),
                        int(q.get("offset", ["0"])[0])))
                if u.path == "/v1/report":
                    return self._send(lifecycle.report(con))
                return self._send({"error": "not found"}, 404)
            except Exception as e:
                return self._send({"error": str(e)}, 500)
            finally:
                con.close()

        def do_POST(self):
            u = urlparse(self.path)
            raw = self._body()
            con = store.connect(db_path)
            try:
                if u.path == "/webhooks/btcpay":
                    if not WEBHOOK_SECRET:
                        return self._send(
                            {"error": "BTCPAY_WEBHOOK_SECRET is not set; refusing "
                                      "to accept unverified webhooks"}, 503)
                    try:
                        event = greenfield.accept_webhook(
                            con, WEBHOOK_SECRET, raw, self.headers.get("BTCPAY-SIG"))
                    except ValueError as e:
                        return self._send({"error": str(e)}, 400)
                    return self._send(greenfield.handle_event(con, event))

                data = json.loads(raw or b"{}")

                if u.path == "/v1/plans":
                    p = store.create_plan(
                        con, data["name"], data["amount"],
                        data.get("interval_days", 30), data.get("currency", "USD"),
                        data.get("trial_days", 0), data.get("grace_days", 3),
                        data.get("features"))
                    return self._send(p.__dict__, 201)

                if u.path == "/v1/subscribers":
                    sid = store.create_subscriber(
                        con, data.get("email"), data.get("btcpay_user_id"),
                        data.get("external_ref"), data.get("metadata"))
                    return self._send({"subscriber_id": sid}, 201)

                if u.path == "/v1/subscriptions":
                    s = lifecycle.subscribe(con, data["subscriber_id"], data["plan_id"])
                    return self._send(s.to_dict(), 201)

                if u.path.endswith("/cancel") and u.path.startswith("/v1/subscriptions/"):
                    sub_id = u.path.split("/")[3]
                    s = lifecycle.cancel(con, sub_id,
                                         immediate=bool(data.get("immediate")))
                    return self._send(s.to_dict())

                return self._send({"error": "not found"}, 404)
            except (lifecycle.AmountError, ValueError, KeyError) as e:
                return self._send({"error": str(e)}, 400)
            except Exception as e:
                return self._send({"error": str(e)}, 500)
            finally:
                con.close()

    return H


def worker(db_path: str, interval: int = 60) -> None:
    print(f"[btcpay-subs] worker every {interval}s on {db_path}", flush=True)
    while True:
        try:
            con = store.connect(db_path)
            moved = lifecycle.tick(con)
            sent = lifecycle.deliver_due(con, default_sender)
            if any(moved.values()) or sent["sent"] or sent["failed"]:
                print(f"[btcpay-subs] {moved} | {sent}", flush=True)
            con.close()
        except Exception as e:
            print(f"[btcpay-subs] worker error: {e}", flush=True)
        time.sleep(interval)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    db = os.environ.get("SUBS_DB", "subs.sqlite")
    if "--db" in sys.argv:
        db = sys.argv[sys.argv.index("--db") + 1]
    if cmd == "worker":
        worker(db)
    else:
        port = 8081
        if "--port" in sys.argv:
            port = int(sys.argv[sys.argv.index("--port") + 1])
        store.connect(db).close()
        print(f"[btcpay-subs] http://127.0.0.1:{port} (db={db})", flush=True)
        ThreadingHTTPServer(("127.0.0.1", port), make_handler(db)).serve_forever()
