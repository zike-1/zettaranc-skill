"""东财个股资金流向本地存档：每天收盘后存全市场一份，另可一次性回补最近 120 个交易日。

为什么存：东财的主力 / 超大单 / 大单 / 中单 / 小单净流入是用 L2 逐笔算的，免费接口只给最近 120 个交易日，
每天存下来才有更长的历史做回测和画图。

数据源（都是东财公开接口，单位：元）：
- 全市场当天：push2 ``/api/qt/clist/get``，每页最多 100 只，约 60 页。f62 主力、f66 超大单、f72 大单、
  f78 中单、f84 小单净流入，f184 主力净占比 %，f6 成交额，f2 最新价，f3 涨跌幅 %，f124 行情时间（Unix 秒）。
- 单只回补：push2his ``/api/qt/stock/fflow/daykline/get``，f51..f56 = 日期、主力、小单、中单、大单、超大单。

规则：
- 交易日取行情时间 f124 的北京时间日期，不用运行当天日期；休市日再跑只会重写上一交易日的同一份。
- 行情时间早于 15:00 视为盘中数据，默认不存（``allow_intraday=True`` 才存，并标 source=clist_intraday）。
- 主力不等于大单 + 超大单（差 1 元以上）或字段是 "-"（停牌、新股未开板等）的行不存，计数报告。
- 收盘快照（source=clist）覆盖同一天的回补行；回补不覆盖已有的快照。
- 简称是存档当天的简称，只代表那一天，不回填到更早的日期。

存档位置：``data/em_moneyflow.sqlite``（data/ 不入库），或环境变量 ``EM_MONEYFLOW_DB``。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Shanghai")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
CLIST_URL = "https://push2.eastmoney.com/api/qt/clist/get"
DAYK_URL = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
# 沪深京 A 股：深主板/创业板、沪主板/科创板、北交所
FS_A = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
CLIST_FIELDS = "f12,f13,f14,f2,f3,f6,f62,f66,f72,f78,f84,f184,f124"
PAGE = 100
MIN_INTERVAL = 0.3  # 两次请求最少间隔（秒）

SCHEMA = """
CREATE TABLE IF NOT EXISTS em_moneyflow (
    trade_date INTEGER NOT NULL,   -- YYYYMMDD
    code       TEXT    NOT NULL,   -- 6 位代码
    market     INTEGER,            -- 东财市场号：1 沪，0 深/京
    main_net   REAL NOT NULL,      -- 主力净流入（元）= 大单 + 超大单
    super_net  REAL NOT NULL,
    large_net  REAL NOT NULL,
    mid_net    REAL NOT NULL,
    small_net  REAL NOT NULL,
    main_pct   REAL,               -- 主力净占比 %（东财口径，回补行为空）
    amount     REAL,               -- 成交额（元，回补行为空）
    close      REAL,
    pct_chg    REAL,
    name       TEXT,               -- 存档当天的简称
    source     TEXT NOT NULL,      -- clist / clist_intraday / daykline
    quote_time TEXT,               -- 东财行情时间（北京时间）
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (trade_date, code)
);
"""


def db_path() -> Path:
    env = os.environ.get("EM_MONEYFLOW_DB", "").strip()
    return Path(env) if env else Path(__file__).resolve().parent.parent / "data" / "em_moneyflow.sqlite"


def connect(path: Path | None = None) -> sqlite3.Connection:
    p = path or db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.executescript(SCHEMA)
    return conn


class _Client:
    def __init__(self, session: requests.Session | None = None, interval: float = MIN_INTERVAL):
        self.s = session or requests.Session()
        self.interval = interval
        self._last = 0.0

    def get_json(self, url: str, params: dict, retries: int = 3) -> dict | None:
        for attempt in range(retries):
            wait = self.interval - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            try:
                r = self.s.get(url, params=params, timeout=15,
                               headers={"User-Agent": UA, "Referer": "https://data.eastmoney.com/"})
                self._last = time.time()
                r.raise_for_status()
                return r.json()
            except (requests.RequestException, ValueError) as e:
                self._last = time.time()
                logger.warning("东财请求失败（第 %d 次）%s: %s", attempt + 1, url, e)
                time.sleep(1.5 * (attempt + 1))
        return None


def _num(v):
    if v is None or v == "-" or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


@dataclass
class SnapshotResult:
    trade_date: int | None = None
    quote_time: str = ""
    total: int = 0
    saved: int = 0
    skipped_missing: int = 0
    skipped_mismatch: int = 0
    intraday: bool = False
    error: str = ""
    dates_seen: dict = field(default_factory=dict)


def fetch_snapshot(client: _Client | None = None) -> tuple[list[dict], SnapshotResult]:
    """拉全市场当天资金流。返回 (原始行, 结果摘要)。"""
    c = client or _Client()
    res = SnapshotResult()
    rows: list[dict] = []
    pn = 1
    while True:
        d = c.get_json(CLIST_URL, dict(pn=pn, pz=PAGE, po=1, np=1, fltt=2, invt=2, fid="f12", fs=FS_A,
                                        fields=CLIST_FIELDS))
        data = (d or {}).get("data") or {}
        diff = data.get("diff") or []
        if d is None:
            res.error = f"第 {pn} 页请求失败"
            break
        if pn == 1:
            res.total = int(data.get("total") or 0)
        rows.extend(diff)
        if not diff or len(rows) >= res.total:
            break
        pn += 1
    if res.total and len(rows) < res.total and not res.error:
        res.error = f"只拿到 {len(rows)}/{res.total} 只"
    return rows, res


def save_snapshot(conn: sqlite3.Connection, rows: list[dict], res: SnapshotResult,
                  allow_intraday: bool = False) -> SnapshotResult:
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    good = []
    for x in rows:
        nets = [_num(x.get(k)) for k in ("f62", "f66", "f72", "f78", "f84")]
        ts = x.get("f124")
        if any(v is None for v in nets) or not isinstance(ts, (int, float)) or ts <= 0:
            res.skipped_missing += 1
            continue
        main, sup, large, mid, small = nets
        if abs(main - sup - large) > 1.0:
            res.skipped_mismatch += 1
            continue
        qt = datetime.fromtimestamp(ts, TZ)
        td = int(qt.strftime("%Y%m%d"))
        res.dates_seen[td] = res.dates_seen.get(td, 0) + 1
        good.append((td, qt, x, main, sup, large, mid, small))
    if not good:
        res.error = res.error or "没有可存的行"
        return res
    # 以出现最多的交易日为准；个别停牌股的行情时间停在更早的日子，不能算到今天
    td = max(res.dates_seen, key=res.dates_seen.get)
    qtimes = [qt for (d, qt, *_rest) in good if d == td]
    latest = max(qtimes)
    res.trade_date = td
    res.quote_time = latest.strftime("%Y-%m-%d %H:%M:%S")
    res.intraday = latest.hour < 15
    if res.intraday and not allow_intraday:
        res.error = f"行情时间 {res.quote_time} 早于收盘，未保存（盘中数据会变）"
        return res
    source = "clist_intraday" if res.intraday else "clist"
    batch = []
    for (d, qt, x, main, sup, large, mid, small) in good:
        if d != td:
            continue
        batch.append((d, str(x.get("f12")), x.get("f13"), main, sup, large, mid, small, _num(x.get("f184")),
                      _num(x.get("f6")), _num(x.get("f2")), _num(x.get("f3")), x.get("f14"), source,
                      qt.strftime("%Y-%m-%d %H:%M:%S"), now))
    conn.executemany(
        "INSERT OR REPLACE INTO em_moneyflow VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", batch)
    conn.commit()
    res.saved = len(batch)
    return res


def snapshot(conn: sqlite3.Connection | None = None, allow_intraday: bool = False,
             client: _Client | None = None) -> SnapshotResult:
    own = conn is None
    conn = conn or connect()
    try:
        rows, res = fetch_snapshot(client)
        if res.error and not rows:
            return res
        return save_snapshot(conn, rows, res, allow_intraday=allow_intraday)
    finally:
        if own:
            conn.close()


def fetch_history(code: str, client: _Client | None = None, limit: int = 120) -> list[tuple] | None:
    """单只股票最近 limit 个交易日（东财最多 120）。返回 None 表示请求失败。"""
    c = client or _Client()
    market = 1 if code.startswith("6") else 0  # 沪市 1；深市、北交所 0
    d = c.get_json(DAYK_URL, dict(secid=f"{market}.{code}", klt=101, lmt=limit, fields1="f1,f2,f3,f7",
                                  fields2="f51,f52,f53,f54,f55,f56"))
    if d is None:
        return None
    out = []
    for line in ((d.get("data") or {}).get("klines") or []):
        p = line.split(",")
        if len(p) < 6:
            continue
        vals = [_num(v) for v in p[1:6]]
        if any(v is None for v in vals):
            continue
        main, small, mid, large, sup = vals
        if abs(main - sup - large) > 1.0:
            continue
        out.append((int(p[0].replace("-", "")), code, market, main, sup, large, mid, small))
    return out


def backfill(codes: list[str], conn: sqlite3.Connection | None = None, client: _Client | None = None,
             progress_every: int = 200) -> dict:
    """逐只回补最近 120 个交易日；已有收盘快照的日子不覆盖。"""
    own = conn is None
    conn = conn or connect()
    c = client or _Client()
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    stats = {"codes": len(codes), "ok": 0, "failed": [], "empty": 0, "rows": 0}
    try:
        for i, code in enumerate(codes, 1):
            hist = fetch_history(code, c)
            if hist is None:
                stats["failed"].append(code)
            elif not hist:
                stats["empty"] += 1
            else:
                cur = conn.executemany(
                    "INSERT OR IGNORE INTO em_moneyflow (trade_date, code, market, main_net, super_net, large_net, "
                    "mid_net, small_net, source, fetched_at) VALUES (?,?,?,?,?,?,?,?,'daykline',?)",
                    [h + (now,) for h in hist])
                stats["rows"] += cur.rowcount
                stats["ok"] += 1
            if i % 50 == 0:
                conn.commit()
            if progress_every and i % progress_every == 0:
                print(f"回补 {i}/{len(codes)}，新增 {stats['rows']} 行，失败 {len(stats['failed'])}", flush=True)
        conn.commit()
    finally:
        if own:
            conn.close()
    return stats


def status(conn: sqlite3.Connection | None = None) -> dict:
    own = conn is None
    conn = conn or connect()
    try:
        cur = conn.execute("SELECT COUNT(*), COUNT(DISTINCT code), MIN(trade_date), MAX(trade_date) FROM em_moneyflow")
        n, ncode, lo, hi = cur.fetchone()
        by_src = dict(conn.execute("SELECT source, COUNT(*) FROM em_moneyflow GROUP BY source").fetchall())
        recent = conn.execute(
            "SELECT trade_date, COUNT(*), SUM(source='clist') FROM em_moneyflow GROUP BY trade_date "
            "ORDER BY trade_date DESC LIMIT 5").fetchall()
        return {"db": str(db_path()), "rows": n, "codes": ncode, "first": lo, "last": hi, "by_source": by_src,
                "recent": [{"date": d, "rows": r, "snapshot_rows": s} for d, r, s in recent]}
    finally:
        if own:
            conn.close()
