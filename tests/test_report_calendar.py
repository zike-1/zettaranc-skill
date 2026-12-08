from datetime import datetime
from pathlib import Path
import json
from modules.daily_selection_report import manual_session, report_for_session, signal_report_valid
from modules.dsh_watchlist_sync import write_picks_file

def archive(root, day, *, backfilled=False):
    date = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    report = {"date":date, "data_date":day, "picks":[], "blocks":[{"known":True}], "selection":{"scanned":10,"errors":0},
              "dsh_sync":{"ok":True}, "backfilled":backfilled,
              "generated_at":"2026-11-21 17:05" if backfilled else f"{date} 17:05"}
    (root / f"{date}.json").write_text(json.dumps(report), encoding="utf8")
    return report

def test_saturday_recovers_friday_and_excludes_it_from_forward_samples(tmp_path):
    calendar = ["20261118", "20261119"]
    archive(tmp_path, "20261119")
    now = datetime(2026, 11, 21, 9)
    assert manual_session(tmp_path, now, calendar, "20261120") == ("20261120", "20261120")
    report = archive(tmp_path, "20261120", backfilled=True)
    assert report_for_session(tmp_path, "20261120") == "2026-11-20"
    assert not signal_report_valid(report)
    assert manual_session(tmp_path, now, calendar, "20261120") == ("", "20261120")

def test_multiple_gaps_pick_last_actual_session_and_skip_unclosed_today(tmp_path):
    archive(tmp_path, "20260930")
    archive(tmp_path, "20261014")
    calendar = ["20260930", "20261009", "20261012", "20261013", "20261014"]
    assert manual_session(tmp_path, datetime(2026,10,15,10), calendar, "20261015") == ("20261013","20261014")
    assert manual_session(tmp_path, datetime(2026,10,8,17), calendar, "20260930") == ("","20260930")

def test_older_archive_cannot_replace_newer_picks(tmp_path):
    file = tmp_path / "picks.json"
    assert write_picks_file([], "2026-11-20", file).ok
    assert not write_picks_file([], "2026-11-19", file).ok
    assert json.loads(file.read_text(encoding="utf8"))["date"] == "2026-11-20"
