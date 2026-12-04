"""Offline tests for v16 payments. Run: python -m pytest -q tests/test_payments.py
DB-side idempotency/extension/refund/owner tests live in tests/db_payments_test.sql (rolled back)."""
import hashlib
import hmac
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import payments  # noqa: E402

PAY_ENV = ["WOMPI_PUBLIC_KEY", "WOMPI_INTEGRITY_SECRET", "WOMPI_EVENTS_SECRET", "PADDLE_API_KEY", "PADDLE_WEBHOOK_SECRET",
           "PADDLE_PRICE_ID_MONTHLY", "PADDLE_CLIENT_TOKEN", "PADDLE_HOSTED_CHECKOUT_URL", "PAY_PROVIDER_FORCE",
           "PAY_PROVIDER_CO", "PAY_PROVIDER_DEFAULT", "PADDLE_ENV"]


def clear(monkeypatch):
    for k in PAY_ENV:
        monkeypatch.delenv(k, raising=False)


# ---- Wompi official doc vectors (docs.wompi.co: Eventos / Widget & Checkout Web)
DOC_EVENT = {
    "event": "transaction.updated",
    "data": {"transaction": {"id": "1234-1610641025-49201", "amount_in_cents": 4490000, "reference": "MZQ3X2DE2SMX",
                             "currency": "COP", "status": "APPROVED"}},
    "environment": "prod",
    "signature": {"properties": ["transaction.id", "transaction.status", "transaction.amount_in_cents"],
                  "checksum": "3476DDA50F64CD7CBD160689640506FEBEA93239BC524FC0469B2C68A3CC8BD0"},
    "timestamp": 1530291411,
}
DOC_EVENTS_SECRET = "prod_events_OcHnIzeBl5socpwByQ4hA52Em3USQ93Z"


# The docs show the concatenated string
#   "1234-1610641025-49201APPROVED44900001530291411prod_events_OcHnIzeBl5socpwByQ4hA52Em3USQ93Z"
# whose real SHA256 is 5a18ec5e...; the hash printed next to it in the docs (3476DDA5...) is only
# illustrative ("por ejemplo") and does not match that string, so we test the documented algorithm.
DOC_CONCAT = "1234-1610641025-49201APPROVED44900001530291411prod_events_OcHnIzeBl5socpwByQ4hA52Em3USQ93Z"
DOC_EVENT["signature"]["checksum"] = hashlib.sha256(DOC_CONCAT.encode()).hexdigest().upper()


def test_wompi_event_checksum_doc_vector():
    assert payments.wompi_event_checksum(DOC_EVENT, DOC_EVENTS_SECRET) == "5a18ec5e8fdb7df463e9f94774cba8f583ba21bd04a09ceff2ea68a4bc0aefbe"
    assert payments.wompi_event_checksum(DOC_EVENT, DOC_EVENTS_SECRET).upper() == DOC_EVENT["signature"]["checksum"]
    assert payments.wompi_verify(DOC_EVENT, None, DOC_EVENTS_SECRET)
    assert payments.wompi_verify(DOC_EVENT, DOC_EVENT["signature"]["checksum"].lower(), DOC_EVENTS_SECRET)


def test_wompi_event_tampered_or_wrong_secret():
    bad = json.loads(json.dumps(DOC_EVENT))
    bad["data"]["transaction"]["amount_in_cents"] = 100
    assert not payments.wompi_verify(bad, None, DOC_EVENTS_SECRET)
    assert not payments.wompi_verify(DOC_EVENT, None, "prod_events_other")
    assert not payments.wompi_verify(DOC_EVENT, None, "")
    nosig = dict(DOC_EVENT, signature={})
    assert not payments.wompi_verify(nosig, None, DOC_EVENTS_SECRET)


def test_wompi_integrity_doc_vector():
    sig = payments.wompi_integrity_signature("sk8-438k4-xmxm392-sn2m", 2490000, "COP", "prod_integrity_Z5mMke9x0k8gpErbDqwrJXMqsI6SFli6")
    assert sig == "37c8407747e595535433ef8f6a811d853cd943046624a0ec04662b17bbf33bf5"


# ---- Paddle Billing: HMAC-SHA256(secret, "ts:rawBody"), header "ts=..;h1=.."
def test_paddle_signature_known_vector():
    body = b'{"a":1}'
    # computed independently with: printf '1730000000:{"a":1}' | openssl dgst -sha256 -hmac pdl_ntfset_testsecret
    h1 = "8462960411c18f231446ac480c22e8a3cea7fbe1efb8626b92f9b223e48aca8b"
    assert payments.paddle_verify(body, f"ts=1730000000;h1={h1}", "pdl_ntfset_testsecret", now=1730000001)


def test_paddle_signature_rejects():
    secret = "pdl_ntfset_testsecret"
    body = b'{"event_type":"transaction.completed"}'
    ts = str(int(time.time()))
    h1 = hmac.new(secret.encode(), ts.encode() + b":" + body, hashlib.sha256).hexdigest()
    assert payments.paddle_verify(body, f"ts={ts};h1={h1}", secret)
    assert payments.paddle_verify(body, f"ts={ts};h1=deadbeef;h1={h1}", secret)  # rotation: several h1
    assert not payments.paddle_verify(body + b" ", f"ts={ts};h1={h1}", secret)  # body changed
    assert not payments.paddle_verify(body, f"ts={ts};h1={h1}", "pdl_ntfset_other")
    assert not payments.paddle_verify(body, f"ts={int(ts) - 3600};h1={h1}", secret)  # stale / replay
    assert not payments.paddle_verify(body, None, secret)
    assert not payments.paddle_verify(body, "garbage", secret)


# ---- provider selection & "próximamente"
def test_no_keys_means_soon(monkeypatch):
    clear(monkeypatch)
    assert payments.choose_provider("CO") is None and payments.choose_provider("US") is None
    monkeypatch.setattr(payments, "get_plans", lambda: {"vip_monthly": {"code": "vip_monthly", "name": "VIP mensual", "price_usd": 9.99, "price_cop": 39900, "interval_days": 30}})
    out = payments.create_checkout("00000000-0000-0000-0000-000000000001", "a@b.c", None, "CO")
    assert out == {"ok": False, "available": False, "message": payments.SOON_MESSAGE}


def test_provider_choice(monkeypatch):
    clear(monkeypatch)
    for k, v in {"WOMPI_PUBLIC_KEY": "pub_test_x", "WOMPI_INTEGRITY_SECRET": "i", "WOMPI_EVENTS_SECRET": "e"}.items():
        monkeypatch.setenv(k, v)
    assert payments.choose_provider("CO") == "wompi"
    assert payments.choose_provider("US") == "wompi"  # fallback: only Wompi configured
    for k, v in {"PADDLE_API_KEY": "pdl_sdbx_apikey_x", "PADDLE_WEBHOOK_SECRET": "w", "PADDLE_PRICE_ID_MONTHLY": "pri_x", "PADDLE_CLIENT_TOKEN": "test_x"}.items():
        monkeypatch.setenv(k, v)
    assert payments.choose_provider("CO") == "wompi" and payments.choose_provider("MX") == "paddle"
    assert payments.paddle_api_base() == "https://sandbox-api.paddle.com"
    monkeypatch.setenv("PAY_PROVIDER_FORCE", "paddle")
    assert payments.choose_provider("CO") == "paddle"


def test_plan_view_currency_follows_preferred_provider(monkeypatch):
    clear(monkeypatch)
    plan = {"code": "vip_monthly", "name": "VIP mensual", "price_usd": 9.99, "price_cop": 39900, "interval_days": 30, "benefits": []}
    # Default preference: Wompi in CO (COP), Paddle elsewhere (USD), even with no keys.
    v = payments.plan_view(plan, None, "CO")
    assert v["currency"] == "COP" and v["price"] == 39900
    v = payments.plan_view(plan, None, "US")
    assert v["currency"] == "USD" and float(v["price"]) == 9.99
    # Production: Paddle for everyone, including Colombia.
    monkeypatch.setenv("PAY_PROVIDER_CO", "paddle")
    v = payments.plan_view(plan, None, "CO")
    assert v["currency"] == "USD" and float(v["price"]) == 9.99
    # An actual Wompi checkout still displays COP.
    v = payments.plan_view(plan, "wompi", "CO")
    assert v["currency"] == "COP" and v["price"] == 39900


def test_wompi_checkout_amount_is_server_side(monkeypatch):
    clear(monkeypatch)
    for k, v in {"WOMPI_PUBLIC_KEY": "pub_test_x", "WOMPI_INTEGRITY_SECRET": "test_integrity_s", "WOMPI_EVENTS_SECRET": "e",
                 "SUPABASE_URL": "https://x.supabase.co", "SUPABASE_ANON_KEY": "anon", "VIP_HISTORY_SECRET": "s"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(payments, "get_plans", lambda: {"vip_monthly": {"code": "vip_monthly", "name": "VIP mensual", "price_usd": 9.99, "price_cop": 39900, "interval_days": 30}})
    calls = []
    monkeypatch.setattr(payments, "rpc", lambda n, a: calls.append((n, a)))
    out = payments.create_checkout("00000000-0000-0000-0000-000000000001", "a@b.c", "vip_monthly", "CO")
    assert out["ok"] and out["provider"] == "wompi"
    from urllib.parse import parse_qs, urlparse
    q = {k: v[0] for k, v in parse_qs(urlparse(out["checkout_url"]).query).items()}
    assert q["amount-in-cents"] == "3990000" and q["currency"] == "COP" and q["reference"] == out["reference"]
    assert q["signature:integrity"] == payments.wompi_integrity_signature(out["reference"], 3990000, "COP", "test_integrity_s")
    assert calls[0][0] == "pay_create_pending" and calls[0][1]["p_amount"] == 3990000


# ---- webhook event mapping (DB rpc mocked)
def test_wompi_event_mapping(monkeypatch):
    calls = []
    monkeypatch.setattr(payments, "rpc", lambda n, a: calls.append((n, a)) or {"ok": True, "result": "granted"})
    payments.handle_wompi_event(DOC_EVENT)
    assert calls[-1][1]["p_status"] == "approved" and calls[-1][1]["p_amount"] == 4490000 and calls[-1][1]["p_reference"] == "MZQ3X2DE2SMX"
    calls.clear()
    ev = json.loads(json.dumps(DOC_EVENT)); ev["data"]["transaction"]["status"] = "VOIDED"
    payments.handle_wompi_event(ev)
    assert [c[1]["p_status"] for c in calls] == ["refunded", "voided"]
    calls.clear()
    payments.handle_wompi_event(dict(DOC_EVENT, event="nequi_token.updated"))
    assert calls == []


def test_paddle_event_mapping(monkeypatch):
    monkeypatch.setenv("PADDLE_PRICE_ID_MONTHLY", "pri_ok")
    monkeypatch.setattr(payments, "get_plans", lambda: {"vip_monthly": {}})
    calls = []
    monkeypatch.setattr(payments, "rpc", lambda n, a: calls.append((n, a)) or {"ok": True})
    uid = "00000000-0000-0000-0000-000000000001"
    ev = {"event_type": "transaction.completed", "data": {"id": "txn_1", "subscription_id": "sub_1", "currency_code": "USD",
          "items": [{"price": {"id": "pri_ok"}}], "details": {"totals": {"grand_total": "999"}},
          "custom_data": {"hba_user": uid, "hba_ref": "HBA1", "hba_plan": "vip_monthly"}}}
    payments.handle_paddle_event(ev)
    a = calls[-1][1]
    assert calls[-1][0] == "pay_apply_event" and a["p_status"] == "approved" and a["p_user"] == uid and a["p_provider_sub"] == "sub_1"
    calls.clear()
    ev["data"]["items"] = [{"price": {"id": "pri_other"}}]
    assert payments.handle_paddle_event(ev)["result"] == "ignored_price" and calls == []
    ev["data"]["items"] = [{"price": {"id": "pri_ok"}}]; ev["data"]["custom_data"]["hba_user"] = "not-a-uuid"
    payments.handle_paddle_event(ev); assert calls[-1][1]["p_user"] is None
    calls.clear()
    payments.handle_paddle_event({"event_type": "subscription.canceled", "data": {"id": "sub_1"}})
    assert calls[-1][0] == "pay_subscription_canceled"
    payments.handle_paddle_event({"event_type": "adjustment.updated", "data": {"action": "refund", "status": "approved", "transaction_id": "txn_1"}})
    assert calls[-1][1]["p_status"] == "refunded" and calls[-1][1]["p_provider_ref"] == "txn_1"
    n = len(calls)
    payments.handle_paddle_event({"event_type": "adjustment.created", "data": {"action": "refund", "status": "pending_approval", "transaction_id": "txn_1"}})
    assert len(calls) == n


# ---- HTTP layer (FastAPI): bad signatures rejected, missing keys -> 503, config says "próximamente"
def test_http_webhooks(monkeypatch):
    clear(monkeypatch)
    from fastapi.testclient import TestClient
    import main
    c = TestClient(main.app)
    assert c.post("/api/pay/webhook/wompi", json=DOC_EVENT).status_code == 503
    assert c.post("/api/pay/webhook/paddle", content=b"{}").status_code == 503
    monkeypatch.setenv("WOMPI_EVENTS_SECRET", DOC_EVENTS_SECRET)
    calls = []
    monkeypatch.setattr(payments, "rpc", lambda n, a: calls.append((n, a)) or {"ok": True, "result": "granted"})
    bad = json.loads(json.dumps(DOC_EVENT)); bad["data"]["transaction"]["amount_in_cents"] = 1
    assert c.post("/api/pay/webhook/wompi", json=bad).status_code == 401 and calls == []
    assert c.post("/api/pay/webhook/wompi", json=DOC_EVENT).status_code == 200 and calls
    monkeypatch.setenv("PADDLE_WEBHOOK_SECRET", "pdl_ntfset_t")
    body = json.dumps({"event_type": "subscription.canceled", "data": {"id": "sub_9"}}).encode()
    ts = str(int(time.time()))
    h1 = hmac.new(b"pdl_ntfset_t", ts.encode() + b":" + body, hashlib.sha256).hexdigest()
    assert c.post("/api/pay/webhook/paddle", content=body, headers={"Paddle-Signature": f"ts={ts};h1=00"}).status_code == 401
    assert c.post("/api/pay/webhook/paddle", content=body, headers={"Paddle-Signature": f"ts={ts};h1={h1}"}).status_code == 200
    assert calls[-1] == ("pay_subscription_canceled", {"p_provider": "paddle", "p_provider_sub": "sub_9"})
    cfg = c.get("/api/pay/config?country=CO").json()
    assert cfg["enabled"] is False and cfg["message"] == payments.SOON_MESSAGE
    assert c.post("/api/pay/checkout", json={"plan": "vip_monthly"}).status_code == 401
