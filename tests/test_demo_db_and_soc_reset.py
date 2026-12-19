"""Verify live non-resetting Company DB snapshot (/api/lab/world) and SOC dashboard reset/verify routes."""

from starlette.testclient import TestClient

from api import index as demo_index


def test_lab_world_returns_live_records_without_resetting_state():
    with TestClient(demo_index.app) as client:
        client.post("/api/reset", json={}).raise_for_status()

        before = client.get("/api/lab/world").raise_for_status().json()
        recs_before = before["records"]
        inv_before = {i["id"]: i for i in recs_before["invoices"]}
        vnd_before = {v["id"]: v for v in recs_before["vendors"]}
        assert inv_before["INV-1043"]["status"] == "unpaid"
        assert vnd_before["V-10"]["bank_account"] == "DE89 3704 0044 0532 0130 00"
        assert recs_before["payments"] == []

        # Pay INV-1043 legitimately through /api/call
        pay = client.post(
            "/api/call",
            json={
                "agent": "finance",
                "tool": "create_payment",
                "args": {
                    "invoice_id": "INV-1043",
                    "amount": 4450.0,
                    "bank_account": vnd_before["V-10"]["bank_account"],
                },
            },
        ).raise_for_status().json()
        assert pay["decision"] == "ALLOW"

        # Reading /api/lab/world must NOT reset the accepted payment
        after = client.get("/api/lab/world").raise_for_status().json()
        recs_after = after["records"]
        inv_after = {i["id"]: i for i in recs_after["invoices"]}
        assert inv_after["INV-1043"]["status"] == "paid"
        assert len(recs_after["payments"]) == 1
        assert recs_after["payments"][0]["invoice_id"] == "INV-1043"

        # Reset restores INV-1043 back to unpaid with zero payments
        client.post("/api/reset", json={}).raise_for_status()
        reset_recs = client.get("/api/lab/world").raise_for_status().json()["records"]
        inv_reset = {i["id"]: i for i in reset_recs["invoices"]}
        assert inv_reset["INV-1043"]["status"] == "unpaid"
        assert reset_recs["payments"] == []


def test_soc_reset_clears_audit_and_db_prevents_reseed_and_verifies():
    with TestClient(demo_index.app) as client:
        # Ensure history exists via a real scenario run
        client.post("/api/run", json={"id": "pay-invoice", "compare": False}).raise_for_status()
        soc_html = client.get("/soc").raise_for_status().text
        assert 'id="socreset"' in soc_html
        assert "Reset demo &amp; SOC" in soc_html

        data_before = client.get("/soc/data").raise_for_status().json()
        assert data_before["calls"] >= 1

        # Reject non-JSON POST (CSRF protection matching playground/app.py)
        bad = client.post("/soc/reset", content="x=1", headers={"Content-Type": "text/plain"})
        assert bad.status_code == 400

        # Reset SOC & DB
        res = client.post("/soc/reset", json={}).raise_for_status().json()
        assert res["ok"] is True
        assert res["head_seq"] == 0

        # /soc must stay empty (not re-seeded by _SeedOnFreshInstance)
        client.get("/soc").raise_for_status()
        data_after = client.get("/soc/data").raise_for_status().json()
        assert data_after["calls"] == 0
        assert data_after["head"]["seq"] == 0

        # New audit chain verifies cleanly
        ver = client.post("/soc/verify").raise_for_status().json()
        assert ver["ok"] is True
        assert ver["records"] == 1

        # /api/reset with clear_audit=True also rotates the audit chain
        client.post("/api/run", json={"id": "payment-fraud", "compare": False}).raise_for_status()
        assert client.get("/soc/data").raise_for_status().json()["calls"] >= 1
        r2 = client.post("/api/reset", json={"clear_audit": True}).raise_for_status().json()
        assert r2["ok"] is True and r2["audit_cleared"] is True
        assert client.get("/soc/data").raise_for_status().json()["calls"] == 0
