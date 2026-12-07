import base64
import dataclasses

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import get_settings
from app.main import create_app


@pytest.fixture
def client(tmp_path):
    s = dataclasses.replace(get_settings(), database_url=f"sqlite:///{(tmp_path / 'api.db').as_posix()}",
                            auto_validate_on_startup=False)
    app = create_app(s, start_services=False)
    with TestClient(app) as c:
        yield c


def _seed(client):
    from tests.test_db import open_one

    repo = client.app.state.ctx.repo
    sig, trade, st = open_one(repo)
    repo.apply_trade_update(sig["id"], trade["id"], st, st.on_price(116.0, st.entry_time + 3_600_000))
    return sig


def test_index_and_status(client):
    assert client.get("/").status_code == 200
    assert client.get("/sw.js").headers["content-type"].startswith("application/javascript")
    r = client.get("/api/status").json()
    assert r["settings"]["symbols"]
    assert r["open_trades"] == 0


def test_signal_endpoints(client):
    sig = _seed(client)
    lst = client.get("/api/signals").json()
    assert lst[0]["id"] == sig["id"] and lst[0]["status"] == "TP3_HIT"
    d = client.get(f"/api/signals/{sig['id']}").json()
    assert d["trade"]["exit_reason"] == "TP3"
    assert client.get("/api/signals/999").status_code == 404


def test_history_analytics_exports(client):
    _seed(client)
    h = client.get("/api/trades/history?symbol=BTC/USDT").json()
    assert h["total"] == 1
    a = client.get("/api/analytics").json()
    assert a["summary"]["trades"] == 1 and a["summary"]["net_pnl"] > 0
    assert len(a["equity_curve"]) == 1
    csv = client.get("/api/export/trades.csv")
    assert csv.status_code == 200 and "attachment" in csv.headers["content-disposition"]
    assert client.get("/api/export/signals.json").json()[0]["symbol"] == "BTC/USDT"


def test_websocket_snapshot_and_test_notification(client):
    with client.websocket_connect("/ws") as ws:
        snap = ws.receive_json()
        assert snap["type"] == "snapshot" and "trades" in snap
        assert client.post("/api/notifications/test").json()["sent"] == 1
        msg = ws.receive_json()
        assert msg["type"] == "trade_event" and msg["test"] is True
        ws.send_json({"action": "ping"})
        assert ws.receive_json()["type"] == "pong"


def test_config_override_validation(client):
    repo = client.app.state.ctx.repo
    c = repo.upsert_config("BTC/USDT", "15m", "confluence_v1", {}, False, "x", {}, {}, {})
    assert client.post(f"/api/configs/{c['id']}/override", json={"override": "yes"}).status_code == 400
    r = client.post(f"/api/configs/{c['id']}/override", json={"override": True}).json()
    assert r["is_live"] is True


def test_dashboard_auth_basic_and_session(tmp_path):
    s = dataclasses.replace(
        get_settings(),
        database_url=f"sqlite:///{(tmp_path / 'auth.db').as_posix()}",
        auto_validate_on_startup=False,
        auth_username="trader",
        auth_password="s3cret-password",
    )
    app = create_app(s, start_services=False)
    with TestClient(app) as c:
        assert c.get("/api/health").status_code == 200
        page = c.get("/")
        assert page.status_code == 200 and "Sign in" in page.text

        unauth = c.get("/api/status")
        assert unauth.status_code == 401
        assert "Basic" in unauth.headers.get("www-authenticate", "")

        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws"):
                pass

        token = base64.b64encode(b"trader:s3cret-password").decode("ascii")
        headers = {"Authorization": f"Basic {token}"}
        assert c.get("/api/status", headers=headers).status_code == 200
        assert "Crypto Signal Engine" in c.get("/", headers=headers).text
        with c.websocket_connect("/ws", headers=headers) as ws:
            assert ws.receive_json()["type"] == "snapshot"

        assert c.post("/login", json={"username": "trader", "password": "wrong"}).status_code == 401
        login_res = c.post("/login", json={"username": "trader", "password": "s3cret-password"})
        assert login_res.status_code == 200
        assert c.get("/api/status").status_code == 200
        with c.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "snapshot"

        assert c.post("/logout").status_code == 200
        assert c.get("/api/status").status_code == 401
