"""BTCPay Greenfield client + webhook verification.

Two jobs:
  1. Create invoices for a subscription, with the amount validated first.
  2. Verify inbound webhooks properly: constant-time HMAC, plus replay
     rejection, which the BTCPay docs do not require and most integrations skip.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request

from lifecycle import validate_amount


class BTCPayError(RuntimeError):
    pass


class Greenfield:
    def __init__(self, base_url: str, api_key: str, store_id: str,
                 timeout: int = 30):
        self.base = base_url.rstrip("/")
        self.store_id = store_id
        self.timeout = timeout
        self._headers = {
            "Authorization": f"token {api_key}",
            "Content-Type": "application/json",
        }

    def _req(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"{self.base}{path}", data=data, headers=self._headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raise BTCPayError(f"{method} {path} -> {e.code}: {e.read()[:400]!r}") from e
        except urllib.error.URLError as e:
            raise BTCPayError(f"cannot reach BTCPay at {self.base}: {e}") from e

    # -- invoices -------------------------------------------------------------

    def create_invoice(self, amount, currency: str, subscription_id: str,
                       subscriber_email: str | None = None,
                       plan_id: str | None = None,
                       expiry_minutes: int = 60,
                       redirect_url: str | None = None) -> dict:
        """Create an invoice for a subscription. The amount is validated first."""
        amt = validate_amount(amount, currency, plan_id)
        payload = {
            "amount": str(amt),
            "currency": currency,
            "metadata": {
                "subscriptionId": subscription_id,
                "planId": plan_id,
                "buyerEmail": subscriber_email,
                "source": "btcpay-subs",
            },
            "checkout": {
                "expirationMinutes": expiry_minutes,
                "redirectURL": redirect_url,
            },
        }
        return self._req("POST", f"/api/v1/stores/{self.store_id}/invoices", payload)

    def get_invoice(self, invoice_id: str) -> dict:
        return self._req("GET", f"/api/v1/stores/{self.store_id}/invoices/{invoice_id}")

    def health(self) -> dict:
        return self._req("GET", "/api/v1/health")


# --- webhook verification ----------------------------------------------------

def verify_signature(secret: str, raw_body: bytes, sig_header: str | None) -> bool:
    """BTCPay sends `BTCPAY-SIG: sha256=<hex>` over the raw request body.

    Note `compare_digest` — a naive `==` leaks the correct prefix through timing
    and is the single most common mistake in webhook handlers.
    """
    if not sig_header:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    provided = sig_header.split("=", 1)[1] if "=" in sig_header else sig_header
    return hmac.compare_digest(expected, provided.strip())


def accept_webhook(con, secret: str, raw_body: bytes, sig_header: str | None,
                   now: int | None = None) -> dict:
    """Verify, reject replays, and return the parsed event.

    Raises ValueError on anything suspicious. Replay rejection matters because
    an attacker who captures one valid `InvoiceSettled` delivery could otherwise
    extend a subscription indefinitely by re-POSTing it.
    """
    now = now or int(time.time())
    if not verify_signature(secret, raw_body, sig_header):
        raise ValueError("bad or missing BTCPAY-SIG")
    event = json.loads(raw_body)
    delivery_id = event.get("deliveryId") or event.get("originalDeliveryId")
    if not delivery_id:
        raise ValueError("webhook has no deliveryId; refusing (cannot dedupe)")
    try:
        con.execute("INSERT INTO webhook_seen (delivery_id, at) VALUES (?,?)",
                    (delivery_id, now))
        con.commit()
    except Exception:
        raise ValueError(f"replayed webhook delivery {delivery_id}")
    return event


def handle_event(con, event: dict, now: int | None = None) -> dict:
    """Map a BTCPay webhook onto a state transition."""
    import lifecycle

    now = now or int(time.time())
    kind = event.get("type")
    invoice_id = event.get("invoiceId")
    meta = event.get("metadata") or {}
    subscription_id = meta.get("subscriptionId")

    if not subscription_id:
        return {"ignored": True, "reason": "no subscriptionId in invoice metadata",
                "type": kind, "invoice": invoice_id}

    if kind in ("InvoiceSettled", "InvoicePaymentSettled"):
        amount = meta.get("amount") or event.get("amount")
        currency = meta.get("currency") or event.get("currency") or "USD"
        if amount is None:
            return {"ignored": True, "reason": "settled event carried no amount",
                    "invoice": invoice_id}
        try:
            lifecycle.record_payment(con, subscription_id, invoice_id,
                                     float(amount), currency, now)
        except lifecycle.AmountError as exc:
            # The settled event carried an amount we will not act on. Record it
            # and refuse to extend the period rather than guessing.
            from store import log_event
            log_event(con, subscription_id, "invoice.rejected_bad_amount",
                      {"invoice": invoice_id, "error": str(exc)}, now)
            con.commit()
            return {"rejected": True, "reason": str(exc), "invoice": invoice_id}
        return {"ok": True, "action": "period_advanced", "invoice": invoice_id}

    if kind in ("InvoiceExpired", "InvoiceInvalid"):
        from store import log_event
        log_event(con, subscription_id, f"invoice.{kind.lower()}",
                  {"invoice": invoice_id}, now)
        con.commit()
        return {"ok": True, "action": "logged", "invoice": invoice_id}

    return {"ignored": True, "reason": f"unhandled type {kind}"}
