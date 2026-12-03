#!/usr/bin/env python3
"""hivepress-14 并发双请求脚本：清空释位令牌争用。

用法：
  python3 scripts/race_hp_f14_clear.py            # 默认起两个线程互撞
  python3 scripts/race_hp_f14_clear.py --rounds 5 # 连撞多轮

以独立库运行：脚本先建种子，再并发调用 cold_flow.clear_slot，
检查是否单胜、败方出库与释位同败、最终无半清。
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def seed_chain(db_path: str) -> dict:
    from backend import store

    conn = store.bootstrap(Path(db_path))
    from backend import identity, optics_stub, humid_stub

    identity.ensure_demo_staff(conn)
    optics_stub.ensure(conn)
    opts = optics_stub.patch_state(conn, True, 81.5, "keeper")
    humid_stub.ensure(conn)
    humid_stub.patch_state(conn, True, 52.0, "keeper")
    conn.commit()

    from backend import colony_flow, extract_flow, drum_flow, grade_flow

    supers = colony_flow.list_supers(conn, 2)
    session = extract_flow.open_session(
        conn,
        session_code="EX-RACE",
        colony_id=2,
        super_ids=[supers[0]["id"]],
        note="race",
        actor="keeper",
    )
    fill = drum_flow.draft_fill(
        conn,
        fill_code="F-RACE",
        session_id=session["id"],
        drum_id=1,
        kg_filled=60.0,
        as_shadow=False,
        actor="keeper",
    )
    extract_flow.close_session(conn, session["id"], "keeper")
    fill = drum_flow.seal_fill(conn, fill["id"], "keeper")
    grade_flow.capture_sample(
        conn, fill_id=fill["id"], moisture_pct=17.5, brix=81.0, actor="keeper"
    )
    ticket = grade_flow.issue_ticket(
        conn, ticket_code="G-RACE", fill_id=fill["id"], as_shadow=False, actor="keeper"
    )
    drum_flow.place_cold(conn, 1, "C-A-01", fill["id"], "keeper")
    conn.commit()
    conn.close()
    return {"drum_id": 1, "ticket_id": ticket["id"]}


def snapshot(db_path: str) -> dict:
    from backend import store

    conn = store.open_db(Path(db_path))
    try:
        return {
            "drum": dict(conn.execute("SELECT * FROM drum_units WHERE id=1").fetchone()),
            "cuts": [
                dict(r)
                for r in conn.execute("SELECT * FROM outbound_cuts WHERE drum_id=1").fetchall()
            ],
            "placements": [
                dict(r)
                for r in conn.execute("SELECT * FROM cold_placements WHERE drum_id=1").fetchall()
            ],
        }
    finally:
        conn.close()


def one_round(db_path: str, ctx: dict) -> dict:
    from backend import store
    from backend import cold_flow

    results: list[dict] = []
    barrier = threading.Barrier(2)

    def worker(tag: str) -> None:
        barrier.wait()
        try:
            results.append(
                cold_flow.clear_slot(
                    store.bootstrap(Path(db_path)),
                    cut_code=f"OUT-RACE-{tag}",
                    drum_id=ctx["drum_id"],
                    ticket_id=ctx["ticket_id"],
                    actor="keeper",
                )
            )
        except Exception as e:  # noqa: BLE001
            results.append({"error": type(e).__name__, "detail": str(e)})

    ts = [threading.Thread(target=worker, args=("A",)), threading.Thread(target=worker, args=("B",))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    snap = snapshot(db_path)
    ok_single_winner = sum(1 for r in results if "error" not in r) == 1
    ok_cuts = len(snap["cuts"]) == 1
    ok_slot = snap["drum"]["cold_slot"] == ""
    ok_residual = abs(float(snap["drum"]["residual_kg"])) < 1e-9
    ok_no_active = all(p.get("released_at") for p in snap["placements"])
    ok = all([ok_single_winner, ok_cuts, ok_slot, ok_residual, ok_no_active])
    return {
        "round_ok": ok,
        "results": results,
        "cuts": len(snap["cuts"]),
        "cold_slot": snap["drum"]["cold_slot"],
        "residual": snap["drum"]["residual_kg"],
        "active_placements": sum(1 for p in snap["placements"] if not p.get("released_at")),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=3)
    args = ap.parse_args()
    all_ok = True
    for i in range(args.rounds):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "race.db")
            ctx = seed_chain(db_path)
            out = one_round(db_path, ctx)
            all_ok = all_ok and out["round_ok"]
            print(f"round {i + 1}: ok={out['round_ok']} cuts={out['cuts']} "
                  f"cold_slot={out['cold_slot']!r} residual={out['residual']} "
                  f"active_placements={out['active_placements']}")
            if not out["round_ok"]:
                print("  results:", out["results"])
    print("ALL_OK" if all_ok else "FAILED")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
