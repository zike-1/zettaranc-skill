"""沪深 300 ETF 穿透率（T+1）模块与 HTML 渲染单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

from modules.daily_report_html import _thermometer_card, render_report
from modules.etf_penetration import (
    BENCHMARK_924_PCT,
    _build_summary,
    _compute_day_record,
    _is_pure_300_name,
    classify_penetration,
    update_and_get_penetration,
)


def test_is_pure_300_name_filters_non_pure_etfs():
    assert _is_pure_300_name("沪深300ETF")
    assert _is_pure_300_name("HS300ETF")
    assert _is_pure_300_name("华夏300")
    assert not _is_pure_300_name("300增强ETF")
    assert not _is_pure_300_name("300增ETF")
    assert not _is_pure_300_name("300现金流ETF")
    assert not _is_pure_300_name("沪深300红利ETF")
    assert not _is_pure_300_name("沪深300医药ETF")
    assert not _is_pure_300_name("AH300ETF")
    assert not _is_pure_300_name("中证500ETF")


def test_compute_day_record_matches_exact_formula():
    # 模拟 2026-11-30 基准：ETF 总规模 6133 亿 / 自由流通市值 234,100 亿 = 2.62%
    sse_shares = {"510300": 6000000.0, "510310": 3500000.0, "510330": 2500000.0}  # 万份
    szse_shares = {"159919": 2500000.0}
    prices = {
        "510300": {"2026-11-30": 4.20},
        "510310": {"2026-11-30": 4.00},
        "510330": {"2026-11-30": 4.20},
        "159919": {"2026-11-30": 4.652},
    }
    # SSE: 600*4.2 + 350*4.0 + 250*4.2 = 2520 + 1400 + 1050 = 4970 亿
    # SZSE: 250*4.652 = 1163 亿 => Total = 6133 亿
    idx_closes = {"2026-11-30": 4114.32}
    divisor = 234100.0 / 4114.32
    rec = _compute_day_record("2026-11-30", sse_shares, szse_shares, True, prices, idx_closes, divisor)
    assert rec is not None
    assert rec["etf_total_aum_yi"] == 6133.0
    assert rec["penetration_pct"] == 2.62
    assert rec["etf_count"] == 4
    assert rec["szse_exact"] is True


def test_classify_penetration_levels_and_delta_hint():
    lvl_hi, status_hi, _ = classify_penetration(5.1)
    assert lvl_hi == "HIGH" and "高位" in status_hi

    lvl_mid, status_mid, hint_mid = classify_penetration(2.70, delta_5d_pct=0.12)
    assert lvl_mid == "NORMAL" and status_mid == "中性常态区"
    assert "净申购" in hint_mid

    lvl_low, _, hint_low = classify_penetration(2.10, delta_5d_pct=-0.10)
    assert lvl_low == "LOW"
    assert "净赎回" in hint_low


def test_offline_update_reads_cached_series(tmp_path: Path):
    cache_file = tmp_path / "csi300_etf_penetration.json"
    cache_data = {
        "calibration": {"weight_date": "20261130", "divisor_yi_per_pt": 56.9},
        "szse_shares_by_date": {},
        "daily": {
            "2026-12-04": {
                "date": "2026-12-04",
                "penetration_pct": 2.68,
                "etf_total_aum_yi": 6071.9,
                "sse_aum_yi": 5060.0,
                "szse_aum_yi": 1011.9,
                "top4_aum_yi": 5610.0,
                "index_close": 4005.79,
                "index_free_float_yi": 226900.0,
                "etf_count": 25,
                "szse_exact": False,
            },
            "2026-12-07": {
                "date": "2026-12-07",
                "penetration_pct": 2.70,
                "etf_total_aum_yi": 6117.5,
                "sse_aum_yi": 5106.8,
                "szse_aum_yi": 1010.7,
                "top4_aum_yi": 5656.2,
                "index_close": 3994.11,
                "index_free_float_yi": 226266.7,
                "etf_count": 25,
                "szse_exact": True,
            },
        },
    }
    cache_file.write_text(json.dumps(cache_data), encoding="utf-8")

    summary = update_and_get_penetration(as_of="2026-12-07", cache_path=cache_file, offline=True)
    assert summary is not None
    assert summary["trade_date"] == "2026-12-07"
    assert summary["penetration_pct"] == 2.70
    assert summary["delta_pct"] == 0.02
    assert summary["benchmark_924_pct"] == BENCHMARK_924_PCT
    assert len(summary["series"]) == 2


def test_thermometer_card_renders_penetration_and_sparkline():
    pen = _build_summary(
        {
            "2026-12-04": {
                "date": "2026-12-04",
                "penetration_pct": 2.68,
                "etf_total_aum_yi": 6071.9,
                "top4_aum_yi": 5610.0,
                "index_close": 4005.79,
                "index_free_float_yi": 226900.0,
                "etf_count": 25,
                "szse_exact": True,
            },
            "2026-12-07": {
                "date": "2026-12-07",
                "penetration_pct": 2.70,
                "etf_total_aum_yi": 6117.5,
                "top4_aum_yi": 5656.2,
                "index_close": 3994.11,
                "index_free_float_yi": 226266.7,
                "etf_count": 25,
                "szse_exact": True,
            },
        }
    )
    thermo = {
        "level": "NORMAL",
        "status": "常态波动",
        "today_amount_yi": 184.5,
        "vol_ratio": 0.65,
        "vol_ratio_3d": 0.80,
        "hint": "四大沪深 300 ETF 量能正常",
        "etfs": [],
    }
    html = _thermometer_card(thermo, pen)
    assert "沪深300 ETF 穿透率" in html
    assert "2.70%" in html
    assert "924峰值 5.2%" in html
    assert "<svg" in html
    assert "184.5 亿" in html
    assert 'role="tooltip"' in html
    assert "自由流通市值" in html
    assert "20日均量" in html

    full_html = render_report(
        {
            "date": "2026-12-07",
            "data_date": "20261207",
            "generated_at": "2026-12-07 17:00",
            "amv": None,
            "csi300_thermometer": thermo,
            "etf_penetration": pen,
            "holdings": [],
            "blocks": [],
            "picks": [],
            "dropped": [],
            "follow_up": {"entries": [], "summary": {}},
        },
        ["2026-12-07"],
    )
    assert "沪深300 ETF 穿透率" in full_html
    assert "2.70%" in full_html
