"""P1 单元测试：Top-Down 板块宽度聚类、汪汪队（沪深300 ETF）穿透温度计与瑕疵 B1 识别扣分。"""

from __future__ import annotations

import sqlite3

from modules.daily_report_html import render_report
from modules.em_moneyflow import SCHEMA
from modules.sector_breadth import (
    classify_sector_tier,
    detect_b1_flaws,
    enrich_picks_with_sectors,
    evaluate_csi300_thermometer_rows,
    parse_full_industry_map,
    parse_tdx_industry_names,
    query_recent_moneyflow,
)


def test_parse_tdx_industry_names_and_full_map():
    zs3 = "煤炭|880301|2|1|0|T0101\n电力|880305|2|1|0|T0102\n水力发电|880306|2|1|1|T010201\n"
    hy = "1|600900|T010201|||X6201\n0|000983|T010101|||X1001\n"
    names = parse_tdx_industry_names(zs3)
    assert names["T0102"] == "电力"
    assert names["T010201"] == "水力发电"
    mapping = parse_full_industry_map(hy, names)
    assert mapping == {
        "600900": ("T0102", "电力"),
        "000983": ("T0101", "煤炭"),
    }


def test_query_recent_moneyflow_aggregates_last_n_days(tmp_path):
    db = tmp_path / "mf.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA)
    rows = [
        (20261201, "600900", 1, 1e8, 6e7, 4e7, -2e7, -8e7, 5.0, 2e9, 28.0, 1.0, "长江电力", "clist", "", "now"),
        (20261202, "600900", 1, 2e8, 1e8, 1e8, -5e7, -1.5e8, 8.0, 2.5e9, 28.5, 1.8, "长江电力", "clist", "", "now"),
        (20261203, "600900", 1, -0.5e8, -2e7, -3e7, 1e7, 4e7, -2.0, 1.8e9, 28.2, -1.0, "长江电力", "clist", "", "now"),
        (20261204, "600900", 1, 1.5e8, 1e8, 0.5e8, -3e7, -1.2e8, 6.0, 2.1e9, 28.8, 2.1, "长江电力", "clist", "", "now"),
    ]
    conn.executemany("INSERT INTO em_moneyflow VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()

    res_2d = query_recent_moneyflow(["600900"], days=2, as_of="20261204", db_path=db)
    assert res_2d["600900"] == 1.0e8  # 1203 (-0.5e8) + 1204 (+1.5e8)

    res_5d = query_recent_moneyflow(days=5, as_of="20261203", db_path=db)
    assert res_5d["600900"] == 2.5e8  # 1201 + 1202 + 1203


def test_enrich_picks_with_sectors_and_tier_classification():
    assert classify_sector_tier(68.0, -1.0) == "主线板块"
    assert classify_sector_tier(58.0, 5.0) == "主线板块"
    assert classify_sector_tier(58.0, -5.0) == "次主线/轮动"
    assert classify_sector_tier(32.0, 2.0) == "弱势/冷门"

    breadth = {
        "stock_industry": {
            "600900": {"industry_code": "T0102", "industry_name": "电力"},
            "600795": {"industry_code": "T0102", "industry_name": "电力"},
            "000002": {"industry_code": "T1102", "industry_name": "房地产"},
        },
        "by_industry": {
            "T0102": {"white_above_yellow_ratio": 72.0, "mf_5d_net_yi": 18.5, "tier": "主线板块"},
            "T1102": {"white_above_yellow_ratio": 25.0, "mf_5d_net_yi": -12.0, "tier": "弱势/冷门"},
        },
        "leader_codes": ["600900"],
    }
    picks = [
        {"code": "000002", "name": "万科A"},
        {"code": "600900", "name": "长江电力"},
        {"code": "600795", "name": "国电电力"},
    ]
    enriched, clusters = enrich_picks_with_sectors(picks, breadth)
    by_code = {p["code"]: p for p in enriched}
    assert by_code["600900"]["industry_name"] == "电力"
    assert by_code["600900"]["sector_breadth_pct"] == 72.0
    assert by_code["600900"]["is_sector_leader"] is True
    assert by_code["600795"]["is_sector_leader"] is False
    assert clusters[0]["industry_name"] == "电力"
    assert len(clusters[0]["codes"]) == 2


def test_csi300_etf_thermometer_detects_heavy_intervention_and_normal():
    def _etf_series(base_amt_k: float, last_mult: float, last_pct: float = 0.8) -> list[dict]:
        rows = [
            {
                "trade_date": f"202611{i + 1:02d}",
                "open": 4.0,
                "high": 4.05,
                "low": 3.98,
                "close": 4.01,
                "amount": base_amt_k,
                "pct_chg": 0.2,
            }
            for i in range(20)
        ]
        rows.append(
            {
                "trade_date": "20261204",
                "open": 3.98,
                "high": 4.06,
                "low": 3.90,
                "close": 4.04,
                "amount": base_amt_k * last_mult,
                "pct_chg": last_pct,
            }
        )
        return rows

    heavy = evaluate_csi300_thermometer_rows({
        "510300": _etf_series(400_000.0, 2.5),  # 4亿 -> 10亿
        "510310": _etf_series(100_000.0, 2.2),
    })
    assert heavy is not None
    assert heavy["status"] == "重手护盘"
    assert heavy["level"] == "HIGH"
    assert heavy["vol_ratio"] >= 2.0

    normal = evaluate_csi300_thermometer_rows({
        "510300": _etf_series(400_000.0, 0.95, 0.1),
    })
    assert normal is not None
    assert normal["status"] == "常态波动"
    assert normal["level"] == "NORMAL"


def _base_rows(n: int = 25) -> list[dict]:
    return [
        {
            "trade_date": f"202611{i + 1:02d}",
            "open": 10.0,
            "high": 10.2,
            "low": 9.9,
            "close": 10.05,
            "vol": 100_000.0,
        }
        for i in range(n)
    ]


def test_detect_b1_flaws_clean_pullback_has_zero_penalty():
    rows = _base_rows(25)
    # 温和缩量小回调
    rows[-2]["close"] = 10.0
    rows[-2]["vol"] = 70_000.0
    rows[-1]["open"] = 10.0
    rows[-1]["close"] = 9.96
    rows[-1]["vol"] = 50_000.0
    flaws, penalty = detect_b1_flaws(rows)
    assert flaws == []
    assert penalty == 0


def test_detect_b1_flaws_step_volume_distribution():
    rows = _base_rows(25)
    # 连续 3 天阶梯放量下跌
    rows[-3] = {"trade_date": "20261201", "open": 10.2, "high": 10.3, "low": 10.0, "close": 10.05, "vol": 120_000.0}
    rows[-2] = {"trade_date": "20261202", "open": 10.05, "high": 10.1, "low": 9.8, "close": 9.85, "vol": 160_000.0}
    rows[-1] = {"trade_date": "20261203", "open": 9.85, "high": 9.9, "low": 9.6, "close": 9.70, "vol": 210_000.0}
    flaws, penalty = detect_b1_flaws(rows)
    assert "瑕疵:阶梯量派发" in flaws
    assert penalty >= 15


def test_detect_b1_flaws_post_high_three_quarter_bear_and_double_vol_bear():
    rows = _base_rows(25)
    # 距今 5 天前创 20 日新高，放巨量 300k
    rows[-6] = {"trade_date": "20261125", "open": 10.8, "high": 11.6, "low": 10.7, "close": 11.4, "vol": 300_000.0}
    # 随后出现大阴线：量 260k（>= 300k*0.75 且 >= 20日均量1.8x），跌幅 -4.4%
    rows[-4] = {"trade_date": "20261127", "open": 11.3, "high": 11.35, "low": 10.7, "close": 10.8, "vol": 260_000.0}
    # 至今收盘 10.6 未收复 11.3
    rows[-1]["close"] = 10.6
    flaws, penalty = detect_b1_flaws(rows)
    assert "瑕疵:高点后3/4阴量压制" in flaws
    assert "瑕疵:近10日倍量阴未反包" in flaws
    assert penalty == 27

    # 若后续收盘站回大阴线开盘价之上（有效反包），则两项瑕疵解除
    rows[-1]["close"] = 11.45
    flaws_ok, penalty_ok = detect_b1_flaws(rows)
    assert "瑕疵:高点后3/4阴量压制" not in flaws_ok
    assert "瑕疵:近10日倍量阴未反包" not in flaws_ok
    assert penalty_ok == 0


def test_html_renders_p1_thermometer_sector_breadth_and_flaw_badges():
    html = render_report(
        {
            "date": "2026-12-04",
            "data_date": "20261204",
            "generated_at": "2026-12-04 17:00",
            "csi300_thermometer": {
                "status": "重手护盘",
                "level": "HIGH",
                "today_amount_yi": 176.8,
                "vol_ratio": 2.31,
                "vol_ratio_3d": 1.65,
                "hint": "四大300ETF显著放量护盘",
                "etfs": [{"code": "510300", "amount_yi": 120.5, "vol_ratio": 2.4}],
            },
            "sector_breadth": {
                "sectors": [
                    {
                        "industry_name": "电力",
                        "tier": "主线板块",
                        "white_above_yellow_ratio": 72.5,
                        "bull_count": 58,
                        "member_count": 80,
                        "mf_5d_net_yi": 18.4,
                        "pick_count": 2,
                        "leaders": [{"name": "长江电力"}],
                    }
                ],
                "pick_clusters": [
                    {
                        "industry_name": "电力",
                        "tier": "主线板块",
                        "white_above_yellow_ratio": 72.5,
                        "mf_5d_net_yi": 18.4,
                        "codes": ["600900"],
                        "names": ["长江电力"],
                    }
                ],
            },
            "picks": [
                {
                    "code": "600900",
                    "name": "长江电力",
                    "close": 28.5,
                    "pct_chg": 0.4,
                    "industry_name": "电力",
                    "sector_breadth_pct": 72.5,
                    "sector_mf_5d_yi": 18.4,
                    "sector_tier": "主线板块",
                    "is_sector_leader": True,
                    "reasons": ["B1选股选出", "标准B1 J=5.0"],
                    "b1_flaws": ["瑕疵:阶梯量派发"],
                    "b1_flaw_penalty": 15,
                }
            ],
        },
        ["2026-12-04"],
    )
    assert "汪汪队穿透温度计" in html
    assert "重手护盘" in html
    assert "全市场主线板块宽度 Top 10" in html
    assert "中军" in html
    assert "瑕疵:阶梯量派发" in html
    assert "瑕疵扣 15 分" in html
