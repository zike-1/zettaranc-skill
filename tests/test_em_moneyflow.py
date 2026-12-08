"""em_moneyflow：收盘快照的保存规则与回补不覆盖快照（不联网）。"""

from datetime import datetime

from modules import em_moneyflow as em


def _ts(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=em.TZ).timestamp())


def _row(code, main, sup, large, mid=1.0, small=-1.0, t="2026-11-06 15:30:00", amount=1e8):
    return {"f12": code, "f13": 1 if code.startswith("6") else 0, "f14": "测试", "f2": 10.0, "f3": 1.0,
            "f6": amount, "f62": main, "f66": sup, "f72": large, "f78": mid, "f84": small, "f184": 1.2,
            "f124": _ts(t)}


def test_snapshot_rules(tmp_path):
    conn = em.connect(tmp_path / "mf.sqlite")
    rows = [
        _row("600036", 30.0, 10.0, 20.0),
        _row("000001", -5.0, -2.0, -3.0),
        _row("000002", "-", "-", "-", amount="-"),             # 停牌：字段是 "-"
        _row("300750", 99.0, 10.0, 20.0),                       # 主力 ≠ 大 + 超大
        _row("600000", 3.0, 1.0, 2.0, t="2026-10-20 15:00:00"),  # 停在更早的日子
    ]
    res = em.save_snapshot(conn, rows, em.SnapshotResult(total=len(rows)))
    assert res.trade_date == 20261106
    assert res.saved == 2
    assert res.skipped_missing == 1
    assert res.skipped_mismatch == 1
    got = dict(conn.execute("SELECT code, main_net FROM em_moneyflow").fetchall())
    assert got == {"600036": 30.0, "000001": -5.0}


def test_intraday_not_saved_by_default(tmp_path):
    conn = em.connect(tmp_path / "mf.sqlite")
    rows = [_row("600036", 30.0, 10.0, 20.0, t="2026-11-06 10:31:00")]
    res = em.save_snapshot(conn, rows, em.SnapshotResult(total=1))
    assert res.saved == 0 and res.intraday and "早于收盘" in res.error
    res = em.save_snapshot(conn, rows, em.SnapshotResult(total=1), allow_intraday=True)
    assert res.saved == 1
    assert conn.execute("SELECT source FROM em_moneyflow").fetchone()[0] == "clist_intraday"


def test_backfill_does_not_overwrite_snapshot(tmp_path, monkeypatch):
    conn = em.connect(tmp_path / "mf.sqlite")
    em.save_snapshot(conn, [_row("600036", 30.0, 10.0, 20.0)], em.SnapshotResult(total=1))
    hist = [(20261105, "600036", 1, 7.0, 3.0, 4.0, 0.0, 0.0), (20261106, "600036", 1, 999.0, 499.0, 500.0, 0.0, 0.0)]
    monkeypatch.setattr(em, "fetch_history", lambda code, client=None, limit=120: hist)
    stats = em.backfill(["600036"], conn=conn, progress_every=0)
    assert stats["ok"] == 1 and stats["rows"] == 1
    got = dict(conn.execute("SELECT trade_date, main_net FROM em_moneyflow").fetchall())
    assert got == {20261105: 7.0, 20261106: 30.0}


def test_history_field_order(monkeypatch):
    payload = {"data": {"klines": ["2026-11-06,110.0,-20.0,30.0,50.0,60.0", "2026-11-05,-,1,1,1,1"]}}

    class C:
        def get_json(self, url, params, retries=3):
            assert params["secid"] == "0.920992"
            return payload

    rows = em.fetch_history("920992", C())
    assert rows == [(20261106, "920992", 0, 110.0, 60.0, 50.0, 30.0, -20.0)]
