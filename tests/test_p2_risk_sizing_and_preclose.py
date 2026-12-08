"""P2 单元测试：双硬止损线（结构低点×0.98 + 刀哥 -7%/-9.5%）、凯利/台费仓位上限与 14:35 尾盘巡检。"""

from __future__ import annotations

from datetime import datetime

import pytest

import modules.daily_selection_report as dsr
from modules.daily_report_html import render_report
from modules.preclose_check import classify_preclose_action, format_preclose_markdown, run_preclose_check
from modules.risk_sizing import compute_dual_stop_loss, compute_kelly_position_cap


def _sample_bars() -> list[dict]:
    rows = [
        {"trade_date": f"202611{i + 1:02d}", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.0, "vol": 100_000.0}
        for i in range(15)
    ]
    # 关键起涨阳 K（+4.5%，低点 9.80）
    rows.append({"trade_date": "20261202", "open": 9.90, "high": 10.50, "low": 9.80, "close": 10.45, "vol": 180_000.0})
    # 随后温和缩量回踩收在 10.20
    rows.append({"trade_date": "20261203", "open": 10.40, "high": 10.45, "low": 10.15, "close": 10.20, "vol": 90_000.0})
    return rows


def test_compute_dual_stop_loss_uses_key_bar_low_and_daoge_levels():
    rows = _sample_bars()
    ds = compute_dual_stop_loss(rows, yellow_line=9.60)
    assert ds["key_bar_date"] == "20261202"
    assert ds["key_bar_kind"] == "关键阳K"
    assert ds["key_bar_low"] == 9.80
    assert ds["structure_stop"] == round(9.80 * 0.98, 2)  # 9.60
    assert ds["hard_stop_half"] == round(10.20 * 0.93, 2)  # 9.49
    assert ds["hard_stop_clear"] == round(10.20 * 0.905, 2)  # 9.23
    assert ds["primary_stop"] == ds["structure_stop"]  # 结构止损 9.60 紧于 -7% 9.49
    assert ds["breached"] == []


def test_compute_dual_stop_loss_detects_hard_breach_against_entry_price():
    rows = _sample_bars()
    rows[-1]["close"] = 9.00  # 相对买入价 10.0 跌 10%，触发 -9.5% 清仓线和结构止损
    ds = compute_dual_stop_loss(rows, entry_price=10.0)
    assert any("-9.5%清仓线" in b for b in ds["breached"])
    assert any("跌破结构止损" in b for b in ds["breached"])


def test_kelly_position_cap_respects_table_fee_amv_gate_and_flaw_penalty():
    open_cap = compute_kelly_position_cap(
        stop_loss_pct=7.0,
        target_gain_pct=21.0,  # b = 3.0
        win_rate=0.55,
        table_fee_pct=1.5,
        amv_gate_level="OPEN",
        flaw_penalty=0,
    )
    # 全凯利 = (0.55*3 - 0.45)/3 = 40%, 半凯利 = 20%; 台费上限 = 1.5/7 = 21.43% -> 取 20.0%
    assert open_cap["half_kelly_pct"] == pytest.approx(20.0, abs=0.1)
    assert open_cap["table_fee_cap_pct"] == pytest.approx(21.43, abs=0.1)
    assert open_cap["suggested_cap_pct"] == pytest.approx(20.0, abs=0.1)

    caution_cap = compute_kelly_position_cap(
        stop_loss_pct=7.0,
        target_gain_pct=21.0,
        win_rate=0.55,
        table_fee_pct=1.5,
        amv_gate_level="CAUTION",
        flaw_penalty=15,
    )
    # 0.5x (CAUTION) * 0.75x (15分瑕疵) = 0.375x -> 20 * 0.375 = 7.5%
    assert caution_cap["suggested_cap_pct"] == pytest.approx(7.5, abs=0.1)

    closed_cap = compute_kelly_position_cap(
        stop_loss_pct=7.0,
        target_gain_pct=21.0,
        win_rate=0.55,
        table_fee_pct=1.5,
        amv_gate_level="CLOSED",
    )
    assert closed_cap["suggested_cap_pct"] == 0.0
    assert "空头禁开新仓" in closed_cap["summary"]


def test_classify_preclose_action_prioritizes_sell_fly_buy_watch():
    sell_act, sell_reasons = classify_preclose_action(
        {"close": 9.5, "yellow": 9.8, "sells_today": ["S1"], "brick_action": "止损"},
        is_holding=True,
        amv_gate_level="OPEN",
    )
    assert sell_act == "SELL"
    assert len(sell_reasons) >= 2

    fly_act, fly_reasons = classify_preclose_action(
        {"close": 11.0, "yellow": 9.5, "flyaway": "第四块红砖，至少放飞一半"},
        is_holding=True,
        amv_gate_level="OPEN",
    )
    assert fly_act == "FLY"
    assert "第四块红砖" in fly_reasons[0]

    buy_act, buy_reasons = classify_preclose_action(
        {
            "close": 10.2,
            "yellow": 9.6,
            "b1_today": "B1",
            "b1_text": "标准B1 J=4.2",
            "b1_streak": 2,
            "kelly_sizing": {"suggested_cap_pct": 18.0},
        },
        is_holding=False,
        amv_gate_level="OPEN",
    )
    assert buy_act == "BUY"
    assert any("18.0%" in r for r in buy_reasons)

    # 0AMV 空头闸门关闭时，非持仓 B1 降级为 WATCH 仅观察不新开仓
    gated_act, gated_reasons = classify_preclose_action(
        {"close": 10.2, "yellow": 9.6, "b1_today": "B1", "b1_text": "标准B1 J=4.2"},
        is_holding=False,
        amv_gate_level="CLOSED",
    )
    assert gated_act == "WATCH"
    assert any("空头闸门关闭" in r for r in gated_reasons)


def test_run_preclose_check_skips_weekend_and_runs_with_mocked_overlay(monkeypatch):
    # 周六自动跳过
    sat = run_preclose_check(now=datetime(2026, 12, 5, 14, 35))
    assert sat["skipped"] is True and sat["reason"] == "周末休市"

    # 工作日 14:35 巡检
    views = {
        "600900": dsr.StockView(
            code="600900",
            name="长江电力",
            close=28.5,
            pct_chg=-2.1,
            yellow=29.0,
            sells_today=["S1"],
            dual_stop={"structure_stop": 28.8, "hard_stop_half": 27.9, "hard_stop_clear": 27.15, "breached": ["跌破结构止损(28.80)"]},
        ),
        "600036": dsr.StockView(
            code="600036",
            name="招商银行",
            close=36.0,
            pct_chg=0.5,
            yellow=34.5,
            b1_today="B1",
            b1_text="标准B1 J=6.1",
            b1_streak=1,
            dual_stop={"structure_stop": 34.8, "hard_stop_half": 33.48, "hard_stop_clear": 32.58, "breached": []},
            kelly_sizing={"suggested_cap_pct": 16.5},
        ),
    }
    monkeypatch.setattr(dsr, "read_dsh_watchlist", lambda w, g: (["600900"], ["600036"]))
    monkeypatch.setattr(dsr, "prepare_today_overlay", lambda codes, now, min_time=(9, 30): dsr.OverlayResult(trade_date="20261208", applied=2))
    monkeypatch.setattr(dsr, "amv_summary", lambda: {"date": "2026-12-08", "state": "BULL", "days_in_state": 3, "gate_level": "OPEN", "gate_hint": "闸门开放"})
    monkeypatch.setattr(dsr, "analyze_view", lambda code, industry="", amv_gate_level="OPEN": views[code])
    monkeypatch.setattr("modules.sector_breadth.compute_csi300_etf_thermometer", lambda root: None)

    res = run_preclose_check(now=datetime(2026, 12, 8, 14, 35))
    assert res["skipped"] is False
    assert len(res["sell_alerts"]) == 1 and res["sell_alerts"][0]["code"] == "600900"
    assert len(res["buy_opportunities"]) == 1 and res["buy_opportunities"][0]["code"] == "600036"
    md = format_preclose_markdown(res)
    assert "尾盘止损 / 卖出警报" in md
    assert "尾盘 B1 加仓 / 低吸机会" in md
    assert "28.80(结构)" in md


def test_html_renders_p2_dual_stop_and_kelly_cap():
    html = render_report(
        {
            "date": "2026-12-08",
            "data_date": "20261208",
            "generated_at": "2026-12-08 17:00",
            "holdings": [
                {
                    "code": "600900",
                    "name": "长江电力",
                    "close": 28.5,
                    "pct_chg": 0.3,
                    "brick": "第2块红砖",
                    "brick_trend": "RED",
                    "red_bricks": 2,
                    "add_verdict": "",
                    "flyaway": "",
                    "sells": [],
                    "sells_today": [],
                    "boll_day": "中轨~上轨",
                    "boll_week": "中轨~上轨",
                    "dual_stop": {"structure_stop": 27.4, "hard_stop_half": 26.5, "hard_stop_clear": 25.79},
                }
            ],
            "picks": [
                {
                    "code": "600036",
                    "name": "招商银行",
                    "close": 36.0,
                    "pct_chg": 0.4,
                    "reasons": ["B1选股选出"],
                    "dual_stop": {"structure_stop": 34.8, "hard_stop_half": 33.48, "hard_stop_clear": 32.58},
                    "kelly_sizing": {"suggested_cap_pct": 16.5},
                }
            ],
        },
        ["2026-12-08"],
    )
    assert "结构 27.40" in html
    assert "-9.5% 25.79" in html
    assert "仓位上限：16.5%" in html
