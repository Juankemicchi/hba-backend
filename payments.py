"""v16: provider-agnostic VIP payments (Wompi for Colombia, Paddle Billing elsewhere).

Everything is read from env vars (Render). When a provider's keys are missing the
checkout answers "pagos próximamente" and never crashes. Prices always come from the
Supabase `plans` table (server-side); client amounts are never used.

Env vars (no secrets in the repo):
  PAY_PROVIDER_CO        default "wompi"   provider for Colombian visitors
  PAY_PROVIDER_DEFAULT   default "paddle"  provider for everyone else
  PAY_PROVIDER_FORCE     optional          force one provider for all visitors
  PAY_SITE_URL           default https://www.hbabetting.com
  PAY_DB_SECRET          optional; defaults to VIP_HISTORY_SECRET (secret for the DB payment RPCs)
  WOMPI_PUBLIC_KEY       pub_test_... (sandbox) / pub_prod_...
  WOMPI_INTEGRITY_SECRET test_integrity_... / prod_integrity_...
  WOMPI_EVENTS_SECRET    test_events_... / prod_events_...
  PADDLE_API_KEY         pdl_sdbx_apikey_... / pdl_live_apikey_...
  PADDLE_WEBHOOK_SECRET  pdl_ntfset_... (notification destination secret)
  PADDLE_PRICE_ID_MONTHLY pri_...
  PADDLE_CLIENT_TOKEN    test_... / live_... (public, for Paddle.js on the payment page)
  PADDLE_ENV             "sandbox" or "production" (auto from the API key prefix if unset)
  PADDLE_HOSTED_CHECKOUT_URL optional https://pay.paddle.io/checkout/hsc_... (hosted checkout)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Any, Optional
from urllib.parse import urlencode

import requests

SOON_MESSAGE = "Pagos disponibles muy pronto"
DEFAULT_PLAN = "vip_monthly"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
PADDLE_TOLERANCE = int(os.getenv("PADDLE_SIG_TOLERANCE", "300"))


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def site_url() -> str:
    return (_env("PAY_SITE_URL") or "https://www.hbabetting.com").rstrip("/")


def db_secret() -> str:
    return _env("PAY_DB_SECRET") or _env("VIP_HISTORY_SECRET")


# ---------------------------------------------------------------- provider config
def wompi_ready() -> bool:
    return bool(_env("WOMPI_PUBLIC_KEY") and _env("WOMPI_INTEGRITY_SECRET") and _env("WOMPI_EVENTS_SECRET"))


def wompi_sandbox() -> bool:
    return _env("WOMPI_PUBLIC_KEY").startswith("pub_test_")


def paddle_ready() -> bool:
    return bool(_env("PADDLE_API_KEY") and _env("PADDLE_WEBHOOK_SECRET") and _env("PADDLE_PRICE_ID_MONTHLY")
                and (_env("PADDLE_CLIENT_TOKEN") or _env("PADDLE_HOSTED_CHECKOUT_URL")))


def paddle_sandbox() -> bool:
    env = _env("PADDLE_ENV").lower()
    if env:
        return env != "production"
    return "sdbx" in _env("PADDLE_API_KEY")


def paddle_api_base() -> str:
    return "https://sandbox-api.paddle.com" if paddle_sandbox() else "https://api.paddle.com"


READY = {"wompi": wompi_ready, "paddle": paddle_ready}


def preferred_provider(country: Optional[str]) -> str:
    """Provider we intend to use for this visitor, even if keys are not configured yet."""
    forced = _env("PAY_PROVIDER_FORCE").lower()
    if forced in READY:
        return forced
    cc = (country or "").strip().upper()[:2]
    preferred = (_env("PAY_PROVIDER_CO") or "wompi").lower() if cc == "CO" else (_env("PAY_PROVIDER_DEFAULT") or "paddle").lower()
    return preferred if preferred in READY else "paddle"


def choose_provider(country: Optional[str]) -> Optional[str]:
    forced = _env("PAY_PROVIDER_FORCE").lower()
    if forced in READY:
        return forced if READY[forced]() else None
    preferred = preferred_provider(country)
    if READY[preferred]():
        return preferred
    for name, ready in READY.items():
        if ready():
            return name
    return None


def db_ready() -> bool:
    return bool(_env("SUPABASE_URL") and _env("SUPABASE_ANON_KEY") and db_secret())


# ---------------------------------------------------------------- signatures (pure, unit-tested)
def wompi_integrity_signature(reference: str, amount_in_cents: int, currency: str, secret: str, expiration: str = "") -> str:
    """Wompi Web Checkout integrity: SHA256(reference + amountInCents + currency [+ expirationTime] + integritySecret)."""
    raw = f"{reference}{int(amount_in_cents)}{currency}{expiration}{secret}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _dig(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def wompi_event_checksum(event: dict, secret: str) -> Optional[str]:
    """Wompi events: SHA256(values of signature.properties (paths inside data) + timestamp + events secret)."""
    sig = event.get("signature") or {}
    props = sig.get("properties")
    ts = event.get("timestamp", sig.get("timestamp"))
    data = event.get("data") or {}
    if not isinstance(props, list) or ts is None:
        return None
    parts = []
    for p in props:
        v = _dig(data, str(p))
        parts.append("" if v is None else (str(v).lower() if isinstance(v, bool) else str(v)))
    raw = "".join(parts) + str(int(ts)) + secret
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def wompi_verify(event: dict, header_checksum: Optional[str], secret: str) -> bool:
    if not secret or not isinstance(event, dict):
        return False
    expected = wompi_event_checksum(event, secret)
    provided = (header_checksum or (event.get("signature") or {}).get("checksum") or "").strip()
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected.lower(), provided.lower())


def paddle_verify(raw_body: bytes, header: Optional[str], secret: str, now: Optional[float] = None,
                  tolerance: int = PADDLE_TOLERANCE) -> bool:
    """Paddle Billing: header 'ts=<unix>;h1=<hex>' (h1 may repeat); HMAC-SHA256(secret, f'{ts}:{raw_body}')."""
    if not secret or not header:
        return False
    ts = None
    sigs = []
    for part in header.split(";"):
        k, _, v = part.strip().partition("=")
        if k == "ts":
            ts = v.strip()
        elif k == "h1":
            sigs.append(v.strip())
    if not ts or not sigs or not ts.isdigit():
        return False
    if tolerance and abs((now if now is not None else time.time()) - int(ts)) > tolerance:
        return False
    signed = ts.encode() + b":" + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s.lower()) for s in sigs)


# ---------------------------------------------------------------- Supabase helpers
def _sb(method: str, path: str, body: Any = None, token: Optional[str] = None, params: Optional[dict] = None):
    url = _env("SUPABASE_URL").rstrip("/")
    anon = _env("SUPABASE_ANON_KEY")
    headers = {"apikey": anon, "Authorization": f"Bearer {token or anon}", "Content-Type": "application/json"}
    return requests.request(method, f"{url}{path}", headers=headers, json=body, params=params, timeout=15)


_plans_cache: dict = {"t": 0.0, "rows": {}}


def get_plans() -> dict:
    if time.time() - _plans_cache["t"] < 60 and _plans_cache["rows"]:
        return _plans_cache["rows"]
    rows = {}
    try:
        r = _sb("GET", "/rest/v1/plans", params={"select": "code,name,price_usd,price_cop,interval_days,benefits", "active": "eq.true"})
        if r.status_code < 400:
            rows = {p["code"]: p for p in (r.json() or [])}
    except Exception:
        rows = {}
    if rows:
        _plans_cache.update(t=time.time(), rows=rows)
    return rows


def rpc(name: str, args: dict) -> Any:
    body = dict(args)
    body["p_secret"] = db_secret()
    r = _sb("POST", f"/rest/v1/rpc/{name}", body=body)
    if r.status_code >= 400:
        raise RuntimeError(f"rpc {name} failed ({r.status_code})")
    try:
        return r.json()
    except Exception:
        return None


def plan_view(plan: dict, provider: Optional[str], country: Optional[str]) -> dict:
    # Currency follows the provider that will charge (or is intended to). Paddle-only shows USD, including in CO.
    billing = provider or preferred_provider(country)
    cop = billing == "wompi"
    return {
        "code": plan["code"],
        "name": plan["name"],
        "interval_days": plan["interval_days"],
        "benefits": plan.get("benefits") or [],
        "currency": "COP" if cop else "USD",
        "price": int(plan["price_cop"]) if cop else float(plan["price_usd"]),
        "price_cop": int(plan["price_cop"]),
        "price_usd": float(plan["price_usd"]),
    }


def pay_config(country: Optional[str]) -> dict:
    provider = choose_provider(country) if db_ready() else None
    plans = get_plans()
    plan = plans.get(DEFAULT_PLAN) or next(iter(plans.values()), None)
    out = {"enabled": bool(provider and plan), "provider": provider,
           "sandbox": (wompi_sandbox() if provider == "wompi" else paddle_sandbox() if provider == "paddle" else None),
           "message": None if provider else SOON_MESSAGE,
           "plan": plan_view(plan, provider, country) if plan else None}
    if provider == "paddle" and _env("PADDLE_CLIENT_TOKEN"):
        out["paddle_client_token"] = _env("PADDLE_CLIENT_TOKEN")  # public client-side token
    return out


def new_reference() -> str:
    return "HBA" + time.strftime("%y%m%d") + secrets.token_hex(8).upper()


# ---------------------------------------------------------------- checkout
def create_checkout(user_id: str, email: Optional[str], plan_code: Optional[str], country: Optional[str]) -> dict:
    provider = choose_provider(country) if db_ready() else None
    plans = get_plans()
    plan = plans.get(plan_code or DEFAULT_PLAN)
    if not provider or not plan:
        return {"ok": False, "available": False, "message": SOON_MESSAGE}
    ref = new_reference()
    ret = f"{site_url()}/?pay=return&provider={provider}&ref={ref}"
    if provider == "wompi":
        amount = int(plan["price_cop"]) * 100
        rpc("pay_create_pending", {"p_user": user_id, "p_provider": "wompi", "p_plan": plan["code"], "p_reference": ref,
                                   "p_amount": amount, "p_currency": "COP"})
        params = {
            "public-key": _env("WOMPI_PUBLIC_KEY"),
            "currency": "COP",
            "amount-in-cents": str(amount),
            "reference": ref,
            "signature:integrity": wompi_integrity_signature(ref, amount, "COP", _env("WOMPI_INTEGRITY_SECRET")),
            "redirect-url": ret,
        }
        if email:
            params["customer-data:email"] = email
        return {"ok": True, "available": True, "provider": "wompi", "reference": ref,
                "checkout_url": "https://checkout.wompi.co/p/?" + urlencode(params)}
    # paddle
    rpc("pay_create_pending", {"p_user": user_id, "p_provider": "paddle", "p_plan": plan["code"], "p_reference": ref,
                               "p_amount": None, "p_currency": "USD"})
    body: dict = {
        "items": [{"price_id": _env("PADDLE_PRICE_ID_MONTHLY"), "quantity": 1}],
        "custom_data": {"hba_user": user_id, "hba_ref": ref, "hba_plan": plan["code"]},
    }
    hosted = _env("PADDLE_HOSTED_CHECKOUT_URL")
    if not hosted:
        body["checkout"] = {"url": f"{site_url()}/?pay=paddle"}
    r = requests.post(f"{paddle_api_base()}/transactions", json=body, timeout=20,
                      headers={"Authorization": f"Bearer {_env('PADDLE_API_KEY')}", "Content-Type": "application/json"})
    if r.status_code >= 400:
        raise RuntimeError(f"paddle transaction failed ({r.status_code})")
    data = (r.json() or {}).get("data") or {}
    txn = data.get("id")
    if hosted:
        sep = "&" if "?" in hosted else "?"
        url = f"{hosted}{sep}transaction_id={txn}"
    else:
        url = ((data.get("checkout") or {}).get("url")) or f"{site_url()}/?pay=paddle&_ptxn={txn}"
    return {"ok": True, "available": True, "provider": "paddle", "reference": ref, "transaction_id": txn, "checkout_url": url}


# ---------------------------------------------------------------- webhooks
WOMPI_STATUS = {"APPROVED": "approved", "DECLINED": "declined", "VOIDED": "voided", "ERROR": "error"}


def handle_wompi_event(event: dict) -> dict:
    if event.get("event") != "transaction.updated":
        return {"ok": True, "result": "ignored_event"}
    tx = (event.get("data") or {}).get("transaction") or {}
    status = WOMPI_STATUS.get(str(tx.get("status") or "").upper())
    if not status:
        return {"ok": True, "result": "ignored_status"}
    return apply_wompi_tx(tx, status)


def apply_wompi_tx(tx: dict, status: str) -> dict:
    if status == "voided":
        # A voided (annulled) transaction that had been approved is treated as a refund.
        rpc("pay_apply_event", {"p_provider": "wompi", "p_provider_ref": str(tx.get("id")), "p_reference": tx.get("reference"),
                                "p_status": "refunded"})
    raw = {k: tx.get(k) for k in ("id", "reference", "status", "amount_in_cents", "currency", "payment_method_type", "created_at", "finalized_at")}
    return rpc("pay_apply_event", {
        "p_provider": "wompi", "p_provider_ref": str(tx.get("id")), "p_reference": tx.get("reference"),
        "p_status": status, "p_amount": tx.get("amount_in_cents"), "p_currency": tx.get("currency"),
        "p_paid_at": tx.get("finalized_at") if status == "approved" else None, "p_raw": raw,
    })


def wompi_fetch_tx(tx_id: str) -> Optional[dict]:
    base = "https://sandbox.wompi.co" if wompi_sandbox() else "https://production.wompi.co"
    if not re.fullmatch(r"[0-9A-Za-z\-]{6,64}", tx_id or ""):
        return None
    r = requests.get(f"{base}/v1/transactions/{tx_id}", timeout=15)
    if r.status_code >= 400:
        return None
    return (r.json() or {}).get("data")


def _paddle_price_ids() -> set:
    raw = ",".join([_env("PADDLE_PRICE_ID_MONTHLY"), _env("PADDLE_PRICE_IDS_EXTRA")])
    return {p.strip() for p in raw.split(",") if p.strip()}


def handle_paddle_event(event: dict) -> dict:
    etype = event.get("event_type") or ""
    data = event.get("data") or {}
    if etype == "transaction.completed":
        items = data.get("items") or []
        price_ids = {((it.get("price") or {}).get("id") or it.get("price_id")) for it in items}
        if not price_ids & _paddle_price_ids():
            return {"ok": True, "result": "ignored_price"}
        cd = data.get("custom_data") or {}
        uid = str(cd.get("hba_user") or "")
        totals = (data.get("details") or {}).get("totals") or {}
        raw = {"id": data.get("id"), "status": data.get("status"), "subscription_id": data.get("subscription_id"),
               "origin": data.get("origin"), "currency_code": data.get("currency_code"), "grand_total": totals.get("grand_total")}
        return rpc("pay_apply_event", {
            "p_provider": "paddle", "p_provider_ref": data.get("id"), "p_reference": cd.get("hba_ref"),
            "p_status": "approved", "p_amount": totals.get("grand_total"), "p_currency": data.get("currency_code"),
            "p_user": uid if UUID_RE.match(uid) else None, "p_plan": cd.get("hba_plan") if cd.get("hba_plan") in get_plans() else None,
            "p_provider_sub": data.get("subscription_id"), "p_paid_at": data.get("billed_at"), "p_raw": raw,
        })
    if etype == "subscription.canceled":
        return rpc("pay_subscription_canceled", {"p_provider": "paddle", "p_provider_sub": data.get("id")})
    if etype in ("adjustment.created", "adjustment.updated"):
        if data.get("action") in ("refund", "chargeback", "chargeback_reverse") and data.get("status") == "approved" \
                and data.get("action") != "chargeback_reverse" and data.get("transaction_id"):
            return rpc("pay_apply_event", {"p_provider": "paddle", "p_provider_ref": data.get("transaction_id"),
                                           "p_reference": None, "p_status": "refunded"})
        return {"ok": True, "result": "ignored_adjustment"}
    return {"ok": True, "result": "ignored_event"}


# ---------------------------------------------------------------- status
def my_status(user_token: str) -> dict:
    st = {}
    try:
        r = _sb("POST", "/rest/v1/rpc/my_vip_status", body={}, token=user_token)
        st = r.json() if r.status_code < 400 else {}
    except Exception:
        st = {}
    last = None
    try:
        r = _sb("GET", "/rest/v1/payments", token=user_token,
                params={"select": "reference,provider,status,plan_code,paid_at,vip_until,created_at", "order": "created_at.desc", "limit": "1"})
        rows = r.json() if r.status_code < 400 else []
        last = rows[0] if rows else None
    except Exception:
        last = None
    return {"is_vip": bool(st.get("is_vip")), "lifetime": bool(st.get("lifetime")), "vip_until": st.get("vip_until"), "last_payment": last}


def owns_reference(user_token: str, reference: str) -> bool:
    try:
        r = _sb("GET", "/rest/v1/payments", token=user_token, params={"select": "reference", "reference": f"eq.{reference}", "limit": "1"})
        return r.status_code < 400 and bool(r.json())
    except Exception:
        return False
