"""hivepress-14 · 失败测甲：出库清空后正式冷位占用必须同步下降。

复现夹具（清空出库后占用仍不减）：
  桶已落冷位且持正式定级证，出库把桶内余量扣到 0（即清空）；
  旧实现只写 outbound_cuts + drum_units.residual_kg=0，
  cold_slot 与 cold_placements 仍在占位 → 账实错位。
本册锁死甲写法：正式出库与正式占用释放在同一数据库事务双写，
失败时两者同败，不出现半清。
"""
from __future__ import annotations

import pytest


def _active_placements(snap: dict, drum_id: int) -> list[dict]:
    return [
        p for p in snap["placements"] if p["drum_id"] == drum_id and not p.get("released_at")
    ]


def _drum(snap: dict, drum_id: int) -> dict:
    return next(d for d in snap["drums"] if d["id"] == drum_id)


def test_clear_writes_outbound_and_releases_slot_in_one_visible_state(
    client, auth, hp_chain, hp_snapshot
):
    """独核14：清空与释位同次可见，清空后占用必须下降。"""
    ctx = hp_chain(drum_id=1, kg=50.0, slot="C-A-01", tag="CLEAR1")

    cut = client.post(
        "/api/outbound",
        headers=auth,
        json={
            "cut_code": "OUT-CLEAR-1",
            "drum_id": ctx["drum_id"],
            "ticket_id": ctx["ticket_id"],
            "kg_out": ctx["kg"],
        },
    )
    assert cut.status_code == 200, cut.text
    assert cut.json()["cleared"] == 1

    snap = hp_snapshot()
    d = _drum(snap, ctx["drum_id"])
    assert abs(float(d["residual_kg"])) < 1e-9, "清空后桶内余量必须归零"
    assert d["status"] == "空桶"
    assert d["cold_slot"] == "", "清空后正式冷位占用必须同步释放"
    active = _active_placements(snap, ctx["drum_id"])
    assert active == [], "清空后 cold_placements 不得残留未释位占位"
    released = [
        p
        for p in snap["placements"]
        if p["drum_id"] == ctx["drum_id"] and p.get("released_at")
    ]
    assert len(released) == 1, "落过的冷位必须留下释位戳"
    assert released[0]["release_token"], "释位必须带令牌，便于对账"

    board = client.get("/api/dashboard", headers=auth).json()["cold"]
    assert board["slotted_drums"] == 0, "看板冷位占用须随清空下降"
    assert board["reconcile"]["ok"] is True


def test_clear_endpoint_requires_formal_ticket(client, auth, hp_chain):
    """清空属于正式出库，必须绑定合格正式证。"""
    ctx = hp_chain(drum_id=2, kg=30.0, slot="C-A-02", tag="CLEAR2")
    shadow = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": "G-SHADOW-C2", "fill_id": ctx["fill_id"], "as_shadow": True},
    )
    assert shadow.status_code == 200, shadow.text
    r = client.post(
        "/api/cold/clear",
        headers=auth,
        json={
            "cut_code": "OUT-SHADOW-C2",
            "drum_id": ctx["drum_id"],
            "ticket_id": shadow.json()["id"],
        },
    )
    assert r.status_code == 400
    assert "正式定级证" in r.json()["detail"]


def test_partial_cut_keeps_slot_occupied(client, auth, hp_chain, hp_snapshot):
    """未扣尽余量属部分出库，不得误释冷位。"""
    ctx = hp_chain(drum_id=3, kg=40.0, slot="C-A-03", tag="CLEAR3")
    r = client.post(
        "/api/outbound",
        headers=auth,
        json={
            "cut_code": "OUT-PART-3",
            "drum_id": ctx["drum_id"],
            "ticket_id": ctx["ticket_id"],
            "kg_out": 10.0,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["cleared"] == 0
    snap = hp_snapshot()
    d = _drum(snap, ctx["drum_id"])
    assert abs(float(d["residual_kg"]) - 30.0) < 1e-9
    assert d["cold_slot"] == ctx["slot"]
    assert [p["slot_code"] for p in _active_placements(snap, ctx["drum_id"])] == [ctx["slot"]]


def test_clear_failure_rolls_back_outbound_and_release(
    client, auth, hp_chain, hp_snapshot, monkeypatch
):
    """失败测甲：账实钉在双写落库，失败时出库与释位同败。"""
    ctx = hp_chain(drum_id=1, kg=45.0, slot="C-A-01", tag="CLEAR4")

    from backend import store

    def boom(*_a, **_k):
        raise RuntimeError("审计写口故障注入")

    monkeypatch.setattr(store, "write_journal", boom)
    r = client.post(
        "/api/cold/clear",
        headers=auth,
        json={
            "cut_code": "OUT-BOOM-4",
            "drum_id": ctx["drum_id"],
            "ticket_id": ctx["ticket_id"],
        },
    )
    assert r.status_code == 500, r.text

    # 同连接读（若未回滚会看到半清）与独立连接快照都必须保持原账。
    drums = client.get("/api/drums", headers=auth).json()
    d_api = next(d for d in drums if d["id"] == ctx["drum_id"])
    assert abs(float(d_api["residual_kg"]) - ctx["kg"]) < 1e-9, "失败后不得留下半清余量"
    assert d_api["cold_slot"] == ctx["slot"], "失败后正式占用不得被半释"

    snap = hp_snapshot()
    assert abs(float(_drum(snap, ctx["drum_id"])["residual_kg"]) - ctx["kg"]) < 1e-9
    active = _active_placements(snap, ctx["drum_id"])
    assert len(active) == 1 and active[0]["slot_code"] == ctx["slot"], (
        "失败后原占位必须完好，不得出现半清"
    )
    assert not any(p.get("released_at") for p in snap["placements"]), (
        "失败后不得落释位戳"
    )
    assert snap["cuts"] == [], "失败后正式出库区不得落单"
    assert client.get("/api/outbound", headers=auth).json() == []
