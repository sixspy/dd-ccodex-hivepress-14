"""hivepress-14 · 争用失败测：清空释位令牌。

并发双请求清空同一桶冷位：只允许一方赢令牌，
败方占用不得半清且出库正式区同败（不得落已清空却仍占位的半清行）。
"""
from __future__ import annotations

import threading

from backend import store


def test_clear_slot_token_allows_single_winner(client, auth, hp_chain, hp_snapshot):
    """并发双请求：胜方清空+释位，败方回滚，最终账实一致。"""
    ctx = hp_chain(drum_id=1, kg=60.0, slot="C-A-01", tag="RACE1")

    from backend import cold_flow

    results: list[dict] = []
    barrier = threading.Barrier(2)

    def worker(tag: str) -> None:
        barrier.wait()
        try:
            results.append(
                cold_flow.clear_slot(
                    store.bootstrap(),
                    cut_code=f"OUT-RACE-{tag}",
                    drum_id=ctx["drum_id"],
                    ticket_id=ctx["ticket_id"],
                    actor="keeper",
                )
            )
        except Exception as e:  # noqa: BLE001 - 败方异常即收集
            results.append({"error": type(e).__name__, "detail": str(e)})

    threads = [threading.Thread(target=worker, args=("A",)), threading.Thread(target=worker, args=("B",))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    winners = [r for r in results if "error" not in r]
    losers = [r for r in results if "error" in r]
    assert len(winners) == 1, f"清空释位令牌须单胜，实际={results}"
    assert len(losers) == 1

    snap = hp_snapshot()
    cuts = [c for c in snap["cuts"] if c["drum_id"] == ctx["drum_id"]]
    assert len(cuts) == 1, "败方出库正式区不得落单"
    actives = [p for p in snap["placements"] if p["drum_id"] == ctx["drum_id"] and not p.get("released_at")]
    assert actives == [], "胜方释位后不得留占位"
    d = next(x for x in snap["drums"] if x["id"] == ctx["drum_id"])
    assert abs(float(d["residual_kg"])) < 1e-9
    assert d["cold_slot"] == ""

    board = client.get("/api/dashboard", headers=auth).json()["cold"]
    assert board["reconcile"]["ok"] is True, "争用后对账不得留半清"


def test_race_failure_is_all_or_nothing(client, auth, hp_chain, hp_snapshot):
    """账号争用失败：败方清空与释位同败，桶与占位保持原账。"""
    ctx = hp_chain(drum_id=2, kg=30.0, slot="C-A-02", tag="RACE2")

    from backend import cold_flow
    from fastapi import HTTPException

    # 先由另一账号占住令牌锁，keeper 争用必败。
    conn = store.bootstrap()
    from backend import mutex

    mutex.acquire(conn, f"clear:drum:{ctx['drum_id']}", "viewer")
    try:
        try:
            cold_flow.clear_slot(
                store.bootstrap(),
                cut_code="OUT-RACE-L",
                drum_id=ctx["drum_id"],
                ticket_id=ctx["ticket_id"],
                actor="keeper",
            )
            raised = False
        except HTTPException:
            raised = True
        assert raised, "争用令牌失败须抛错而不是半写"
    finally:
        mutex.release(conn, f"clear:drum:{ctx['drum_id']}", "viewer")
        conn.close()

    snap = hp_snapshot()
    assert snap["cuts"] == [], "败方出库正式区须同败"
    d = next(x for x in snap["drums"] if x["id"] == ctx["drum_id"])
    assert abs(float(d["residual_kg"]) - ctx["kg"]) < 1e-9
    assert d["cold_slot"] == ctx["slot"]
    actives = [p for p in snap["placements"] if p["drum_id"] == ctx["drum_id"] and not p.get("released_at")]
    assert len(actives) == 1
    board = client.get("/api/dashboard", headers=auth).json()["cold"]
    assert board["reconcile"]["ok"] is True
