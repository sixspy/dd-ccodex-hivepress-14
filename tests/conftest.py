"""测试夹具：独立临时库；hivepress-14 复现链路支撑。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test_hivepress.db"
    monkeypatch.setenv("HIVEPRESS_DB", str(db_path))
    # 强制重载连接
    import app as app_mod
    import backend.identity as identity

    app_mod._CONN = None
    identity._TOKENS.clear()
    with TestClient(app_mod.app) as c:
        yield c
    app_mod._CONN = None
    identity._TOKENS.clear()


@pytest.fixture()
def auth(client):
    r = client.post("/api/login", json={"login_name": "keeper", "password": "hive-demo"})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _prep_humid_optics(client, auth):
    assert (
        client.patch(
            "/api/stubs/humid", headers=auth, json={"linked": True, "last_rh": 52}
        ).status_code
        == 200
    )
    assert (
        client.patch(
            "/api/stubs/optics", headers=auth, json={"linked": True, "last_brix": 81.5}
        ).status_code
        == 200
    )


@pytest.fixture()
def hp_chain(client, auth):
    """搭出「落冷位 → 桶内有蜜 → 持正式证」的可清空链路。"""

    def _build(*, drum_id: int = 1, kg: float = 50.0, slot: str = "C-A-01", tag: str = "CLEAR"):
        _prep_humid_optics(client, auth)
        supers = client.get("/api/supers?colony_id=2", headers=auth).json()
        assert supers
        sid = supers[0]["id"]
        r = client.post(
            "/api/sessions",
            headers=auth,
            json={
                "session_code": f"EX-{tag}",
                "colony_id": 2,
                "super_ids": [sid],
                "note": "hivepress-14",
            },
        )
        assert r.status_code == 200, r.text
        session_id = r.json()["id"]

        r = client.post(
            "/api/fills",
            headers=auth,
            json={
                "fill_code": f"F-{tag}",
                "session_id": session_id,
                "drum_id": drum_id,
                "kg_filled": kg,
                "as_shadow": False,
            },
        )
        assert r.status_code == 200, r.text
        fill_id = r.json()["id"]

        assert client.post(f"/api/sessions/{session_id}/close", headers=auth).status_code == 200
        assert client.post(f"/api/fills/{fill_id}/seal", headers=auth).status_code == 200

        r = client.post(
            "/api/samples",
            headers=auth,
            json={"fill_id": fill_id, "moisture_pct": 17.5, "brix": 81.0},
        )
        assert r.status_code == 200, r.text

        r = client.post(
            "/api/grades",
            headers=auth,
            json={"ticket_code": f"G-{tag}", "fill_id": fill_id, "as_shadow": False},
        )
        assert r.status_code == 200, r.text
        ticket_id = r.json()["id"]

        r = client.post(
            "/api/cold/place",
            headers=auth,
            json={"drum_id": drum_id, "slot_code": slot, "fill_id": fill_id},
        )
        assert r.status_code == 200, r.text

        return {
            "drum_id": drum_id,
            "kg": kg,
            "slot": slot,
            "session_id": session_id,
            "fill_id": fill_id,
            "ticket_id": ticket_id,
        }

    return _build


@pytest.fixture()
def hp_snapshot(client):
    """以单个库连接在一次读事务内取「清空 + 释位」快照，检验同次可见。"""
    from backend import store

    def _snap():
        conn = store.open_db(store.resolve_db())
        try:
            conn.execute("BEGIN")
            drums = store.fetchall(
                conn,
                "SELECT id, residual_kg, cold_slot, status FROM drum_units ORDER BY id",
            )
            placements = store.fetchall(
                conn,
                "SELECT id, drum_id, slot_code, released_at, release_token FROM cold_placements ORDER BY id",
            )
            cuts = store.fetchall(conn, "SELECT id, drum_id, kg_out FROM outbound_cuts ORDER BY id")
            conn.execute("COMMIT")
            return {"drums": drums, "placements": placements, "cuts": cuts}
        finally:
            conn.close()

    return _snap


@pytest.fixture()
def hp_force_half_clear(client):
    """直接改库制造「已清空但冷位仍占」的半清错位，供对账假绿测试。"""
    from backend import store

    def _force(drum_id: int):
        conn = store.open_db(store.resolve_db())
        try:
            conn.execute(
                "UPDATE drum_units SET residual_kg=0, status='空桶' WHERE id=?", (drum_id,)
            )
            conn.commit()
        finally:
            conn.close()

    return _force
