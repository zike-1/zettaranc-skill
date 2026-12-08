import json

import numpy as np

from modules.yellow_line_study import Prices, capture, reclaim_label, summarize


def test_capture_keeps_first_valid_report_and_excludes_other_vetoes(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    snapshots = tmp_path / "signals"
    snapshots.mkdir()
    day = "2026-11-17"
    path = data / f"{day}.json"
    report = {
        "date": day,
        "data_date": "20261117",
        "selection": {"engine": "本地移植", "scanned": 2500, "errors": 0},
        "blocks": [{"known": True}],
        "picks": [{"code": "600000", "as_of": "20261117"}],
        "dropped": [
            {"code": "600036", "as_of": "20261116", "reason": "跌破黄线"},
            {"code": "600050", "as_of": "20261117", "reason": "MACD一票否决"},
        ],
    }
    path.write_text(json.dumps(report), encoding="utf-8")
    records, rejected = capture(tmp_path, snapshots)
    assert not records
    assert day in rejected

    report["dropped"][0]["as_of"] = "20261117"
    path.write_text(json.dumps(report), encoding="utf-8")
    records, rejected = capture(tmp_path, snapshots)
    assert not rejected
    assert records[0]["baseline"] == ["600000"]
    assert records[0]["yellow_only"] == ["600036"]

    report["dropped"].clear()
    path.write_text(json.dumps(report), encoding="utf-8")
    assert capture(tmp_path, snapshots)[0] == records


def test_reclaim_is_measured_from_first_breach_and_returns_use_open():
    # 日线构造一条长时间走平、连续收低两天、第三天重返黄线的路径。
    calendar = list(range(1, 123))
    closes = np.array([10.0] * 119 + [9.0, 9.0, 10.0])
    raw = {"date": np.array(calendar), "open": np.full(122, 8.0), "close": closes}
    prices = Prices(raw, None)
    assert reclaim_label(prices, calendar, 120) == "2日内站回"
    assert prices.return_pct(121, 122) == 25.0
    assert prices.return_pct(121, 123) is None


def test_daily_comparison_removes_best_added_observation_only():
    def row(day, code, yellow_only, value):
        return {"date": day, "code": code, "yellow_only": yellow_only,
                "returns": {"5": {"status": "ok", "return_pct": value}}}

    rows = [row("2026-11-17", "A", False, 0), row("2026-11-17", "B", True, 10),
            row("2026-11-18", "C", False, 0), row("2026-11-18", "D", True, -6)]
    result = summarize(rows, 5)
    assert result["paired_delta_pp"] == 1
    assert result["affected_delta_without_best_added_pp"] == -1.5
    assert result["relaxed"]["loss_at_least_5_pct"] == 25
    assert result["best_added"] == {"date": "2026-11-17", "code": "B"}
