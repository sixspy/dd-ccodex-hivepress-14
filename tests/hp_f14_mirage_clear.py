"""hivepress-14 · 失败测乙：冷库出库页不得把「半清」映成收工假绿。

复现：桶已清空（余量归零）但冷位仍占，旧页面照常渲染「冷位记录 · 落位成功」，
把账实错位伪装成正常收工。本册锁死：出库页须显式暴露对账错位，
不得只显示「冷库已释」的收工提示。
"""
from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COLD_PAGE = ROOT / "frontend" / "cold.html"


def test_half_clear_is_exposed_not_disguised_as_done(
    client, auth, hp_chain, hp_force_half_clear
):
    """清空后占用不减 = 半清，看板与页面数据都必须见红。"""
    ctx = hp_chain(drum_id=1, kg=50.0, slot="C-A-01", tag="MIRAGE1")
    # 直接改库制造半清：余量归零，冷位与占位仍在。
    hp_force_half_clear(ctx["drum_id"])

    board = client.get("/api/dashboard", headers=auth).json()["cold"]
    assert board["slotted_drums"] == 1, "半清时冷位占用仍是 1"
    reconcile = board["reconcile"]
    assert reconcile["ok"] is False, "半清必须被对账判红"
    assert reconcile["half_clear"] == 1
    assert reconcile["reasons"], "须给出错位原因，不得静默"

    placements = client.get("/api/cold/placements", headers=auth).json()
    p = next(p for p in placements if p["drum_id"] == ctx["drum_id"])
    assert p["status"] == "半清", "占位行须标半清，不得显示正常"
    assert p["cleared"] is True
    assert p["released"] is False

    drums = client.get("/api/drums", headers=auth).json()
    d = next(x for x in drums if x["id"] == ctx["drum_id"])
    assert d["cold_slot"] == ctx["slot"], "半清保留占位（用于对账暴露）"


def test_cold_page_has_reconcile_surface_guard():
    """页面必须渲染对账红榜；禁止只改「冷库已释」提示。"""
    html = COLD_PAGE.read_text(encoding="utf-8")
    assert "/api/cold/reconcile" in html, "页面须读取对账接口"
    assert "半清" in html, "页面须显式显示半清错位"
    assert "占位" in html, "页面须显示占位与释位的账实对照"
    # 不允许出现「已释」而无对账护栏的收工假绿文案。
    assert "冷库已释" not in html, "禁止以收工假绿文案收尾"


def test_reconcile_endpoint_reports_clean_after_proper_clear(
    client, auth, hp_chain
):
    """正确清空后对账转绿，不是靠隐藏错位。"""
    ctx = hp_chain(drum_id=2, kg=40.0, slot="C-A-02", tag="MIRAGE2")
    r = client.post(
        "/api/cold/clear",
        headers=auth,
        json={
            "cut_code": "OUT-MIRAGE-2",
            "drum_id": ctx["drum_id"],
            "ticket_id": ctx["ticket_id"],
        },
    )
    assert r.status_code == 200, r.text
    board = client.get("/api/dashboard", headers=auth).json()["cold"]
    assert board["reconcile"]["ok"] is True
    assert board["reconcile"]["half_clear"] == 0
    assert board["slotted_drums"] == 0
