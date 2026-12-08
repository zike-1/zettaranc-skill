"""P0 单元测试：0AMV 技术快照（MA10/黄白双线/上影预警）、BEAR 硬闸门拦截与红利组周线 B1。"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

import modules.daily_selection_report as dsr
from modules.active_market_value import ActiveMarketValuePoint, amv_technical_snapshot, market_states
from modules.daily_report_html import _amv_card, _amv_kline, render_report
from modules.dsh_watchlist_sync import write_picks_file


def _make_amv_points(closes: list[float], *, last_ohlc: tuple[float, float, float, float] | None = None) -> list[ActiveMarketValuePoint]:
    start = date(2026, 1, 2)
    pts: list[ActiveMarketValuePoint] = []
    cur = start
    prev = closes[0]
    for i, c in enumerate(closes):
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        o, h, l, cl = (c * 0.995, c * 1.005, c * 0.99, c)
        if last_ohlc is not None and i == len(closes) - 1:
            o, h, l, cl = last_ohlc
        pct = (cl / prev - 1.0) * 100.0 if i > 0 and prev > 0 else 0.0
        pts.append(
            ActiveMarketValuePoint(
                date=cur.isoformat(),
                open=o,
                high=h,
                low=l,
                close=cl,
                volume=1_000_000.0,
                amount=100_000_000.0,
                pct_chg=round(pct, 4),
            )
        )
        prev = cl
        cur += timedelta(days=1)
    return pts


def test_amv_technical_snapshot_detects_ma10_dual_lines_and_upper_shadow_warning():
    # 120 根稳步上行 + 倒数第2天大涨 +5% 进入 BULL + 最后一天长上影冲高回落
    closes = [100_000.0 + i * 500.0 for i in range(118)]
    closes.append(closes[-1] * 1.05)  # 触发 +5% BULL
    prev_c = closes[-1]
    # 最后一天高开小涨收平但冲高 +4% 后回落，上影线占全天振幅 > 80%，回吐 ~3.8%
    closes.append(prev_c * 1.002)
    pts = _make_amv_points(
        closes,
        last_ohlc=(prev_c, prev_c * 1.04, prev_c * 0.995, prev_c * 1.002),
    )
    snap = amv_technical_snapshot(pts)
    assert snap is not None
    assert snap["ma10"] is not None
    assert snap["above_ma10"] is True
    assert snap["white"] is not None and snap["yellow"] is not None
    assert snap["white_above_yellow"] is True
    assert snap["line_position"] == "白线上方"
    assert snap["bull_days"] == 2
    assert snap["upper_shadow_warning"] is True
    assert snap["gate_level"] == "CAUTION"
    assert any("长上影" in w for w in snap["warnings"])


def test_amv_technical_snapshot_flags_bull_below_ma10_as_caution():
    # 先高位下跌，再单日反抽 +4.5% 触发 BULL，但收盘仍低于 MA10
    closes = [200_000.0] * 15 + [195_000.0, 190_000.0, 185_000.0, 178_000.0, 170_000.0, 160_000.0, 167_500.0]
    pts = _make_amv_points(closes)
    states = market_states(pts)
    assert states[-1].state == "BULL"
    snap = amv_technical_snapshot(pts, states)
    assert snap is not None
    assert snap["above_ma10"] is False
    assert snap["gate_level"] == "CAUTION"
    assert any("MA10" in w for w in snap["warnings"])


def test_amv_technical_snapshot_bear_closes_gate():
    closes = [150_000.0] * 15 + [160_000.0, 155_000.0]  # -3.125% -> BEAR
    pts = _make_amv_points(closes)
    snap = amv_technical_snapshot(pts)
    assert snap is not None
    assert snap["gate_level"] == "CLOSED"
    assert snap["bull_days"] == 0


def test_write_report_gates_dsh_picks_on_bear_amv_and_clears_file(tmp_path, monkeypatch):
    picks_path = tmp_path / "report-picks.json"
    # 前一天 BULL 推送了股票
    prev = write_picks_file([{"code": "600795", "name": "国电电力"}], "2026-12-03", path=picks_path)
    assert prev.ok
    monkeypatch.setenv("DSH_REPORT_PICKS_FILE", str(picks_path))

    day = "2026-12-04"
    report = {
        "date": day,
        "generated_at": f"{day} 17:00",
        "data_date": "20261204",
        "amv": {"date": day, "state": "BEAR", "days_in_state": 1, "pct_chg": -2.58, "gate_level": "CLOSED"},
        "selection": {"scanned": 3000, "errors": 0},
        "blocks": [{"name": "B1选股", "known": True, "count": 2}],
        "picks": [{"code": "600036", "name": "招商银行", "as_of": "20261204", "close": 35.0, "pct_chg": 0.5, "reasons": ["B1选股选出"]}],
    }
    monkeypatch.setattr(dsr, "collect_report", lambda **kwargs: report)
    out = tmp_path / "reports"
    html_path = dsr.write_report(out)

    saved_json = json.loads((out / "data" / f"{day}.json").read_text(encoding="utf-8"))
    # 报告本身保留候选作前向验证，但工作台同步被硬闸门拦截并清空
    assert len(saved_json["picks"]) == 1
    assert saved_json["dsh_sync"]["ok"] is True
    assert saved_json["dsh_sync"]["gated"] is True
    assert saved_json["dsh_sync"]["symbols"] == []

    # report-picks.json 必须被清空，且带有 gated 标记
    synced = json.loads(picks_path.read_text(encoding="utf-8"))
    assert synced["date"] == day
    assert synced["picks"] == []
    assert synced["gated"] is True
    assert "空头" in synced["gate_reason"]

    # signal_report_valid / report_for_session 仍视为今日已成功执行
    assert dsr.signal_report_valid(saved_json) is True
    assert dsr.report_for_session(out / "data", "20261204") == day

    # HTML 提示硬闸门已拦截
    html = html_path.read_text(encoding="utf-8")
    assert "空头禁推" in html
    assert "硬闸门已拦截" in html


def test_weekly_ohlcv_and_real_weekly_b1_signals():
    # 构造 130 周（650 个工作日）的温和上涨趋势 + 最后 2 周缩量回踩触发周 B1
    rows: list[dict] = []
    cur = date(2024, 1, 1)
    for w in range(130):
        # 跳过非周一，确保每周 5 根日线
        while cur.weekday() != 0:
            cur += timedelta(days=1)
        base = 10.0 + w * 0.04
        vol_day = 100_000.0
        if w == 128:
            base -= 0.25
            vol_day = 55_000.0
        elif w == 129:
            base -= 0.35
            vol_day = 35_000.0
        for d in range(5):
            dt = cur + timedelta(days=d)
            c = base + (d - 2) * 0.01
            rows.append({
                "trade_date": dt.strftime("%Y%m%d"),
                "open": c - 0.01,
                "high": c + 0.04,
                "low": c - 0.04,
                "close": c,
                "vol": vol_day,
                "amount": vol_day * c,
            })
        cur += timedelta(days=7)

    w_rows = dsr.weekly_ohlcv(rows)
    assert len(w_rows) == 130
    w_white, w_yellow = dsr.weekly_trend_lines(w_rows)
    assert w_white > w_yellow > 0

    wb1 = dsr.real_weekly_b1_signals("600900", rows)
    last_week_day = w_rows[-1]["trade_date"]
    assert last_week_day in wb1
    assert wb1[last_week_day][0] in ("周B1", "周超级B1")


def test_filter_dividend_weekly_b1_enforces_weekly_dual_lines_and_daily_risk_filters():
    ok = {
        "as_of": "20261204",
        "code": "600900",
        "name": "长江电力",
        "industry": "电力",
        "close": 28.5,
        "weekly_b1_today": "周B1",
        "weekly_b1_text": "周线B1 J=8.2",
        "weekly_b1_streak": 1,
        "weekly_white": 28.2,
        "weekly_yellow": 27.0,
        "sells": [],
        "brick_action": "",
        "red_bricks": 1,
        "macd_veto": False,
    }
    cases = [
        ok,
        {**ok, "weekly_white": 26.8},  # 周白 <= 周黄
        {**ok, "close": 26.5},  # 跌破周黄线
        {**ok, "weekly_b1_today": ""},  # 无周 B1
        {**ok, "sells": ["S1"]},  # 日线有 S1 卖出信号
        {**ok, "macd_veto": True},  # MACD 一票否决
        {**ok, "as_of": "20261203"},  # 非报告交易日
    ]
    assert dsr.filter_dividend_weekly_b1(cases, "20261204") == [ok]


def test_amv_kline_renders_overlay_polylines_and_weekly_dividend_html():
    series = [
        {"date": "2026-12-03", "open": 100, "high": 105, "low": 99, "close": 104, "state": "BULL", "ma10": 101, "white": 102, "yellow": 98},
        {"date": "2026-12-04", "open": 104, "high": 106, "low": 100, "close": 101, "state": "BEAR", "ma10": 101.5, "white": 101.8, "yellow": 98.2},
    ]
    svg = _amv_kline(series)
    assert svg.count("<rect") == 4
    assert svg.count("<polyline") == 3

    card = _amv_card(
        {
            "date": "2026-12-04",
            "state": "BULL",
            "since": "2026-11-27",
            "days_in_state": 5,
            "pct_chg": 0.4,
            "ma10": 101.5,
            "above_ma10": True,
            "dist_ma10_pct": 1.2,
            "line_position": "白线上方",
            "gate_level": "CAUTION",
            "warnings": ["长上影衰减预警"],
            "bear_at": -2.3,
            "series": series,
        },
        behind=False,
    )
    assert "谨慎多头" in card
    assert "长上影衰减预警" in card
    assert "MA10" in card

    html = render_report(
        {
            "date": "2026-12-04",
            "data_date": "20261204",
            "generated_at": "2026-12-04 17:00",
            "dividend": {
                "total": 80,
                "failed": 0,
                "white_above_yellow": True,
                "timeframe": "weekly",
                "b1": [
                    {
                        "code": "600900",
                        "name": "长江电力",
                        "industry": "电力",
                        "close": 28.5,
                        "pct_chg": 0.2,
                        "weekly_b1_today": "周B1",
                        "weekly_b1_text": "周线B1 J=8.2",
                        "weekly_b1_streak": 1,
                        "weekly_white": 28.2,
                        "weekly_yellow": 27.0,
                        "brick": "第1块红砖",
                        "boll_day": "中轨~上轨",
                        "boll_week": "中轨~上轨",
                    }
                ],
            },
        },
        ["2026-12-04"],
    )
    assert "红利组 · 周线B1" in html
    assert "周线B1 J=8.2" in html
