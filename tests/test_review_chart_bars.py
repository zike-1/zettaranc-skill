import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest


def run_review(tmp_path, payload, *options):
    return subprocess.run(
        [sys.executable, "-B", "-m", "modules.cli", "review", "--codes", "00700.HK", "--bars-stdin", *options],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "DB_PATH": str(tmp_path / "absent.db"), "TDX_DIR": str(tmp_path / "absent-tdx"),
             "PYTHONIOENCODING": "utf-8"},
        input=json.dumps(payload), encoding="utf-8", capture_output=True, check=False,
    )


def chart_payload():
    bars = []
    start = date(2025, 1, 1)
    for offset in range(180):
        day = start + timedelta(days=offset)
        if day.weekday() < 5:
            price = 100 + offset / 10
            bars.append({"date": day.isoformat(), "open": price, "high": price + 1, "low": price - 1,
                         "close": price, "volume": 10_000})
    return {"symbol": "00700.HK", "bars": bars}


def test_chart_bars_compute_every_indicator_without_local_kline_files(tmp_path):
    payload = chart_payload()
    result = run_review(tmp_path, payload)
    assert result.returncode == 0, result.stderr
    item = json.loads(result.stdout)["items"][0]
    view = item["view"]
    last = payload["bars"][-1]
    assert not view["error"]
    assert view["as_of"] == last["date"].replace("-", "")
    assert view["close"] == last["close"]
    assert view["boll_day"] and view["boll_week"]
    assert view["white"] > 100 and view["yellow"] > 100
    assert any("主图" in note for note in item["notes"])
    assert all("未复权" not in note for note in item["notes"])
    assert not (tmp_path / "absent.db").exists()


@pytest.mark.parametrize("bad_input", ["symbol", "duplicate", "history"])
def test_chart_bars_reject_another_security_duplicate_dates_and_history(tmp_path, bad_input):
    payload = chart_payload()
    options = []
    if bad_input == "symbol":
        payload["symbol"] = "00981.HK"
    elif bad_input == "duplicate":
        payload["bars"].append(payload["bars"][-1])
    else:
        options.extend(["--date", "20250101"])
    result = run_review(tmp_path, payload, *options)
    assert result.returncode == 2
    assert not result.stdout
    assert not (tmp_path / "absent.db").exists()
