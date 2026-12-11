"""验证 2026-12-10 发现的 3 个日报 Bug 修复 + P0 (0AMV MACD/双确认) + P1 (MA240压制/空头禁B2)。"""

from __future__ import annotations

from datetime import date, timedelta

from modules.active_market_value import (
    ActiveMarketValuePoint,
    amv_technical_snapshot,
    classify_amv_macd,
    market_states,
)
from modules.daily_report_html import render_report
from modules.daily_selection_report import _sync_kelly_with_amv_gate, line_position
from modules.indicators.data_layer import DailyData, _PIPELINE, IndicatorResult
from modules.preclose_check import evaluate_amv_double_confirm


def _make_amv_points(closes: list[float], *, last_high_mult: float = 1.005) -> list[ActiveMarketValuePoint]:
    pts: list[ActiveMarketValuePoint] = []
    start = date(2026, 6, 1)
    prev = None
    for idx, c in enumerate(closes):
        d = (start + timedelta(days=idx)).isoformat()
        pct = ((c / prev) - 1.0) * 100.0 if prev else 0.0
        o = prev if prev else c
        h = max(o, c) * (last_high_mult if idx == len(closes) - 1 else 1.005)
        l = min(o, c) * 0.995
        pts.append(
            ActiveMarketValuePoint(
                date=d,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=1000.0,
                amount=1000.0,
                pct_chg=round(pct, 4),
            )
        )
        prev = c
    return pts


def test_bug2_short_etf_still_computes_white_line_with_3_decimals() -> None:
    """本地不足 114 根日线的低价 ETF（如 96 根的 588200）也必须算出 3 位小数白线，且 line_position 非空。"""
    klines = [
        DailyData(
            ts_code="588200.SH",
            trade_date=f"202607{(i % 28) + 1:02d}",
            open=0.80 + i * 0.0015,
            high=0.81 + i * 0.0015,
            low=0.79 + i * 0.0015,
            close=0.80 + i * 0.0015,
            vol=100000.0,
            amount=90000.0,
            pct_chg=0.2,
            prev_close=0.80 + max(0, i - 1) * 0.0015,
        )
        for i in range(96)
    ]
    res = IndicatorResult(ts_code="588200.SH", trade_date="20261210")
    for min_k, fn in _PIPELINE:
        if len(klines) >= min_k:
            fn(klines, res)
    assert res.zg_white > 0.8
    assert res.dg_yellow == 0
    assert line_position(klines[-1].close, res.zg_white, res.dg_yellow) == "白线上方（缺黄线）"


def test_bug3_sync_kelly_with_closed_amv_gate_and_bear_b2_block() -> None:
    """空头闸门 CLOSED 时，持仓与选股的凯利仓位上限必须同步锁 0%，且标记空头禁 B2。"""
    items = [
        {
            "code": "003816",
            "dual_stop": {"primary_stop_pct": -5.15},
            "kelly_sizing": {"amv_gate_level": "OPEN", "suggested_cap_pct": 18.0, "target_gain_pct": 15.0},
            "b1_flaw_penalty": 0,
        },
        {"code": "999999", "error": "K线不足"},
    ]
    _sync_kelly_with_amv_gate(items, "CLOSED")
    assert items[0]["kelly_sizing"]["amv_gate_level"] == "CLOSED"
    assert items[0]["kelly_sizing"]["suggested_cap_pct"] == 0.0
    assert "禁用B2" in items[0]["b2_disabled_reason"]
    assert "kelly_sizing" not in items[1]


def test_p0_amv_macd_phases_and_intraday_fakeout_warning() -> None:
    """准确识别 0AMV 的 MACD 0轴下空头 / 0轴上二次金叉主升，以及盘中冲4%回吐防半场开香槟警告。"""
    # 1) 持续下跌 → 0轴下空头
    bear_closes = [150000.0 - i * 350.0 for i in range(60)]
    m_bear = classify_amv_macd(bear_closes)
    assert m_bear["macd_phase_code"] == "BELOW_ZERO_BEAR"

    # 2) 先涨上 0 轴，中间回踩形成水上死叉，再拉起形成 0 轴上二次金叉
    wave_closes = (
        [100000.0] * 25
        + [100000.0 + i * 1600.0 for i in range(1, 21)]  # 第一波冲上 0 轴 (132000)
        + [132000.0 - i * 900.0 for i in range(1, 10)]   # 水上回踩触发死叉 (123900)
        + [123900.0 + i * 2000.0 for i in range(1, 8)]   # 再次发力形成二次金叉 (137900)
    )
    m_second = classify_amv_macd(wave_closes)
    assert m_second["macd_phase_code"] == "BULL_SECOND_CROSS"
    assert "二次金叉" in m_second["macd_phase"]

    # 3) 盘中一度冲高 >4% 后大幅回吐 → 触发防半场开香槟警告
    fakeout_closes = [150000.0] * 40 + [145000.0, 146500.0]
    pts = _make_amv_points(fakeout_closes, last_high_mult=1.032)  # 146500*1.032=151188 vs prev 145000 (+4.27%)
    states = market_states(pts)
    snap = amv_technical_snapshot(pts, states)
    assert snap is not None
    assert snap["intraday_max_pct"] >= 4.0
    assert snap["intraday_fakeout_warning"] is True
    assert any("防半场开香槟" in w for w in snap["warnings"])


def test_p0_preclose_double_confirm_matrix() -> None:
    """11:20 早盘观察 + 14:35 尾盘双确认四种路径：观察 / 双确认 / 骗炮拦截 / 尾盘偷袭。"""
    day = "2026-12-10"
    amv_morning_hot = {"date": day, "state": "BULL", "pct_chg": 4.2, "two_day_sum": 4.5, "intraday_max_pct": 4.4, "upper_shadow_warning": False}
    r1 = evaluate_amv_double_confirm(amv_morning_hot, phase="midday", morning_state=None, trade_date=day)
    assert r1["status"] == "MORNING_IGNITION_WATCH"

    # 早盘冲过 +4%，尾盘守稳无上影 → 双确认
    r2 = evaluate_amv_double_confirm(
        amv_morning_hot,
        phase="preclose",
        morning_state={"date": day, "touched_4": True, "intraday_max_pct": 4.4},
        trade_date=day,
    )
    assert r2["status"] == "DOUBLE_CONFIRMED_BULL"

    # 早盘冲过 +4%，尾盘回吐成避雷针（12/10 实盘剧本）→ 骗炮拦截
    amv_fakeout = {
        "date": day,
        "state": "BEAR",
        "pct_chg": 1.19,
        "two_day_sum": 0.9,
        "intraday_max_pct": 4.04,
        "upper_shadow_warning": True,
        "intraday_fakeout_warning": True,
    }
    r3 = evaluate_amv_double_confirm(
        amv_fakeout,
        phase="preclose",
        morning_state={"date": day, "touched_4": True, "intraday_max_pct": 4.04},
        trade_date=day,
    )
    assert r3["status"] == "FAKEOUT_BLOCKED"

    # 早盘未冲 4%，仅尾盘拉过 4% → 尾盘偷袭偏弱
    r4 = evaluate_amv_double_confirm(
        amv_morning_hot,
        phase="preclose",
        morning_state={"date": day, "touched_4": False, "intraday_max_pct": 1.2},
        trade_date=day,
    )
    assert r4["status"] == "LATE_RALLY_CAUTION"


def test_html_report_renders_amv_macd_badge_and_ma240_warning() -> None:
    """HTML 日报同时展示 0AMV MACD 周期徽章、持仓白黄双线与年线压制警告。"""
    report = {
        "date": "2026-12-10",
        "generated_at": "2026-12-10 17:05",
        "data_date": "20261210",
        "local_date": "20261209",
        "behind_days": 0,
        "overlay": {"applied": 4, "trade_date": "20261210", "skipped": [], "error": "", "sources": {"腾讯": 4}},
        "amv": {
            "date": "2026-12-10",
            "state": "BEAR",
            "since": "2026-12-04",
            "days_in_state": 5,
            "pct_chg": 1.19,
            "gate_level": "CLOSED",
            "macd_phase": "刚过0轴震荡",
            "macd_phase_code": "JUST_ABOVE_ZERO",
            "warnings": ["防半场开香槟：盘中一度冲高 +4.04% 后回吐"],
            "series": [],
        },
        "amv_behind": False,
        "holdings": [
            {
                "code": "588200",
                "name": "科创芯片ETF",
                "close": 0.947,
                "pct_chg": 0.64,
                "brick": "红砖翻绿",
                "brick_trend": "GREEN",
                "red_bricks": 0,
                "add_verdict": "",
                "flyaway": "",
                "sells": ["四块砖翻绿"],
                "sells_today": ["四块砖翻绿"],
                "white": 0.941,
                "yellow": 0.892,
                "line": "白线上方",
                "ma240_pressure": "贴近年线压制(MA240=0.96，距-1.4%)",
                "boll_day": "中轨附近",
                "boll_week": "中上轨",
            }
        ],
        "blocks": [],
        "selection": {"engine": "本地移植", "note": "", "scanned": 100, "boards": ["主板"], "errors": 0},
        "picks": [],
        "dropped": [],
        "dividend": None,
        "follow_up": {"entries": [], "summary": {}},
        "rules": {"exclude": "test", "add": "test", "amv": "test"},
    }
    html = render_report(report, ["2026-12-10"])
    assert "MACD:刚过0轴震荡" in html
    assert "贴近年线压制" in html
    assert "白 0.941 / 黄 0.892" in html
