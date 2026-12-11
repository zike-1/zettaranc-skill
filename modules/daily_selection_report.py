"""每日选股报告：只给技能的判断结论，不铺数据。

先 ``collect_report`` 收集成一份 dict（同时存 JSON，供历史表现跟踪和工作台同步），
再由 ``modules.daily_report_html`` 渲染成 HTML。内容：

1. 大盘：活跃市值多空 + 次日翻转门槛。只作背景，不否决个股；
2. 持仓：DSH「持仓」分组。加仓 = 今日 B1（连续几天），另列放飞和卖出信号；
3. 今日选股：本地跑移植的通达信选股公式（modules.tdx_formulas，沪深主板），按技能的卖出信号等
   条件过滤，每只只给买入理由；通达信自己的一键选股结果文件只用来对照；
4. 红利组：通达信行业 电力(T0102) / 银行(T1001) / 保险(T1003)，只列今日 B1 且白线高于黄线的个股；
5. 历史入选表现：之前入选的票 5 / 10 个交易日后的涨跌，对比上证指数。

本地通达信还没下载当天数据时，用实时行情补当天一根：通达信 TQ 优先，其次腾讯 / 同花顺 / 东财（见 ``prepare_today_overlay``）。
数据只读：通达信目录（blocknew、hq_cache）和 DSH 自选文件都不写。
判断规则全部来自技能已有信号和知识库（放飞见 knowledge/trading-core.md 第 7 层），不是投资建议。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import statistics
import struct
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

HOLDING_GROUP_NAME = "持仓"


# ───────────────────────── 配置（.env / 环境变量，调用时读取） ─────────────────────────


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def default_tdx_dir() -> Path | None:
    """通达信安装目录（TDX_DIR）。"""
    return Path(_env("TDX_DIR")) if _env("TDX_DIR") else None


def default_watch_files() -> tuple[Path | None, Path | None]:
    """DSH 工作台自选文件：DSH_WATCHLIST_FILE，或工作台目录（ZT_DSH_HOME，其次 DSH_HOME）下的 watchlists.json。

    ZT_DSH_HOME 优先：系统里常有给其他 DSH 安装用的 DSH_HOME 环境变量，它会盖过技能 .env 里的同名设置
    （2026-11-04 晚的定时任务因此读错目录：持仓为空、选股名单没交给工作台）。都没配置时不读自选。
    """
    home = _env("ZT_DSH_HOME") or _env("DSH_HOME")
    if _env("DSH_WATCHLIST_FILE"):
        watch = Path(_env("DSH_WATCHLIST_FILE"))
    elif home:
        watch = Path(home) / "watchlists.json"
    else:
        return None, None
    return watch, watch.with_name("watchlist-groups.json")


def configured_blocks() -> tuple[str, ...]:
    """报告要跑的选股名（ZT_REPORT_BLOCKS，逗号分隔），如「B1选股,金砖共振」。"""
    return tuple(name.strip() for name in _env("ZT_REPORT_BLOCKS").split(",") if name.strip())


def tdx_formula_names() -> dict[str, str]:
    """报告里的选股名 → 通达信里的公式名（ZT_TDX_FORMULA_MAP，如「B1选股=我的B1,金砖共振=我的金砖」）。
    不在表里的选股名直接当公式名用。"""
    mapping: dict[str, str] = {}
    for item in _env("ZT_TDX_FORMULA_MAP").replace("；", ",").replace(";", ",").split(","):
        if "=" in item:
            left, right = item.split("=", 1)
            if left.strip() and right.strip():
                mapping[left.strip()] = right.strip()
    return mapping


#: 红利组：通达信行业代码前缀 → 显示名（tdxzs3.cfg：电力 T0102、银行 T1001、保险 T1003）
DIVIDEND_INDUSTRIES = {"T0102": "电力", "T1001": "银行", "T1003": "保险"}
#: 卖出信号回看几个交易日
SELL_LOOKBACK = 5
BUY_STRATEGIES = {"B1", "SB1", "超级B1"}
SELL_STRATEGIES = {"S1", "S2", "S3", "四块砖翻绿"}
#: 技能里「四块砖翻绿」是任何一次红砖转绿（持仓止损信号），选股时不一票否决，见 selection_exclusion
BRICK_FLIP = "四块砖翻绿"
#: 中阳 / 大阳放飞门槛（knowledge/trading-core.md：4% 中阳、7% 大阳）
MID_YANG_PCT = 4.0
BIG_YANG_PCT = 7.0
BOLL_PERIOD = 20
BOLL_WIDTH = 2.0
#: 单只分析取的日线根数（analyze_core 与砖块状态共用）；周线 BOLL 另取 400 根
ANALYZE_DAYS = 250
#: 历史表现看入选后第几个交易日
FOLLOW_UP_DAYS = (5, 10)
#: 活跃市值走势图显示多少天
AMV_SERIES_DAYS = 60
#: 实时行情每批多少只、批间隔几秒（免费接口，串行限速；东财另有自己的 1 秒节流）
QUOTE_BATCH = 50
QUOTE_PAUSE = 0.6
#: 收盘后多久才补当天 K 线
QUOTE_AFTER = (15, 5)
#: 判断最近一个交易日用的几只沪市权重股：休市日、开盘前它们的行情时间停在上一个交易日
SESSION_PROBES = ("600519", "601318", "600036")


# ───────────────────────── 通达信文件（只读） ─────────────────────────


def parse_block_cfg(raw: bytes) -> dict[str, str]:
    """blocknew.cfg：每条 120 字节，前 50 字节板块名、后 70 字节文件代码，GBK。返回 名称 → 代码。"""
    blocks: dict[str, str] = {}
    for offset in range(0, len(raw) - 119, 120):
        record = raw[offset : offset + 120]
        name = record[:50].split(b"\0")[0].decode("gbk", "replace").strip()
        code = record[50:120].split(b"\0")[0].decode("gbk", "replace").strip()
        if name and code:
            blocks[name] = code
    return blocks


def parse_blk(text: str) -> list[str]:
    """板块文件：每行「市场位 + 6 位代码」，1=沪 0=深 2=北。返回 6 位代码，去重保序。"""
    codes: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if len(line) == 7 and line.isdigit() and line[0] in "012" and line[1:] not in codes:
            codes.append(line[1:])
    return codes


def parse_block_dat(raw: bytes) -> list[tuple[str, str, float]]:
    """板块旁边的 .dat：每只 80 字节，返回 [(6 位代码, 入选日 YYYYMMDD, 入选日收盘价)]。

    只用已核对过的字段：第 2~7 字节代码，第 33 字节起 uint32 日期、第 37 字节起 float32 价格。
    2026-11-03 核对：确认战法 25 只代码与 .blk 完全一致，9 只的价格等于当天通达信收盘价。
    其余字节含义不明，不读。
    """
    rows: list[tuple[str, str, float]] = []
    for offset in range(0, len(raw) - 79, 80):
        record = raw[offset : offset + 80]
        code = record[2:8].decode("ascii", "replace")
        if not code.isdigit():
            continue
        day = struct.unpack("<I", record[33:37])[0]
        price = struct.unpack("<f", record[37:41])[0]
        rows.append((code, str(day), round(price, 2)))
    return rows


def parse_industry_cfg(text: str, prefixes: dict[str, str]) -> dict[str, str]:
    """tdxhy.cfg：`市场|代码|T行业|||X行业`。返回 代码 → 行业显示名（只保留 prefixes 命中的）。"""
    result: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) < 3:
            continue
        for prefix, label in prefixes.items():
            if parts[2].startswith(prefix):
                result[parts[1]] = label
                break
    return result


@dataclass
class SelectionBlock:
    name: str
    codes: list[str]
    updated_at: datetime | None
    missing: bool = False


def read_selection_block(tdx_dir: Path, name: str, trade_date: str = "") -> SelectionBlock:
    """读通达信一键选股的结果，用来和本地移植公式的结果对照。

    以 .dat 里入选日等于 trade_date 的记录为准，没有 .dat 时退回 .blk。2026-11-03 核对：
    金砖共振 .blk 为空而 .dat 有 6 只，用户截图的通达信选股结果正是这 6 只；确认战法两份一致。
    """
    blocknew = tdx_dir / "T0002" / "blocknew"
    try:
        mapping = parse_block_cfg((blocknew / "blocknew.cfg").read_bytes())
    except OSError:
        return SelectionBlock(name, [], None, missing=True)
    code = mapping.get(name)
    if code is None:
        return SelectionBlock(name, [], None, missing=True)
    path = blocknew / f"{code}.blk"
    try:
        codes = parse_blk(path.read_bytes().decode("gbk", "replace"))
        updated = datetime.fromtimestamp(path.stat().st_mtime)
    except OSError:
        return SelectionBlock(name, [], None, missing=True)
    dat_path = blocknew / f"{code}.dat"
    if trade_date and dat_path.is_file():
        try:
            codes = list(dict.fromkeys(c for c, day, _ in parse_block_dat(dat_path.read_bytes()) if day == trade_date))
            updated = max(updated, datetime.fromtimestamp(dat_path.stat().st_mtime))
        except OSError as e:
            logger.warning("读 %s 失败，退回 .blk: %s", dat_path, e)
    return SelectionBlock(name, codes, updated)


def compare_with_tdx(local: list[str], block: SelectionBlock, trade_date: str) -> dict:
    """本地公式结果与通达信一键选股对照。通达信文件不是该交易日收盘后（15:00 以后）写的就不对照。"""
    close_time = datetime.strptime(trade_date, "%Y%m%d").replace(hour=15) if trade_date else None
    fresh = bool(block.updated_at and close_time and block.updated_at >= close_time)
    info = {
        "count": len(block.codes),
        "updated_at": f"{block.updated_at:%Y-%m-%d %H:%M}" if block.updated_at else "",
        "fresh": fresh,
        "missing": block.missing,
    }
    if fresh:
        info["only_local"] = [c for c in local if c not in block.codes]
        info["only_tdx"] = [c for c in block.codes if c not in local]
    return info


def read_dividend_universe(tdx_dir: Path) -> dict[str, str]:
    path = tdx_dir / "T0002" / "hq_cache" / "tdxhy.cfg"
    try:
        return parse_industry_cfg(path.read_bytes().decode("gbk", "replace"), DIVIDEND_INDUSTRIES)
    except OSError:
        return {}


def read_dsh_watchlist(watch_file: Path | None, groups_file: Path | None) -> tuple[list[str], list[str]]:
    """DSH 终端的 A 股自选（只读）。返回 (持仓, 其余自选)，6 位代码；没配置工作台时为空。"""
    if watch_file is None or groups_file is None:
        return [], []
    try:
        watch = json.loads(watch_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    holding_ids: set[str] = set()
    try:
        groups = json.loads(groups_file.read_text(encoding="utf-8")).get("groups", [])
        holding_ids = {g["id"] for g in groups if g.get("name") == HOLDING_GROUP_NAME}
    except (OSError, ValueError, KeyError):
        pass
    holdings: list[str] = []
    others: list[str] = []
    for row in watch.get("cn", []):
        code = str(row.get("symbol", "")).split(".")[0]
        if len(code) != 6 or not code.isdigit():
            continue
        (holdings if holding_ids & set(row.get("groups", [])) else others).append(code)
    return holdings, others


# ───────────────────────── 当天 K 线（实时行情补齐） ─────────────────────────


@dataclass
class OverlayResult:
    trade_date: str = ""
    applied: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)
    error: str = ""
    #: 每个来源补上了几只，如 {"通达信": 3, "腾讯": 1}
    sources: dict[str, int] = field(default_factory=dict)


def quote_sources() -> list[tuple[str, object]]:
    """补当天 K 线的行情来源，按顺序尝试：通达信 TQ（通达信开着时）→ 腾讯 → 同花顺（配置了 Key 才用）→ 东财。

    每个来源是 ``fetch(codes) -> {6 位代码: 行情 dict}``，字段口径同 tencent_quote。上一个来源失败或没给的票
    交给下一个。通达信优先：数据和本地 .day 同源，2026-11-05 实测逐项一致。
    """
    from modules.a_stock_data_client import eastmoney_quote, tencent_quote
    from modules.hithink_client import HithinkFinanceClient
    from modules.tdx_tq import tdx_running, tq_dir, tq_quote

    sources: list[tuple[str, object]] = []
    tq_path = tq_dir()
    if tq_path is not None and (tq_path / "tqcenter.py").is_file() and tdx_running():
        sources.append(("通达信", tq_quote))
    sources.append(("腾讯", tencent_quote))
    hithink = HithinkFinanceClient()
    if hithink.is_configured:
        sources.append(("同花顺", hithink.quote_bars))
    sources.append(("东财", eastmoney_quote))
    return sources


def fill_today_bars(
    local: dict[str, tuple[float, str]], sources: list[tuple[str, object]], pause: float = QUOTE_PAUSE
) -> tuple[dict[str, dict], OverlayResult]:
    """逐个来源补当天 K 线。上一个来源请求失败或没返回的票才交给下一个；停牌、昨收对不上的不再重试。"""
    result = OverlayResult()
    overlay: dict[str, dict] = {}
    pending = list(local)
    failures: list[str] = []
    for name, fetch in sources:
        if not pending:
            break
        missing: list[str] = []
        for start in range(0, len(pending), QUOTE_BATCH):
            batch = pending[start : start + QUOTE_BATCH]
            try:
                quotes = fetch(batch)
            except (OSError, ValueError) as e:
                failures.append(f"{name}：{e}")
                missing.extend(pending[start:])
                break
            for code in batch:
                quote = quotes.get(code)
                if quote is None:
                    missing.append(code)
                    continue
                bar, reason = quote_to_bar(quote, *local[code])
                if bar is not None:
                    overlay[code] = bar
                    result.sources[name] = result.sources.get(name, 0) + 1
                    result.trade_date = max(result.trade_date, bar["trade_date"])
                elif reason:
                    result.skipped.append((code, f"{reason}（{name}）"))
            if start + QUOTE_BATCH < len(pending) and not getattr(fetch, "local", False):
                time.sleep(pause)
        pending = missing
    result.skipped.extend((code, "各行情来源都没有") for code in pending)
    if failures:
        result.error = "；".join(failures)
    result.applied = len(overlay)
    return overlay, result


def quote_to_bar(quote: dict, local_close: float, local_date: str) -> tuple[dict | None, str]:
    """实时行情（通达信 TQ / 腾讯 / 同花顺 / 东财，同一口径）→ 当天未复权 K 线。返回 (bar, 跳过原因)。

    昨收和本地最后一根收盘对不上时跳过：多半是今天除权除息，本地除权文件还没有这条记录，
    硬拼会让复权口径错位。
    """
    when = str(quote.get("quote_time", ""))[:8]
    if len(when) != 8 or not when.isdigit():
        return None, "行情没有时间"
    if when <= local_date:
        return None, ""  # 本地已有当天
    if quote.get("volume_lots") == 0:
        return None, "停牌或无成交"
    # 只补紧挨着本地最后一根的那一天：中间缺了交易日硬接上去，均线和「近 5 日」信号都会算错。
    # 没有节假日表，按工作日数：节后第一天本地还没下载时也会跳过，报告里写明原因，宁缺勿错。
    from modules.tdx_local_client import business_days_behind

    gap = business_days_behind(local_date, datetime.strptime(when, "%Y%m%d").date())
    if gap > 1:
        return None, f"本地日线停在 {local_date}，中间缺 {gap - 1} 个工作日，先在通达信下载盘后数据"
    if not quote.get("price") or not quote.get("volume_lots"):
        return None, "停牌或无成交"
    if abs(float(quote["last_close"]) - local_close) > 0.011:
        return None, f"昨收 {quote['last_close']} 与本地 {local_close} 不符（可能今天除权）"
    return {
        "trade_date": when,
        "open": float(quote["open"]),
        "high": float(quote["high"]),
        "low": float(quote["low"]),
        "close": float(quote["price"]),
        "volume_shares": float(quote["volume_lots"]) * 100,
        "amount_yuan": float(quote["amount_wan"]) * 10000,
    }, ""


MAX_MULTIDAY_GAP = 15
_TENCENT_KLINE_HOSTS = ("https://web.ifzq.gtimg.cn", "https://ifzq.gtimg.cn")


def _probe_pytdx_host(timeout: float = 1.5) -> tuple[str, int] | None:
    """并发探测可用的通达信公开行情主站，最快连通者胜出；全部不通返回 None。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import socket

    try:
        from pytdx.config.hosts import hq_hosts
    except ImportError:
        return None
    candidates = [(ip, int(port)) for _, ip, port in hq_hosts[:16]]
    if not candidates:
        return None

    def try_one(addr: tuple[str, int]) -> tuple[str, int] | None:
        try:
            with socket.create_connection(addr, timeout=timeout):
                return addr
        except OSError:
            return None

    with ThreadPoolExecutor(max_workers=min(8, len(candidates))) as pool:
        futures = [pool.submit(try_one, c) for c in candidates]
        for fut in as_completed(futures):
            hit = fut.result()
            if hit is not None:
                return hit
    return None


def recent_index_trade_dates(count: int = 25) -> list[str]:
    """拉取上证指数最近若干根日线日期（YYYYMMDD），供本地通达信滞后时核定最近已收盘交易日。"""
    import urllib.request

    host = _probe_pytdx_host()
    if host is not None:
        try:
            from pytdx.hq import TdxHq_API

            api = TdxHq_API(raise_exception=False)
            if api.connect(host[0], host[1], time_out=3):
                try:
                    bars = api.get_index_bars(9, 1, "000001", 0, count) or []
                    days = sorted({f"{int(b['year']):04d}{int(b['month']):02d}{int(b['day']):02d}" for b in bars if b.get("vol", 0) > 0})
                    if days:
                        return days
                finally:
                    api.disconnect()
        except Exception:  # noqa: BLE001
            pass

    for base in _TENCENT_KLINE_HOSTS:
        try:
            url = f"{base}/appstock/app/fqkline/get?param=sh000001,day,,,{count},"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                payload = json.loads(resp.read().decode("utf-8", "ignore"))
            rows = ((payload.get("data") or {}).get("sh000001") or {}).get("day") or []
            days = sorted({str(r[0]).replace("-", "")[:8] for r in rows if isinstance(r, list) and r})
            if days:
                return [d for d in days if len(d) == 8 and d.isdigit()]
        except Exception:  # noqa: BLE001
            continue
    return []


def _fetch_index_tail_bars(local_close: float, local_date: str, limit_day: str, count: int = 25) -> list[dict]:
    """补齐上证指数 000001.SH 缺失的未复权日线（供入选后表现对比基准使用）。"""
    import urllib.request

    host = _probe_pytdx_host()
    if host is not None:
        try:
            from pytdx.hq import TdxHq_API

            api = TdxHq_API(raise_exception=False)
            if api.connect(host[0], host[1], time_out=3):
                try:
                    bars = api.get_index_bars(9, 1, "000001", 0, count) or []
                    parsed = [
                        {
                            "trade_date": f"{int(b['year']):04d}{int(b['month']):02d}{int(b['day']):02d}",
                            "open": float(b["open"]),
                            "high": float(b["high"]),
                            "low": float(b["low"]),
                            "close": float(b["close"]),
                            "volume_shares": float(b["vol"]) * 100.0,
                            "amount_yuan": float(b["amount"]),
                        }
                        for b in bars
                        if float(b.get("close", 0)) > 0
                    ]
                    overlap = next((b for b in parsed if b["trade_date"] == local_date), None)
                    if overlap is not None and abs(overlap["close"] - local_close) <= max(0.05, local_close * 0.001):
                        tail = [b for b in parsed if local_date < b["trade_date"] <= limit_day]
                        if tail:
                            return tail
                finally:
                    api.disconnect()
        except Exception:  # noqa: BLE001
            pass

    for base in _TENCENT_KLINE_HOSTS:
        try:
            url = f"{base}/appstock/app/fqkline/get?param=sh000001,day,,,{count},"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                payload = json.loads(resp.read().decode("utf-8", "ignore"))
            rows = ((payload.get("data") or {}).get("sh000001") or {}).get("day") or []
            parsed = [
                {
                    "trade_date": str(r[0]).replace("-", "")[:8],
                    "open": float(r[1]),
                    "close": float(r[2]),
                    "high": float(r[3]),
                    "low": float(r[4]),
                    "volume_shares": float(r[5]) * 100.0,
                    "amount_yuan": float(r[2]) * float(r[5]) * 100.0,
                }
                for r in rows
                if isinstance(r, list) and len(r) >= 6 and float(r[2]) > 0
            ]
            overlap = next((b for b in parsed if b["trade_date"] == local_date), None)
            if overlap is not None and abs(overlap["close"] - local_close) <= max(0.05, local_close * 0.001):
                tail = [b for b in parsed if local_date < b["trade_date"] <= limit_day]
                if tail:
                    return tail
        except Exception:  # noqa: BLE001
            continue
    return []


def _fetch_tq_multiday(
    pending: dict[str, tuple[float, str]], count: int, limit_day: str, closing_day: str
) -> tuple[dict[str, list[dict]], dict[str, str], str]:
    """优先用运行中的通达信 TQ 批量补多日日线（同时校验前复权重合位，自动排除缺口内除权票）。"""
    from modules import tdx_tq
    from modules.tdx_local_client import to_symbol, to_ts_code

    filled: dict[str, list[dict]] = {}
    reasons: dict[str, str] = {}
    codes = list(pending)
    if not codes:
        return filled, reasons, ""
    try:
        for start in range(0, len(codes), QUOTE_BATCH):
            batch = codes[start : start + QUOTE_BATCH]
            wanted = {to_ts_code(to_symbol(c)): c for c in batch}
            with tdx_tq._lock:
                tq = tdx_tq._client()
                import contextlib
                import sys

                with contextlib.redirect_stdout(sys.stderr):
                    raw = tq.get_market_data(
                        field_list=["Open", "High", "Low", "Close", "Volume", "Amount"],
                        stock_list=list(wanted),
                        period="1d",
                        count=count,
                        dividend_type="none",
                    )
                    front = tq.get_market_data(
                        field_list=["Close"],
                        stock_list=list(wanted),
                        period="1d",
                        count=count,
                        dividend_type="front",
                    )
            if not isinstance(raw, dict) or "Close" not in raw:
                raise OSError("TQ 未返回多日日线")
            closes = raw["Close"]
            for ts_code, code in wanted.items():
                if ts_code not in closes.columns:
                    continue
                local_close, local_date = pending[code]
                col = closes[ts_code].dropna()
                if col.empty:
                    continue
                idx_dates = [
                    idx.strftime("%Y%m%d") if hasattr(idx, "strftime") else str(idx).replace("-", "")[:8]
                    for idx in col.index
                ]
                if local_date not in idx_dates:
                    continue
                pos = idx_dates.index(local_date)
                raw_overlap = float(col.iloc[pos])
                try:
                    front_col = front["Close"][ts_code].dropna()
                    front_dates = [
                        idx.strftime("%Y%m%d") if hasattr(idx, "strftime") else str(idx).replace("-", "")[:8]
                        for idx in front_col.index
                    ]
                    front_overlap = float(front_col.iloc[front_dates.index(local_date)])
                except (KeyError, ValueError, IndexError, TypeError):
                    continue
                if abs(front_overlap - raw_overlap) > 1e-4 or abs(raw_overlap - local_close) > 0.011:
                    reasons[code] = f"缺口期间存在除权或昨收不符（本地 {local_date} 收 {local_close}）"
                    continue
                bars_list: list[dict] = []
                for k in range(pos + 1, len(idx_dates)):
                    d = idx_dates[k]
                    if d > limit_day:
                        continue
                    vol_sh = float(raw["Volume"][ts_code].iloc[k])
                    close_px = float(raw["Close"][ts_code].iloc[k])
                    if close_px <= 0 or vol_sh <= 0:
                        continue
                    bars_list.append({
                        "trade_date": d,
                        "open": float(raw["Open"][ts_code].iloc[k]),
                        "high": float(raw["High"][ts_code].iloc[k]),
                        "low": float(raw["Low"][ts_code].iloc[k]),
                        "close": close_px,
                        "volume_shares": vol_sh,
                        "amount_yuan": float(raw["Amount"][ts_code].iloc[k]) * 10000.0,
                    })
                if closing_day and (not bars_list or bars_list[-1]["trade_date"] != closing_day):
                    reasons[code] = "停牌或无成交"
                    continue
                if bars_list:
                    filled[code] = bars_list
    except Exception as e:  # noqa: BLE001
        return filled, reasons, f"通达信多日日线：{e}"
    finally:
        tdx_tq.close()
    return filled, reasons, ""


def _fetch_pytdx_multiday(
    pending: dict[str, tuple[float, str]], count: int, limit_day: str, closing_day: str
) -> tuple[dict[str, list[dict]], dict[str, str], str]:
    """通达信客户端未启动时，经 pytdx 直连公开行情主站并发拉取缺失的多日未复权日线。"""
    from concurrent.futures import ThreadPoolExecutor
    from modules.tdx_local_client import to_symbol

    filled: dict[str, list[dict]] = {}
    reasons: dict[str, str] = {}
    if not pending:
        return filled, reasons, ""
    host = _probe_pytdx_host()
    if host is None:
        return filled, reasons, "pytdx 无法连通公开行情主站"
    try:
        from pytdx.hq import TdxHq_API
    except ImportError as e:
        return filled, reasons, f"pytdx 不可用：{e}"

    items = [c for c in pending if to_symbol(c)[:2] in ("sh", "sz")]
    if not items:
        return filled, reasons, ""
    workers = min(6, max(1, (len(items) + 199) // 200))
    chunks = [items[i::workers] for i in range(workers)]

    def run_chunk(chunk: list[str]) -> tuple[dict[str, list[dict]], dict[str, str], str]:
        local_filled: dict[str, list[dict]] = {}
        local_reasons: dict[str, str] = {}
        api = TdxHq_API(raise_exception=False)
        if not api.connect(host[0], host[1], time_out=4):
            return local_filled, local_reasons, f"连接 {host[0]}:{host[1]} 失败"
        try:
            for code in chunk:
                sym = to_symbol(code)
                market = 1 if sym[:2] == "sh" else 0
                code6 = sym[2:]
                local_close, local_date = pending[code]
                raw_bars = api.get_security_bars(9, market, code6, 0, count)
                if not raw_bars:
                    continue
                parsed = []
                for b in raw_bars:
                    d = f"{int(b['year']):04d}{int(b['month']):02d}{int(b['day']):02d}"
                    c_px = float(b.get("close", 0))
                    v_lots = float(b.get("vol", 0))
                    if c_px <= 0:
                        continue
                    parsed.append({
                        "trade_date": d,
                        "open": float(b["open"]),
                        "high": float(b["high"]),
                        "low": float(b["low"]),
                        "close": c_px,
                        "volume_shares": v_lots * 100.0,
                        "amount_yuan": float(b.get("amount", 0.0)),
                    })
                overlap_idx = next((i for i, b in enumerate(parsed) if b["trade_date"] == local_date), None)
                if overlap_idx is None:
                    continue
                if abs(parsed[overlap_idx]["close"] - local_close) > 0.011:
                    local_reasons[code] = f"重合日 {local_date} 收盘 {parsed[overlap_idx]['close']} 与本地 {local_close} 不符"
                    continue
                tail = [
                    b for b in parsed[overlap_idx + 1 :]
                    if b["trade_date"] <= limit_day and b["volume_shares"] > 0
                ]
                if not tail:
                    local_reasons[code] = "停牌或无成交"
                    continue
                # 若缺口内出现开盘低于前收，顺带查一次 xdxr 排除缺口内除权除息
                prev_c = local_close
                maybe_ex = False
                for b in tail:
                    if b["open"] < prev_c - 0.01:
                        maybe_ex = True
                        break
                    prev_c = b["close"]
                if maybe_ex:
                    xdxr = api.get_xdxr_info(market, code6) or []
                    has_div = any(
                        int(x.get("category", 0)) == 1
                        and local_date < f"{int(x['year']):04d}{int(x['month']):02d}{int(x['day']):02d}" <= limit_day
                        for x in xdxr
                        if x.get("year")
                    )
                    if has_div:
                        local_reasons[code] = f"缺口期间（{local_date}~{limit_day}）发生除权除息，请先在通达信下载盘后数据更新权息"
                        continue
                if closing_day and tail[-1]["trade_date"] != closing_day:
                    local_reasons[code] = "停牌或无成交"
                    continue
                local_filled[code] = tail
        finally:
            api.disconnect()
        return local_filled, local_reasons, ""

    errs: list[str] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for ch_filled, ch_reasons, ch_err in pool.map(run_chunk, [c for c in chunks if c]):
            filled.update(ch_filled)
            reasons.update(ch_reasons)
            if ch_err:
                errs.append(ch_err)
    return filled, reasons, "；".join(errs)


def _fetch_tencent_multiday(
    pending: dict[str, tuple[float, str]], count: int, limit_day: str, closing_day: str
) -> tuple[dict[str, list[dict]], dict[str, str], str]:
    """HTTPS 兜底：腾讯前复权日线（若缺口内无除权，重合日 qfq 收盘与本地未复权收盘严格相等）。"""
    from concurrent.futures import ThreadPoolExecutor
    import urllib.request
    from modules.tdx_local_client import to_symbol

    filled: dict[str, list[dict]] = {}
    reasons: dict[str, str] = {}
    items = [c for c in pending if to_symbol(c)[:2] in ("sh", "sz")]
    if not items:
        return filled, reasons, ""

    def fetch_one(code: str) -> tuple[str, list[dict] | None, str, str]:
        sym = to_symbol(code)
        local_close, local_date = pending[code]
        last_err = ""
        for base in _TENCENT_KLINE_HOSTS:
            try:
                url = f"{base}/appstock/app/fqkline/get?param={sym},day,,,{count},qfq"
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    payload = json.loads(resp.read().decode("utf-8", "ignore"))
                data = (payload.get("data") or {}).get(sym) or {}
                rows = data.get("qfqday") or data.get("day") or []
                if not rows:
                    return code, None, "停牌或无成交", ""
                parsed = []
                for r in rows:
                    if not isinstance(r, list) or len(r) < 6:
                        continue
                    d = str(r[0]).replace("-", "")[:8]
                    c_px = float(r[2])
                    v_lots = float(r[5])
                    if len(d) == 8 and d.isdigit() and c_px > 0:
                        parsed.append({
                            "trade_date": d,
                            "open": float(r[1]),
                            "close": c_px,
                            "high": float(r[3]),
                            "low": float(r[4]),
                            "volume_shares": v_lots * 100.0,
                            "amount_yuan": c_px * v_lots * 100.0,
                        })
                overlap_idx = next((i for i, b in enumerate(parsed) if b["trade_date"] == local_date), None)
                if overlap_idx is None:
                    return code, None, f"接口日线未覆盖本地截止日 {local_date}", ""
                if abs(parsed[overlap_idx]["close"] - local_close) > 0.015:
                    return code, None, f"缺口期间可能除权或价格口径不符（本地 {local_close} vs 接口 {parsed[overlap_idx]['close']}）", ""
                tail = [b for b in parsed[overlap_idx + 1 :] if b["trade_date"] <= limit_day and b["volume_shares"] > 0]
                if not tail or (closing_day and tail[-1]["trade_date"] != closing_day):
                    return code, None, "停牌或无成交", ""
                return code, tail, "", ""
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
        return code, None, "", last_err

    errs: list[str] = []
    with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
        for code, tail, reason, err in pool.map(fetch_one, items):
            if tail is not None:
                filled[code] = tail
            elif reason:
                reasons[code] = reason
            elif err and len(errs) < 3:
                errs.append(f"腾讯日线：{err}")
    return filled, reasons, "；".join(errs)


def fill_multiday_bars(
    targets: dict[str, tuple[float, str]], limit_day: str, closing_day: str = ""
) -> tuple[dict[str, list[dict]], dict[str, int], dict[str, str], str]:
    """当本地通达信滞后 2~15 个工作日时，按 通达信TQ → pytdx行情主站 → 腾讯日线 顺序补齐缺失的多根日线。"""
    from modules.tdx_local_client import business_days_behind

    if not targets:
        return {}, {}, {}, ""
    limit_dt = datetime.strptime(limit_day, "%Y%m%d").date()
    max_gap = max(business_days_behind(last, limit_dt) for _, last in targets.values())
    count = min(60, max(12, max_gap * 2 + 8))

    filled: dict[str, list[dict]] = {}
    source_counts: dict[str, int] = {}
    final_reasons: dict[str, str] = {}
    errors: list[str] = []

    remaining = dict(targets)
    tiers = [
        ("通达信多日", _fetch_tq_multiday),
        ("行情主站多日", _fetch_pytdx_multiday),
        ("腾讯多日", _fetch_tencent_multiday),
    ]
    for name, fetcher in tiers:
        if not remaining:
            break
        got, reasons, err = fetcher(remaining, count, limit_day, closing_day)
        if err:
            errors.append(err)
        for code, bars_list in got.items():
            filled[code] = bars_list
            source_counts[name] = source_counts.get(name, 0) + 1
            remaining.pop(code, None)
        for code, r in reasons.items():
            final_reasons[code] = f"{r}（{name}）"
            remaining.pop(code, None)
    for code in remaining:
        final_reasons.setdefault(code, "多日日线来源均未返回")
    return filled, source_counts, final_reasons, "；".join(errors)


def prepare_today_overlay(
    codes: list[str],
    now: datetime | None = None,
    *,
    closing_day: str = "",
    min_time: tuple[int, int] = QUOTE_AFTER,
    allow_prior_closed: bool = False,
) -> OverlayResult:
    """收盘后（或单股诊断盘中/周末）本地缺近期 K 线时，自动补单根或多根（<=15个工作日），进程内有效。"""
    from modules.tdx_local_client import TdxLocalClient, business_days_behind, configured_root, set_today_overlay

    now = now or datetime.now()
    result = OverlayResult()
    off_hours = now.weekday() >= 5 or (now.hour, now.minute) < min_time
    if off_hours and not allow_prior_closed:
        return result
    root = configured_root()
    if root is None:
        return result
    client = TdxLocalClient(root)
    local: dict[str, tuple[float, str]] = {}
    raw_local: dict[str, tuple[float, str]] = {}
    for code in dict.fromkeys(codes):
        series = client.raw_series(code)  # ETF 价格按 ×1000 解码，和个股一样换成元
        if series is not None:
            last = str(int(series["date"][-1]))
            if closing_day and last >= closing_day:
                continue
            raw_close = float(series["close"][-1])
            reference = raw_close
            if closing_day:
                from modules.tdx_local_client import tdx_qfq_coefficients, to_symbol
                import numpy as np
                a, b = tdx_qfq_coefficients(np.array([int(last), int(closing_day)]), client._events().get(to_symbol(code)))
                reference = round(reference * a[0] + b[0], 2)
            local[code] = (reference, last)
            raw_local[code] = (raw_close, last)
    sources = quote_sources()
    try:
        if closing_day:
            def closed(fetch):
                def get(batch):
                    quotes = fetch(batch)
                    return {code: q for code, q in quotes.items()
                            if str(q.get("quote_time", ""))[:8] == closing_day
                            and str(q.get("quote_time", ""))[8:12] >= "1500"}
                return get
            sources = [(name, closed(fetch)) for name, fetch in sources]
        overlay, result = fill_today_bars(local, sources)
    finally:
        if any(name == "通达信" for name, _ in sources):
            # 主动关掉 TQ 连接：tqcenter 退出时的清理会往 stdout 打印「TQ数据连接已关闭」，弄脏命令行的 JSON 输出
            from modules import tdx_tq

            tdx_tq.close()

    # 若是在工作日开盘前做只读诊断（allow_prior_closed），上限只取昨天，避免把盘前集合竞价未成交快照算进来
    if off_hours and now.weekday() < 5 and (now.hour, now.minute) < min_time:
        limit = (now - timedelta(days=1)).strftime("%Y%m%d")
    else:
        limit = closing_day or now.strftime("%Y%m%d")

    # 当本地通达信落后 2~15 个工作日导致单日实时快照因「中间缺 N 个工作日」跳过时，自动走多日日线补齐
    limit_date = datetime.strptime(limit, "%Y%m%d").date()
    gap_skipped_codes = {
        code for code, reason in result.skipped
        if "中间缺 " in reason or (closing_day and "各行情来源都没有" in reason)
    }
    multiday_targets = {
        code: raw_local[code]
        for code in gap_skipped_codes
        if code in raw_local and 1 <= business_days_behind(raw_local[code][1], limit_date) <= MAX_MULTIDAY_GAP
        and (code not in overlay)
    }
    if multiday_targets:
        md_filled, md_sources, md_reasons, md_err = fill_multiday_bars(multiday_targets, limit, closing_day=closing_day)
        if md_filled or md_reasons:
            result.skipped = [
                (c, r) for c, r in result.skipped
                if c not in md_filled and c not in md_reasons
            ]
            for code, bars_list in md_filled.items():
                overlay[code] = bars_list
                result.trade_date = max(result.trade_date, bars_list[-1]["trade_date"])
            for src_name, cnt in md_sources.items():
                result.sources[src_name] = result.sources.get(src_name, 0) + cnt
            for code, r in md_reasons.items():
                result.skipped.append((code, r))
            if md_err and not md_filled:
                result.error = f"{result.error}；{md_err}".strip("；")

    # 补算历史日期时（now 是过去的某天），行情接口给的是「现在」的行情：比报告日期新的不要
    late: list[str] = []
    for code, entry in list(overlay.items()):
        if isinstance(entry, list):
            kept_bars = [b for b in entry if b["trade_date"] <= limit]
            if kept_bars:
                overlay[code] = kept_bars
            else:
                late.append(code)
        elif entry["trade_date"] > limit:
            late.append(code)
    for code in late:
        del overlay[code]
        result.skipped.append((code, f"行情日期晚于 {limit}"))
    if late or multiday_targets:
        result.applied = len(overlay)
        latest_bar_dates = [
            (entry[-1]["trade_date"] if isinstance(entry, list) else entry["trade_date"])
            for entry in overlay.values()
        ]
        result.trade_date = max(latest_bar_dates, default="")

    # 顺带补齐上证指数 000001.SH 的日线尾巴，确保入选后表现的基准日历同步到最新交易日
    if result.trade_date:
        idx_series = client.raw_series("000001.SH")
        if idx_series is not None:
            idx_last = str(int(idx_series["date"][-1]))
            idx_gap = business_days_behind(idx_last, datetime.strptime(result.trade_date, "%Y%m%d").date())
            if 1 <= idx_gap <= MAX_MULTIDAY_GAP:
                idx_tail = _fetch_index_tail_bars(float(idx_series["close"][-1]), idx_last, result.trade_date)
                if idx_tail:
                    overlay["000001.SH"] = idx_tail

    set_today_overlay(overlay)
    return result


def prepare_history_prefix(codes: list[str], *, min_bars: int = 120, fetch_count: int = 260) -> int:
    """对本地通达信 .day 历史截短（< min_bars 根，如部分场内 ETF）的标的，在内存里用腾讯前复权日线补齐前序历史。

    严格只读：绝不写通达信目录；仅当接口与本地首日收盘价一致时才拼接，失败时静默降级。
    """
    from concurrent.futures import ThreadPoolExecutor
    import urllib.request
    from modules.tdx_local_client import TdxLocalClient, configured_root, set_history_prefix, to_symbol

    root = configured_root()
    if root is None or not codes:
        return 0
    client = TdxLocalClient(root)
    short_targets: dict[str, tuple[str, float]] = {}
    for raw in dict.fromkeys(codes):
        sym = to_symbol(raw)
        if sym[:2] not in ("sh", "sz"):
            continue
        rows = client.get_kline_dicts(raw, days=min_bars, basis="display")
        if 0 < len(rows) < min_bars:
            short_targets[raw] = (str(rows[0]["trade_date"]), float(rows[0]["close"]))
    if not short_targets:
        return 0

    def fetch_prefix(code: str) -> tuple[str, list[dict]]:
        sym = to_symbol(code)
        first_date, first_close = short_targets[code]
        tol = max(0.015, first_close * 0.01)
        for base in _TENCENT_KLINE_HOSTS:
            try:
                url = f"{base}/appstock/app/fqkline/get?param={sym},day,,,{fetch_count},qfq"
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    payload = json.loads(resp.read().decode("utf-8", "ignore"))
                data = (payload.get("data") or {}).get(sym) or {}
                raw_rows = data.get("qfqday") or data.get("day") or []
                if not raw_rows:
                    continue
                parsed: list[dict] = []
                prev_c: float | None = None
                for r in raw_rows:
                    if not isinstance(r, list) or len(r) < 6:
                        continue
                    d = str(r[0]).replace("-", "")[:8]
                    o_px, c_px, h_px, l_px, v_lots = float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
                    if len(d) != 8 or not d.isdigit() or c_px <= 0:
                        continue
                    pct = round((c_px / prev_c - 1.0) * 100.0, 4) if prev_c and prev_c > 0 else 0.0
                    parsed.append({
                        "ts_code": code,
                        "trade_date": d,
                        "open": round(o_px, 4),
                        "high": round(h_px, 4),
                        "low": round(l_px, 4),
                        "close": round(c_px, 4),
                        "vol": float(v_lots),
                        "amount": round(c_px * v_lots / 10.0, 4),  # 千元：手*100股*价 / 1000
                        "pct_chg": pct,
                    })
                    prev_c = c_px
                overlap_idx = next((i for i, b in enumerate(parsed) if b["trade_date"] == first_date), None)
                if overlap_idx is None or overlap_idx == 0:
                    continue
                if abs(parsed[overlap_idx]["close"] - first_close) > tol:
                    continue
                return code, parsed[:overlap_idx]
            except Exception:  # noqa: BLE001 — 网络不可用或解析失败时静默降级
                continue
        return code, []

    prefix_map: dict[str, list[dict]] = {}
    with ThreadPoolExecutor(max_workers=min(4, len(short_targets))) as pool:
        for code, rows in pool.map(fetch_prefix, list(short_targets)):
            if rows:
                prefix_map[code] = rows
    if prefix_map:
        set_history_prefix(prefix_map)
    return len(prefix_map)


def _sync_kelly_with_amv_gate(views: list[dict], gate_level: str) -> None:
    """将当日 0AMV 闸门状态统一同步到一组标的的凯利/台费仓位上限与空头禁 B2 提示。"""
    if not views:
        return
    from modules.risk_sizing import compute_kelly_position_cap

    is_closed = str(gate_level or "").upper() == "CLOSED"
    for item in views:
        if not isinstance(item, dict) or item.get("error"):
            continue
        item["b2_disabled_reason"] = "0AMV空头区间，按纪律禁用B2（仅防守或极小仓低吸）" if is_closed else ""
        stop_pct = abs(float((item.get("dual_stop") or {}).get("primary_stop_pct") or -7.0))
        prev_k = item.get("kelly_sizing") or {}
        item["kelly_sizing"] = compute_kelly_position_cap(
            stop_loss_pct=stop_pct,
            target_gain_pct=float(prev_k.get("target_gain_pct") or 15.0),
            amv_gate_level=gate_level,
            flaw_penalty=int(item.get("b1_flaw_penalty") or 0),
        )


# ───────────────────────── 判断规则（纯函数） ─────────────────────────


def boll_position(closes: list[float], period: int = BOLL_PERIOD, width: float = BOLL_WIDTH) -> str:
    """最新收盘在布林带的位置；带宽为近 period 期最窄时加「收口」。数据不足返回「数据不足」。

    口径同通达信 BOLL：中轨 MA(C,N)，上下轨 ± width × 总体标准差。
    """
    if len(closes) < period:
        return "数据不足"

    def band(end: int) -> tuple[float, float, float]:
        window = closes[end - period : end]
        mid = sum(window) / period
        std = statistics.pstdev(window)
        return mid - width * std, mid, mid + width * std

    lower, mid, upper = band(len(closes))
    close = closes[-1]
    if close > upper:
        label = "上轨之上"
    elif close >= mid:
        label = "中轨~上轨"
    elif close >= lower:
        label = "下轨~中轨"
    else:
        label = "下轨之下"
    if len(closes) >= period * 2 - 1 and mid > 0:
        widths = []
        for end in range(len(closes) - period + 1, len(closes) + 1):
            lo, m, up = band(end)
            widths.append((up - lo) / m if m else 0)
        if widths[-1] <= min(widths):
            label += "·收口"
    return label


def weekly_closes(rows: list[dict]) -> list[float]:
    """日线 → 周收盘（按 ISO 周分组，取每周最后一根；当周未结束时用最新一根，同通达信）。"""
    closes: list[float] = []
    last_key: tuple[int, int] | None = None
    for row in rows:
        d = datetime.strptime(str(row["trade_date"]), "%Y%m%d").date()
        key = d.isocalendar()[:2]
        if key == last_key:
            closes[-1] = row["close"]
        else:
            closes.append(row["close"])
            last_key = key
    return closes


def weekly_ohlcv(rows: list[dict]) -> list[dict]:
    """日线 → 完整周线 OHLCV（按 ISO 周分组聚合；当周未结束时截至最新一根，同通达信）。"""
    weeks: list[dict] = []
    last_key: tuple[int, int] | None = None
    for row in rows:
        d = datetime.strptime(str(row["trade_date"]), "%Y%m%d").date()
        key = d.isocalendar()[:2]
        o = float(row["open"])
        h = float(row["high"])
        l = float(row["low"])
        c = float(row["close"])
        v = float(row.get("vol") or 0.0)
        amt = float(row.get("amount") or 0.0)
        td = str(row["trade_date"])
        if key == last_key and weeks:
            w = weeks[-1]
            w["trade_date"] = td
            w["high"] = max(w["high"], h)
            w["low"] = min(w["low"], l)
            w["close"] = c
            w["vol"] += v
            w["amount"] += amt
        else:
            weeks.append({
                "trade_date": td,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "vol": v,
                "amount": amt,
            })
            last_key = key
    return weeks


def weekly_trend_lines(weekly_rows: list[dict]) -> tuple[float, float]:
    """计算最新一根周线的知行白线 EMA(EMA(C,10),10) 与多空黄线 (MA14+MA28+MA57+MA114)/4。"""
    import numpy as np
    from modules.tdx_formulas import EMA, MA

    if len(weekly_rows) < 30:
        return 0.0, 0.0
    C = np.array([float(r["close"]) for r in weekly_rows], dtype=np.float64)
    white = EMA(EMA(C, 10), 10)
    yellow = (MA(C, 14) + MA(C, 28) + MA(C, 57) + MA(C, 114)) / 4
    w_val = float(white[-1]) if np.isfinite(white[-1]) else 0.0
    y_val = float(yellow[-1]) if np.isfinite(yellow[-1]) else 0.0
    return round(w_val, 4), round(y_val, 4)


def real_weekly_b1_signals(code: str, rows: list[dict]) -> dict[str, tuple[str, str]]:
    """按周线真实 B1 口径（专用于红利组：电力/银行/保险）检测周B1买点。

    硬底线：周线白线 >= 周线黄线、周收盘 >= 周线黄线、周线缩量超卖且振幅温和。
    返回 {week_trade_date: (kind, text)}，其中 week_trade_date 为该周最后一个交易日。
    """
    import numpy as np
    from modules.tdx_formulas import ABS, COUNT, EMA, HHV, IF, LLV, MA, MAX, REF, SMA, _div

    weekly_rows = weekly_ohlcv(rows)
    n = len(weekly_rows)
    if n < 114:
        return {}
    C = np.array([float(r["close"]) for r in weekly_rows], dtype=np.float64)
    O = np.array([float(r["open"]) for r in weekly_rows], dtype=np.float64)
    H = np.array([float(r["high"]) for r in weekly_rows], dtype=np.float64)
    L = np.array([float(r["low"]) for r in weekly_rows], dtype=np.float64)
    V = np.array([float(r["vol"]) for r in weekly_rows], dtype=np.float64)

    white = EMA(EMA(C, 10), 10)
    bbi = (MA(C, 3) + MA(C, 6) + MA(C, 12) + MA(C, 24)) / 4
    yellow = (MA(C, 14) + MA(C, 28) + MA(C, 57) + MA(C, 114)) / 4

    trend_floor = (~np.isnan(yellow)) & (yellow > 0) & (white >= yellow) & (C >= yellow) & (V > 0)
    yellow_stable = COUNT(yellow >= REF(yellow, 1) * 0.998, 3) >= 2

    ll9, hh9 = LLV(L, 9), HHV(H, 9)
    rsv = IF(hh9 == ll9, 50, _div(C - ll9, hh9 - ll9) * 100)
    k = SMA(rsv, 3, 1)
    d = SMA(k, 3, 1)
    j = 3 * k - 2 * d

    lc = REF(C, 1)
    rsi_den = SMA(ABS(C - lc), 3, 1)
    rsi = _div(SMA(MAX(C - lc, 0), 3, 1), IF(rsi_den == 0, np.nan, rsi_den)) * 100

    amp = (H - L) / MAX(lc, 0.01) * 100
    chg = ABS(C - lc) / MAX(lc, 0.01) * 100
    body = ABS(C - O) / MAX(O, 0.01) * 100

    vol5, vol20, hv20 = MA(V, 5), MA(V, 20), HHV(V, 20)
    vol_shrink = (V < vol20) | (V < hv20 * 0.618)
    vol_super_shrink = (V < vol20) & ((V <= vol5) | (V < REF(V, 1)))
    vol_extreme = V <= LLV(V, 20)

    dist_w = ABS(C - white) / MAX(white, 0.01) * 100
    dist_bbi = ABS(C - bbi) / MAX(bbi, 0.01) * 100
    dist_y = ABS(C - yellow) / MAX(yellow, 0.01) * 100
    near_sup = (
        ((C >= white) & (dist_w <= 3.5))
        | ((C >= bbi) & (dist_bbi <= 3.0))
        | ((C >= yellow) & (dist_y <= 3.0))
    )

    j_super = (j < 5) | ((REF(j, 1) < 5) & (j > REF(j, 1)) & (j < 20))
    j_std = (j < 20) | (rsi < 35) | ((REF(j, 1) < 12) & (j > REF(j, 1)) & (j < 28))

    hit_super = (
        trend_floor
        & yellow_stable
        & j_super
        & (rsi < 45)
        & vol_super_shrink
        & (amp <= 10.0)
        & (chg <= 5.0)
        & ((body <= 2.5) | near_sup | vol_extreme)
    )
    hit_std = (
        trend_floor
        & yellow_stable
        & j_std
        & vol_shrink
        & (amp <= 10.0)
        & (chg <= 5.0)
        & ((body <= 2.5) | near_sup | vol_extreme)
    )

    out: dict[str, tuple[str, str]] = {}
    for i in range(n):
        jv = float(j[i]) if np.isfinite(j[i]) else 0.0
        day = str(weekly_rows[i]["trade_date"])
        if bool(hit_super[i]):
            out[day] = ("周超级B1", f"周线超级B1 J={jv:.1f}")
        elif bool(hit_std[i]):
            out[day] = ("周B1", f"周线B1 J={jv:.1f}")
    return out


def flyaway_verdict(red_bricks: int, brick_trend: str, pct_chg: float, close: float, bbi: float) -> str:
    """放飞：第四块红砖必放飞；BBI 之上的中阳(≥4%) / 大阳(≥7%) 放飞。返回空串表示不触发。"""
    if brick_trend == "RED" and red_bricks == 4:
        return "第四块红砖，至少放飞一半"
    if close > bbi > 0 and pct_chg >= BIG_YANG_PCT:
        return "BBI上大阳，放飞"
    if close > bbi > 0 and pct_chg >= MID_YANG_PCT:
        return "BBI上中阳，分批放飞"
    return ""


def is_true_b1(kind: str, description: str) -> bool:
    """技能把 MACD 死叉多、灾后重建、阳线关键K 也记成 B1 类型；只有 J 值 B1 和超级B1 才算 B1 标准。"""
    if kind in ("SB1", "超级B1"):
        return True
    return kind == "B1" and description.strip().startswith("B1买点")


def real_b1_signals(code: str, rows: list[dict]) -> dict[str, tuple[str, str]]:
    """按真实 B1 口径（知行超级B1 + 副图 ZXB1金砖 7 类 B1，且硬性要求白线>=黄线、收盘>=黄线不破位）
    逐日检测 B1 买点。返回 {trade_date: (b1_kind, b1_text)}。
    """
    import numpy as np
    from modules.tdx_formulas import (
        ABS, BARSLAST, COUNT, CROSS, EMA, EVERY, EXIST, HHV, HHVBARS, IF, LLV, MA, MAX, REF, SMA, _div,
    )

    n = len(rows)
    if n < 30:
        return {}
    clean_code = "".join(ch for ch in str(code) if ch.isdigit())
    C = np.array([float(r["close"]) for r in rows], dtype=np.float64)
    O = np.array([float(r["open"]) for r in rows], dtype=np.float64)
    H = np.array([float(r["high"]) for r in rows], dtype=np.float64)
    L = np.array([float(r["low"]) for r in rows], dtype=np.float64)
    V = np.array([float(r["vol"]) for r in rows], dtype=np.float64)

    white = EMA(EMA(C, 10), 10)
    bbi = (MA(C, 3) + MA(C, 6) + MA(C, 12) + MA(C, 24)) / 4
    yellow = (MA(C, 14) + MA(C, 28) + MA(C, 57) + MA(C, 114)) / 4
    ma60 = MA(C, 60)

    # 硬底线：白线 >= 黄线 且 收盘严格站稳黄线（跌破黄线一律不算 B1）且当日有正常成交
    trend_floor = (~np.isnan(yellow)) & (yellow > 0) & (white >= yellow) & (C >= yellow) & (V > 0)

    ll9, hh9 = LLV(L, 9), HHV(H, 9)
    rsv = IF(hh9 == ll9, 50, _div(C - ll9, hh9 - ll9) * 100)
    k = SMA(rsv, 3, 1)
    d = SMA(k, 3, 1)
    j = 3 * k - 2 * d

    lc = REF(C, 1)
    rsi_den = SMA(ABS(C - lc), 3, 1)
    rsi = _div(SMA(MAX(C - lc, 0), 3, 1), IF(rsi_den == 0, np.nan, rsi_den)) * 100
    rj = rsi + j

    # 1) 知行超级B1（单股/持仓/红利组检验技术形态，不设 50 亿市值硬门槛）
    wide_code = clean_code.startswith(("30", "68", "4", "8", "9"))
    zd_lim = 6.0 if wide_code else 4.0
    zf_lim = 8.0 if wide_code else 5.0
    yellow_stable = COUNT(yellow >= REF(yellow, 1), 3) >= 2
    j_super_loc = (j < 0) | ((REF(j, 1) < 0) & (j > REF(j, 1)) & (j < 15))
    day_amp_prev = (H - L) / MAX(lc, 0.01) * 100
    day_chg_prev = ABS(C - lc) / MAX(lc, 0.01) * 100
    small_body = ABS(C - O) / MAX(O, 0.01) * 100 <= 1.5
    vol5, vol20 = MA(V, 5), MA(V, 20)
    vol_shrink_super = (V < vol20) & ((V <= vol5) | (V < REF(V, 1)))
    vol_extreme = V <= LLV(V, 20)
    dist_w = ABS(C - white) / MAX(white, 0.01) * 100
    low_dist_w = ABS(L - white) / MAX(white, 0.01) * 100
    dist_bbi = ABS(C - bbi) / MAX(bbi, 0.01) * 100
    low_dist_bbi = ABS(L - bbi) / MAX(bbi, 0.01) * 100
    dist_y = ABS(C - yellow) / MAX(yellow, 0.01) * 100
    near_sup = (
        ((C >= white) & ((dist_w <= 3) | (low_dist_w <= 1)))
        | ((C >= bbi) & ((dist_bbi <= 2) | (low_dist_bbi <= 1)))
        | ((C >= yellow) & (dist_y <= 2))
    )
    hit_zhixing_sb1 = (
        (np.arange(1, n + 1) >= 120)
        & trend_floor
        & yellow_stable
        & j_super_loc
        & (rsi < 40)
        & vol_shrink_super
        & (day_amp_prev <= zf_lim)
        & (day_chg_prev <= zd_lim)
        & (small_body | near_sup | vol_extreme)
    )

    # 2) 副图 ZXB1金砖（指标/金砖B1.txt）7 类真实 B1（统一叠加 trend_floor 硬性不破黄线约束）
    d3 = HHV(C, 3) - LLV(L, 3)
    short = 100 * (C - LLV(L, 3)) / IF(d3 == 0, 1, d3)
    d20 = HHV(C, 20) - LLV(L, 20)
    long20 = 100 * (C - LLV(L, 20)) / IF(d20 == 0, 1, d20)

    wide = wide_code | EXIST(_div(C, lc) > 1.15, 200)
    amp_lim = IF(wide, 8.0, 5.0)
    loose = IF(wide, 0.9, 1.0)
    amp = (H - L) / IF(L == 0, 1, L) * 100
    chg = ABS(C - lc) / IF(lc == 0, 1, lc) * 100 * loose
    up_cross = (C > lc) & ((ABS(C - O) / IF(O == 0, 1, O) * 100 * loose) < 1.8)
    needle = ((short <= 20) & (long20 >= 75)) | ((long20 - short) >= 70)
    bowl = (COUNT(long20 >= 75, 8) >= 6) & (COUNT(short <= 70, 7) >= 4) & (COUNT(short <= 50, 8) >= 1)
    fork = EVERY(long20 >= 75, 8) & (COUNT(short <= 50, 6) >= 2) & (COUNT(short <= 20, 7) >= 1)
    red_fat = (COUNT(C >= O, 15) > 7) | (COUNT(C > lc, 11) > 5)

    vday = HHVBARS(V, 40)
    not_big_green = (REF(C, vday) >= REF(C, vday + 1)) | (REF(C, vday) >= REF(O, vday))
    big_ok = not_big_green | (vday >= 15)

    hv20, hv30, hv50, lv20 = HHV(V, 20), HHV(V, 30), HHV(V, 50), LLV(V, 20)
    shrink = (V < hv20 * 0.416) | (V < hv50 / 3)
    back_shrink = (V < hv20 * 0.45) | (V < hv50 / 3)
    fair_shrink = (V < hv20 * 0.618) | (V < hv50 / 3)
    super_shrink = (V < hv30 / 4) | (V < hv50 / 6)

    lj20, lr14, lrj15, lrj25 = LLV(j, 20), LLV(rsi, 14), LLV(rj, 15), LLV(rj, 25)
    ln20, hn20 = LLV(L, 20), HHV(H, 20)
    lm50, hm50 = LLV(L, 50), HHV(H, 50)
    h12, l14 = HHV(H, 12), LLV(L, 14)
    near_amp = (hn20 - ln20) / IF(ln20 == 0, 1, ln20) * 100
    far_amp = (hm50 - lm50) / IF(lm50 == 0, 1, lm50) * 100
    washed = (COUNT(needle, 10) >= 2) | bowl | fork
    active = (near_amp >= 15) | ((h12 - l14) / IF(l14 == 0, 1, l14) * 100 >= 11) | (far_amp >= 30) | washed

    strong = (
        EVERY(yellow >= REF(yellow, 1) * 0.999, 13)
        & (white >= REF(white, 1))
        & EVERY(white > yellow, 20)
        & EVERY(white >= REF(white, 1), 11)
        & red_fat
    )
    since_cross = BARSLAST(CROSS(C, yellow))
    super_bull = (
        (EVERY(bbi >= REF(bbi, 1) * 0.999, 20) | (COUNT(bbi >= REF(bbi, 1), 25) >= 23))
        & ((near_amp >= 30) | (far_amp > 80))
        & (since_cross > 12)
    )

    dw = ABS(C - white) / IF(C == 0, 1, C) * 100
    lw = ABS(L - white) / IF(white == 0, 1, white) * 100
    db = ABS(C - bbi) / IF(C == 0, 1, C) * 100
    lb = ABS(L - bbi) / IF(bbi == 0, 1, bbi) * 100
    dy = ABS(C - yellow) / IF(yellow == 0, 1, yellow) * 100
    back_white = (
        ((C >= white) & (dw <= 2))
        | ((C < white) & (dw < 0.8))
        | ((C >= bbi) & (db < 2.5) & (lb < 1) & (dw <= 3) & (chg < 1) & (C > lc))
    )
    white_sup = (C >= white) & (dw < 1.5)
    hold_sup = ((lw < 1) | (lb < 0.5)) & (C > white) & (dw <= 3.5)
    back_yellow = (C >= yellow) & ((dy <= 1.5) | ((dy <= 2) & (chg < 1)))

    b_turn = trend_floor & ((rsi - 15) >= REF(rsi, 1)) & ((REF(rsi, 1) < 20) | (REF(j, 1) < 14)) & (amp < amp_lim + 0.5) & ((chg < 2.3) | (up_cross & (chg < 4))) & big_ok & active
    b_over = trend_floor & ((j < 14) | (rsi < 23)) & ((rj < 55) | (j == lj20)) & (amp < amp_lim) & ((chg < 2.5) | up_cross) & big_ok & (shrink | (fair_shrink & (chg < 1))) & active
    b_raw = trend_floor & (white > yellow) & (yellow >= REF(yellow, 1)) & ((j < 13) | (rsi < 21)) & (rj < lrj15 * 1.5) & fair_shrink & big_ok & ((ABS(C - O) * 100 / IF(O == 0, 1, O) < 1.5) | super_shrink | (fair_shrink & (V < lv20 * 1.1) & (j == lj20)) | (fair_shrink & ((dw < 1.8) | (db < 1.5) | (dy < 2.8)))) & active
    b_super = trend_floor & ((j < 14) | (rsi < 23)) & (rj < 60) & (far_amp >= 45) & ((amp < amp_lim) | ((near_amp >= 60) & (amp < amp_lim + 3.2) & (C > O) & (C > white))) & (((C < O) & (V < REF(V, 1))) | (C >= O)) & ((chg < 2) | up_cross) & big_ok & super_shrink & active
    b_white = trend_floor & strong & ((j < 30) | (rsi < 40) | washed) & (rj < 70) & ((amp < amp_lim + 0.5) | (dw < 1) | (db < 1)) & back_white & ((chg < 2) | ((chg < 5) & white_sup)) & big_ok & back_shrink & active & (L <= lc)
    b_bull = trend_floor & super_bull & ((j < 35) | (rsi < 45) | washed) & (rj < 80) & (rj == lrj25) & (amp < amp_lim + 1) & ((chg < 2.5) | (dw < 2)) & hold_sup & big_ok & active & fair_shrink
    b_yellow = trend_floor & ((j < 13) | (rsi < 18)) & back_yellow & big_ok & (shrink | (fair_shrink & ((j == lj20) | (rsi == lr14)))) & (yellow >= REF(yellow, 1) * 0.997) & (ma60 >= REF(ma60, 1)) & (near_amp >= 11.9) & (far_amp >= 19.5)

    out: dict[str, tuple[str, str]] = {}
    for i in range(n):
        jv = float(j[i]) if np.isfinite(j[i]) else 0.0
        day = str(rows[i]["trade_date"])
        if bool(hit_zhixing_sb1[i]):
            out[day] = ("超级B1", f"知行超级B1 J={jv:.1f}")
        elif bool(b_super[i]):
            out[day] = ("超级B1", f"超缩量B1 J={jv:.1f}")
        elif bool(b_raw[i]):
            out[day] = ("B1", f"标准B1 J={jv:.1f}")
        elif bool(b_over[i]):
            out[day] = ("B1", f"缩量超卖B1 J={jv:.1f}")
        elif bool(b_white[i]):
            out[day] = ("B1", f"回踩白线B1 J={jv:.1f}")
        elif bool(b_bull[i]):
            out[day] = ("B1", f"强势回踩B1 J={jv:.1f}")
        elif bool(b_yellow[i]):
            out[day] = ("B1", f"回踩黄线B1 J={jv:.1f}")
        elif bool(b_turn[i]):
            out[day] = ("B1", f"超卖拐头B1 J={jv:.1f}")
    return out


def sell_label(kind: str, description: str) -> str:
    """卖出信号的显示名：S1 类型下有阶梯放量下跌、出货五式等多种形态，写具体形态名。"""
    if kind != "S1" or "：" not in description:
        return kind
    head, _, rest = description.partition("：")
    head = head.replace(" ", "")
    if head in ("出货五式", "关键K"):
        return f"{head}·{rest.split(' - ')[0].strip()}"
    return head


def b1_streak(buy_dates: set[str], trade_dates: list[str]) -> int:
    """从最新交易日往回数，连续几天有 B1 类买点；今天没有返回 0。"""
    count = 0
    for day in reversed(trade_dates):
        if day not in buy_dates:
            break
        count += 1
    return count


def add_position_verdict(streak: int) -> str:
    """持仓加仓：目前只看 B1。活跃市值只作背景，不否决。"""
    if streak <= 0:
        return ""
    return "今日B1，可加仓" if streak == 1 else f"连续{streak}天B1，可加仓"


def line_position(close: float, white: float, yellow: float) -> str:
    """相对白线（短期趋势）和黄线（多空线）的位置。样本不足 114 根缺黄线时仍给出白线位置。"""
    if close <= 0 or white <= 0:
        return ""
    if yellow <= 0:
        if close > white:
            return "白线上方（缺黄线）"
        if close < white:
            return "白线下方（缺黄线）"
        return "收在白线（缺黄线）"
    if close == white == yellow:
        return "收在白黄线上"
    if close == white:
        return "收在白线" + ("、黄线上方" if close > yellow else "、黄线下方")
    if close == yellow:
        return "收在黄线" + ("、白线上方" if close > white else "、白线下方")
    if close > max(white, yellow):
        return "白线上方"
    if close > min(white, yellow):
        return "白黄之间" if white > yellow else "白线上方、黄线下方"
    return "跌破黄线"


def green_before_red(daily: list, rows: list[dict]) -> tuple[int, bool]:
    """今天是红砖时，之前连着几块绿砖，以及今天最低价是否低于这段绿砖的最低价。今天不是红砖 → (0, False)。

    砖色口径同 detect_four_brick_system：今日砖值 >= 昨日为红。
    """
    from modules.indicators.price_patterns.brick import calculate_brick_series

    bricks = calculate_brick_series(daily)
    if len(bricks) < 3 or bricks[-1] < bricks[-2]:
        return 0, False
    green = 0
    i = len(bricks) - 2
    while i >= 1 and bricks[i] < bricks[i - 1]:
        green += 1
        i -= 1
    if green == 0:
        return 0, False
    green_lows = [float(r["low"]) for r in rows[-(green + 1):-1]]
    return green, bool(green_lows) and float(rows[-1]["low"]) < min(green_lows)


def selection_exclusion(name: str, recent_sells: list[str], brick_action: str, red_bricks: int, macd_veto: bool, close: float, yellow: float,
                        white: float = 0, green_before: int = 0, new_low: bool = False) -> str:
    """选股结果剔除原因；空串 = 保留。活跃市值不在这里，它只作背景。

    近 5 日的「四块砖翻绿」（任何一次红砖转绿）不一票否决，按四块砖原文判断（knowledge/trading-core.md 3.2、
    brick-moving.md）：白线之上的绿砖看作洗盘；绿砖数满 4 块、翻红且不创新低才试错。两条都不满足才剔除。
    """
    if "ST" in name.upper():
        return "ST"
    other_sells = [sell for sell in recent_sells if sell != BRICK_FLIP]
    if other_sells:
        return f"近{SELL_LOOKBACK}日{other_sells[0]}"
    if brick_action == "止损":
        return "红砖翻绿"
    if red_bricks >= 4:
        return f"已第{red_bricks}块红砖"
    if BRICK_FLIP in recent_sells:
        above_white = white > 0 and close >= white
        counted = green_before >= 4 and not new_low
        if not (above_white or counted):
            if green_before >= 4:
                return "绿砖数满4块翻红但创新低（白线下方）"
            return f"近{SELL_LOOKBACK}日红砖翻绿，白线下方且绿砖未数满4块"
    if macd_veto:
        return "MACD一票否决"
    if yellow > 0 and close < yellow:
        return "跌破黄线"
    return ""


def follow_up_returns(
    rows: list[dict], pick_date: str, horizons: tuple[int, ...] = FOLLOW_UP_DAYS, calendar: list[str] | None = None
) -> dict[int, float | None]:
    """入选日收盘买入，第 N 个交易日收盘的涨跌幅（%）；还没走到那天的为 None。rows 用等比复权口径。

    calendar（市场交易日，通常取上证指数日线）给了时，第 N 天按市场日历数，停牌的股票取那天之前最后一根
    收盘（停牌估值），所有股票、指数的结束日一致；不给时按这只股票自己的第 N 根 K 线（旧口径，测试用）。
    """
    dates = [str(r["trade_date"]) for r in rows]
    if pick_date not in dates:
        return dict.fromkeys(horizons)
    i = dates.index(pick_date)
    base = float(rows[i]["close"])
    out: dict[int, float | None] = {}
    for n in horizons:
        if not base:
            out[n] = None
            continue
        if calendar is None:
            out[n] = round((float(rows[i + n]["close"]) / base - 1) * 100, 2) if i + n < len(rows) else None
            continue
        if pick_date not in calendar or calendar.index(pick_date) + n >= len(calendar):
            out[n] = None
            continue
        end = calendar[calendar.index(pick_date) + n]
        j = max(k for k in range(i, len(dates)) if dates[k] <= end)
        out[n] = round((float(rows[j]["close"]) / base - 1) * 100, 2)
    return out


# ───────────────────────── 单只股票 ─────────────────────────


@dataclass
class StockView:
    code: str
    name: str = ""
    industry: str = ""
    as_of: str = ""
    error: str = ""
    brick: str = ""
    brick_trend: str = ""
    red_bricks: int = 0
    brick_action: str = ""
    b1_today: str = ""
    b1_text: str = ""
    b1_streak: int = 0
    b1_score: float = 0
    add_verdict: str = ""
    flyaway: str = ""
    sells: list[str] = field(default_factory=list)
    sells_today: list[str] = field(default_factory=list)
    sell_dates: dict[str, list[str]] = field(default_factory=dict)
    boll_day: str = ""
    boll_week: str = ""
    macd_veto: bool = False
    close: float = 0
    pct_chg: float = 0
    white: float = 0
    yellow: float = 0
    line: str = ""
    #: 今天红砖时，之前连着几块绿砖（回调后翻红）；今天不是红砖 = 0
    green_before: int = 0
    #: 今天的最低价低于这段绿砖的最低价（翻红但创新低）
    new_low: bool = False
    #: 周线 B1（供红利组周线筛选使用）
    weekly_b1_today: str = ""
    weekly_b1_text: str = ""
    weekly_b1_streak: int = 0
    weekly_white: float = 0
    weekly_yellow: float = 0
    #: 瑕疵 B1 识别（阶梯量 / 3/4阴量线 / 近10日倍量阴）
    b1_flaws: list[str] = field(default_factory=list)
    b1_flaw_penalty: int = 0
    effective_b1_score: float = 0.0
    #: P2：双硬止损线与凯利/台费单股仓位上限
    dual_stop: dict = field(default_factory=dict)
    kelly_sizing: dict = field(default_factory=dict)
    #: 年线 MA240 压制预警（贴近年线下方 3% 以内提示防遇阻/主力自救）与空头禁 B2 提醒
    ma240: float = 0.0
    ma240_dist_pct: float | None = None
    ma240_pressure: str = ""
    b2_disabled_reason: str = ""


def analyze_view(code: str, industry: str = "", *, amv_gate_level: str = "OPEN") -> StockView:
    from modules.cli_commands.analyze import analyze_core
    from modules.indicators.data_layer import DailyData
    from modules.indicators.price_patterns.brick import detect_four_brick_system
    from modules.strategies.core import get_kline_data

    view = StockView(code=code, industry=industry)
    is_dividend = industry in DIVIDEND_INDUSTRIES.values()
    try:
        rows = get_kline_data(code, days=1200 if is_dividend else 400)
        if len(rows) < 30:
            view.error = "K线不足"
            return view
        core = analyze_core(code, days=ANALYZE_DAYS)
    except Exception as e:  # noqa: BLE001 — 单只失败不影响整份报告，原因写进报告
        view.error = str(e)[:40] or type(e).__name__
        return view

    result, diagnosis, score = core["result"], core["diagnosis"], core["score"]
    last = rows[-1]
    view.name = getattr(diagnosis, "name", "") or code
    view.as_of = str(result.trade_date)
    view.close = float(last["close"])
    view.pct_chg = round(float(last.get("pct_chg") or 0), 2)
    view.macd_veto = bool(getattr(diagnosis, "macd_veto", False))
    view.yellow = float(getattr(diagnosis, "yellow_line", 0) or 0)
    view.white = float(getattr(diagnosis, "white_line", 0) or 0)
    view.line = line_position(view.close, view.white, view.yellow)

    view.brick_trend = result.brick_trend
    view.red_bricks = result.brick_count if result.brick_trend == "RED" else 0
    color = {"RED": "红砖", "GREEN": "绿砖"}.get(result.brick_trend, "无砖")
    view.brick = f"第{result.brick_count}块{color}" if result.brick_count else color
    daily = [
        DailyData(ts_code=r["ts_code"], trade_date=r["trade_date"], open=r["open"], high=r["high"], low=r["low"],
                  close=r["close"], vol=r["vol"], amount=r["amount"], pct_chg=r["pct_chg"],
                  prev_close=rows[i - 1]["close"] if i else r["close"])
        for i, r in enumerate(rows)
    ]
    # 砖值是递推 SMA，起点不同结果会差一点：和 analyze_core 用同样的 250 根
    brick_state = detect_four_brick_system(daily[-ANALYZE_DAYS:])
    view.brick_action = brick_state.get("brick_action", "")
    if brick_state.get("is_brick_flip_green"):
        view.brick = "红砖翻绿"
    view.green_before, view.new_low = green_before_red(daily[-ANALYZE_DAYS:], rows)

    trade_dates = [str(r["trade_date"]) for r in rows]
    recent_dates = set(trade_dates[-SELL_LOOKBACK:])
    today = trade_dates[-1]
    s_sell_days: set[str] = set()
    for signal in core["signals"]:
        kind = signal.strategy.value
        day = str(signal.trade_date)
        description = (signal.description or "").strip()
        if kind in SELL_STRATEGIES:
            label = sell_label(kind, description)
            if label != BRICK_FLIP:
                s_sell_days.add(day)
            if day in recent_dates:
                signal_dates = view.sell_dates.setdefault(label, [])
                if day not in signal_dates:
                    signal_dates.append(day)
                if label not in view.sells:
                    view.sells.append(label)
                if day == today and label not in view.sells_today:
                    view.sells_today.append(label)

    # 统一采用真实 B1 口径（知行超级B1 / ZXB1金砖），并严格剔除破黄线、S 类卖出信号、MACD一票否决与今日红砖翻绿
    b1_by_day = real_b1_signals(code, rows)
    buy_dates = set(b1_by_day) - s_sell_days
    has_recent_s_sell = any(s != BRICK_FLIP for s in view.sells)
    b1_blocked_today = (
        view.yellow <= 0
        or view.close < view.yellow
        or has_recent_s_sell
        or view.macd_veto
        or view.brick_action == "止损"
    )
    if not b1_blocked_today and today in buy_dates:
        view.b1_today, view.b1_text = b1_by_day[today]
        view.b1_streak = b1_streak(buy_dates, trade_dates)
    else:
        view.b1_today = ""
        view.b1_text = ""
        view.b1_streak = 0
    view.b1_score = float(getattr(score, "b1_score", 0) or 0)
    from modules.sector_breadth import detect_b1_flaws

    flaws, penalty = detect_b1_flaws(rows)
    view.b1_flaws = flaws
    view.b1_flaw_penalty = penalty
    view.effective_b1_score = round(max(0.0, view.b1_score - penalty), 2)

    # P2：双硬止损线 + 凯利/台费仓位上限
    from modules.risk_sizing import compute_dual_stop_loss, compute_kelly_position_cap

    view.dual_stop = compute_dual_stop_loss(rows, yellow_line=view.yellow)
    stop_pct = abs(float(view.dual_stop.get("primary_stop_pct") or -7.0))
    target_px = getattr(diagnosis, "target_price", None)
    target_pct = (
        max(8.0, (float(target_px) / view.close - 1.0) * 100.0)
        if target_px and view.close > 0 and float(target_px) > view.close
        else 15.0
    )
    view.kelly_sizing = compute_kelly_position_cap(
        stop_loss_pct=stop_pct,
        target_gain_pct=target_pct,
        amv_gate_level=amv_gate_level,
        flaw_penalty=penalty,
    )
    view.add_verdict = add_position_verdict(view.b1_streak)
    view.flyaway = flyaway_verdict(view.red_bricks, view.brick_trend, view.pct_chg, view.close, float(result.bbi or 0))
    closes = [float(r["close"]) for r in rows]
    view.boll_day = boll_position(closes)
    view.boll_week = boll_position(weekly_closes(rows))
    if len(closes) >= 240 and view.close > 0:
        ma240_val = sum(closes[-240:]) / 240.0
        if ma240_val > 0:
            view.ma240 = round(ma240_val, 3 if ma240_val < 5 else 2)
            dist240 = round((view.close / ma240_val - 1.0) * 100.0, 2)
            view.ma240_dist_pct = dist240
            if -3.0 <= dist240 <= 0.5:
                if view.yellow > 0 and view.white > 0 and view.white < view.yellow:
                    view.ma240_pressure = f"年线压制(MA240={view.ma240:g}，白<黄谨防自救遇阻)"
                else:
                    view.ma240_pressure = f"贴近年线压制(MA240={view.ma240:g}，距{dist240:+.1f}%)"

    # 周线黄白双线与周线 B1（红利组核心依据；其余个股若周线充足也一并计算）
    w_rows = weekly_ohlcv(rows)
    view.weekly_white, view.weekly_yellow = weekly_trend_lines(w_rows)
    if w_rows:
        w_dates = [str(r["trade_date"]) for r in w_rows]
        w_today = w_dates[-1]
        wb1_by_week = real_weekly_b1_signals(code, rows)
        weekly_blocked = (
            view.weekly_yellow <= 0
            or view.close < view.weekly_yellow
            or has_recent_s_sell
            or view.macd_veto
            or view.brick_action == "止损"
        )
        if not weekly_blocked and w_today in wb1_by_week:
            view.weekly_b1_today, view.weekly_b1_text = wb1_by_week[w_today]
            view.weekly_b1_streak = b1_streak(set(wb1_by_week), w_dates)
    return view


def buy_reasons(view: StockView, sources: list[str]) -> list[str]:
    """选股的买入理由：哪个选股公式选出来的 + 技能确认到的要点，短标签。"""
    reasons = [f"{s}选出" for s in sources]
    if view.b1_streak > 1:
        reasons.append(f"连续{view.b1_streak}天B1")
    if view.b1_text:
        reasons.append(view.b1_text)
    elif view.b1_today:
        reasons.append(f"今日{view.b1_today}")
    if view.green_before:
        reasons.append(f"回调{view.green_before}块绿砖后翻红")
    elif view.brick_trend == "RED" and view.red_bricks:
        reasons.append(f"第{view.red_bricks}块红砖")
    if view.line in ("白线上方", "白黄之间"):
        reasons.append(view.line)
    return reasons


# ───────────────────────── 活跃市值 ─────────────────────────


def amv_summary(series_days: int = AMV_SERIES_DAYS, through: str = "") -> dict | None:
    from modules.active_market_value import (
        amv_technical_snapshot,
        load_active_market_value,
        market_states,
        next_day_triggers,
    )

    try:
        points = load_active_market_value()
        if through:
            points = [p for p in points if p.date.replace("-", "") <= through]
        states = market_states(points)
    except (OSError, ValueError) as e:
        logger.warning("读取活跃市值失败: %s", e)
        return None
    if not states:
        return None
    last = states[-1]
    trig = next_day_triggers(last)
    snap = amv_technical_snapshot(points, states) or {}
    days_in_state = snap.get(
        "days_in_state",
        sum(1 for s in states if s.since == last.since and s.state == last.state),
    )
    by_date = {p.date: p for p in points}
    metrics_by_date = {m["date"]: m for m in snap.get("series_metrics", [])}

    def bar(s) -> dict:
        # 开高低收都给（2026-11-05：日报和工作台画 K 线），并附带 MA10 与自身黄白双线
        p = by_date.get(s.date)
        if p is None:
            return {"date": s.date, "close": 0, "state": s.state}
        m = metrics_by_date.get(s.date, {})
        item = {
            "date": s.date,
            "open": p.open,
            "high": p.high,
            "low": p.low,
            "close": p.close,
            "state": s.state,
        }
        if m.get("ma10") is not None:
            item["ma10"] = m["ma10"]
        if m.get("white") is not None:
            item["white"] = m["white"]
        if m.get("yellow") is not None:
            item["yellow"] = m["yellow"]
        return item

    return {
        "date": last.date,
        "state": last.state,
        "since": last.since,
        "days_in_state": days_in_state,
        "bull_days": snap.get("bull_days", days_in_state if last.state == "BULL" else 0),
        "pct_chg": last.pct_chg,
        "two_day_sum": last.two_day_sum,
        "state_cum_pct": snap.get("state_cum_pct", 0.0),
        "close": snap.get("close"),
        "ma10": snap.get("ma10"),
        "above_ma10": snap.get("above_ma10", False),
        "dist_ma10_pct": snap.get("dist_ma10_pct"),
        "white": snap.get("white"),
        "yellow": snap.get("yellow"),
        "above_white": snap.get("above_white", False),
        "above_yellow": snap.get("above_yellow", False),
        "white_above_yellow": snap.get("white_above_yellow", False),
        "line_position": snap.get("line_position", ""),
        "upper_shadow_ratio": snap.get("upper_shadow_ratio", 0.0),
        "upper_shadow_pct": snap.get("upper_shadow_pct", 0.0),
        "upper_shadow_warning": snap.get("upper_shadow_warning", False),
        "intraday_max_pct": snap.get("intraday_max_pct", 0.0),
        "intraday_fakeout_warning": snap.get("intraday_fakeout_warning", False),
        "macd_dif": snap.get("macd_dif"),
        "macd_dea": snap.get("macd_dea"),
        "macd_hist": snap.get("macd_hist"),
        "macd_phase": snap.get("macd_phase", ""),
        "macd_phase_code": snap.get("macd_phase_code", ""),
        "macd_hint": snap.get("macd_hint", ""),
        "recent_fakeouts_20d": snap.get("recent_fakeouts_20d", 0),
        "gate_level": snap.get("gate_level", "WAIT"),
        "gate_hint": snap.get("gate_hint", ""),
        "warnings": snap.get("warnings", []),
        "bull_at": trig["next_day_bull_at"],
        "bear_at": trig["next_day_bear_at"],
        "series": [bar(s) for s in states[-series_days:]],
    }


# ───────────────────────── 历史表现 ─────────────────────────


def report_days(data_dir: Path) -> list[str]:
    """data 目录里已有报告的日期（文件名 YYYY-MM-DD.json），升序。"""
    return sorted(p.stem for p in data_dir.glob("*.json") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.stem))


def load_history(data_dir: Path, before: str) -> list[dict]:
    """之前各天存下的报告数据（不含 before 当天），按日期升序。"""
    reports = []
    for day in report_days(data_dir):
        if before and day >= before:
            continue
        path = data_dir / f"{day}.json"
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(report, dict) and report.get("date") == day and signal_report_valid(report):
                reports.append(report)
        except (OSError, ValueError) as e:
            logger.warning("跳过读不了的历史报告 %s: %s", path, e)
    return reports


def latest_session_date(fetch=None) -> str:
    """最近一个交易日（YYYYMMDD），按几只沪市权重股的腾讯行情时间判断；查不到返回空串。

    休市日、开盘前行情时间停在上一个交易日，所以节假日返回的是节前最后一个交易日。
    只用来决定任务计划要不要跑、活跃市值等到哪天，查不到就当不知道，不往外抛。
    """
    if fetch is None:
        from modules.a_stock_data_client import tencent_quote as fetch
    try:
        quotes = fetch(list(SESSION_PROBES))
    except Exception as e:  # noqa: BLE001 —— 网络、解析失败都只意味着「不知道」
        logger.warning("查最近一个交易日失败：%s", e)
        return ""
    days = (str(quote.get("quote_time", ""))[:8] for quote in quotes.values())
    return max((d for d in days if len(d) == 8 and d.isdigit()), default="")


def manual_session(data_dir: Path, now: datetime, local_days: list[str], quote_day: str) -> tuple[str, str]:
    """在报告归档范围内按真实交易日选最近缺口，返回目标和最新已收盘日。"""
    current = now.strftime("%Y%m%d")
    days = sorted({d for d in [*local_days, quote_day] if len(d) == 8 and
                   (d < current or (d == current and (now.hour, now.minute) >= QUOTE_AFTER))})
    if not days:
        return "", ""
    latest = days[-1]
    archived = report_days(data_dir)
    first = archived[0].replace("-", "") if archived else latest
    for day in reversed(days):
        if day < first:
            break
        iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        if not (data_dir / f"{iso}.json").is_file():
            return day, latest
        if day == latest and not report_for_session(data_dir, day):
            return day, latest
    return (current if current == latest else ""), latest


def report_for_session(data_dir: Path, session_date: str) -> str:
    """返回当天已成功发布到工作台的日报日期。"""
    day = f"{session_date[:4]}-{session_date[4:6]}-{session_date[6:]}"
    try:
        report = json.loads((data_dir / f"{day}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if (isinstance(report, dict) and report.get("date") == day and
            (signal_report_valid(report) or (report.get("backfilled") and not picks_publish_error(report))) and
            (report.get("dsh_sync") or {}).get("ok") is True):
        return day
    return ""


def skip_reason(data_dir: Path, session_date: str, today: date, *, skip_published: bool = True) -> str:
    """休市或当天已发布则跳过；交易日由上证日线和沪市收盘行情确认。"""
    if today.weekday() >= 5:
        return "周末休市"
    expected = today.strftime("%Y%m%d")
    if skip_published and report_for_session(data_dir, expected):
        return f"{today.isoformat()} 的名单已成功发布"
    if session_date and session_date != expected:
        return f"未确认当天收盘（最近交易日 {session_date}）"
    return ""


def follow_up_section(history: list[dict]) -> dict:
    """历史入选的票后来怎么样：入选日收盘到第 5 / 10 个交易日收盘，等比复权；对比上证指数。"""
    from modules.tdx_local_client import local_kline_rows

    rows_cache: dict[str, list[dict]] = {}

    def rows_of(code: str, basis: str = "return") -> list[dict]:
        key = f"{code}:{basis}"
        if key not in rows_cache:
            rows_cache[key] = local_kline_rows(code, days=0, basis=basis) or []
        return rows_cache[key]

    calendar = [str(r["trade_date"]) for r in rows_of("000001.SH", "raw")] or None
    entries: list[dict] = []
    for report in history:
        pick_date = report.get("data_date", "")
        bench = follow_up_returns(rows_of("000001.SH", "raw"), pick_date, calendar=calendar)
        for pick in report.get("picks", []):
            returns = follow_up_returns(rows_of(pick["code"]), pick_date, calendar=calendar)
            entries.append({
                "date": pick_date,
                "code": pick["code"],
                "name": pick.get("name", ""),
                "sources": pick.get("sources", []),
                "returns": {str(n): v for n, v in returns.items()},
                "bench": {str(n): v for n, v in bench.items()},
            })
    summary = {}
    for n in FOLLOW_UP_DAYS:
        done = [e for e in entries if e["returns"][str(n)] is not None]
        if not done:
            continue
        excess = [e["returns"][str(n)] - (e["bench"][str(n)] or 0) for e in done]
        summary[str(n)] = {
            "count": len(done),
            "avg": round(statistics.mean(e["returns"][str(n)] for e in done), 2),
            "win_rate": round(sum(1 for e in done if e["returns"][str(n)] > 0) / len(done) * 100, 1),
            "avg_excess": round(statistics.mean(excess), 2),
        }
    entries.sort(key=lambda e: (e["date"], e["code"]), reverse=True)
    return {"entries": entries, "summary": summary}


# ───────────────────────── 汇总 ─────────────────────────


def tq_usable_for(trade_date: str, now: datetime) -> bool:
    """通达信引擎能不能算这个交易日：公式里的 DYNAINFO 等实时函数只反映「现在」的行情
    （2026-11-04 盘中补算 11-03，金砖共振的换手率条件用了当天早盘的换手率，一只都选不出），
    所以只在算「今天、且已收盘」时用。补算历史日期一律用本地移植公式。"""
    return trade_date == now.strftime("%Y%m%d") and (now.hour, now.minute) >= (15, 0)


def run_block_selection(blocks: tuple[str, ...], trade_date: str, use_tq: bool = True, now: datetime | None = None
                        ) -> tuple[dict[str, list[str]], str, str, int, int]:
    """跑各选股公式，返回 ({选股名: [6 位代码]}, 引擎, 说明, 扫描只数, 出错只数)。

    算今天收盘后的结果、且通达信开着时用通达信引擎（结果与一键选股一致）；它不可用、
    它的数据里没有 trade_date 这一根（扫描到 0 只），或是补算历史日期时，退回本地移植的公式。
    没移植的公式在退回时不出现在结果里。
    """
    from modules.tdx_formulas import load_formulas
    from modules.tdx_selection import DEFAULT_BOARDS, run_selection

    if not blocks or not trade_date:
        return {}, "", "", 0, 0
    note = ""
    formula_names = tdx_formula_names()
    if use_tq and not tq_usable_for(trade_date, now or datetime.now()):
        note = "补算历史日期：通达信公式里的实时函数只反映当前行情，改用本地移植公式"
        use_tq = False
    available = load_formulas()
    if use_tq:
        from modules import tdx_tq

        try:
            # 通达信里没有同名公式、只有本地移植版的（如 2026-11-07 回测体检后加的「金砖修正」）单独走本地，
            # 其余照旧用通达信引擎
            in_tdx = {v for f in tdx_tq.list_formulas() for v in (f["code"], f["name"])}
            local_only = tuple(n for n in blocks if formula_names.get(n, n) not in in_tdx and n in available)
            picks: dict[str, list[str]] = {}
            scanned = 0
            for name in blocks:
                if name in local_only:
                    continue
                sel = tdx_tq.select(formula_names.get(name, name), trade_date)
                if sel.scanned == 0:
                    raise tdx_tq.TqUnavailable(f"通达信数据里还没有 {trade_date} 的 K 线")
                scanned = max(scanned, sel.scanned)
                picks[name] = [c.split(".")[0] for c in tdx_tq.filter_universe(sel.picks, DEFAULT_BOARDS)]
        except tdx_tq.TqUnavailable as e:
            note = f"通达信引擎不可用，改用本地移植公式：{e}"
            logger.warning(note)
        else:
            if not local_only:
                return picks, "通达信", "", scanned, 0
            run = run_selection(names=local_only, trade_date=trade_date)
            if run.scanned:
                picks.update(run.picks)
            note = f"{'、'.join(local_only)}：通达信里没有这个公式，用本地移植版算"
            return picks, "通达信", note, max(scanned, run.scanned), len(run.errors)
        finally:
            tdx_tq.close()
    names = tuple(n for n in blocks if n in available)
    if not names:
        return {}, "本地移植", note, 0, 0
    run = run_selection(names=names, trade_date=trade_date)
    return dict(run.picks), "本地移植", note, run.scanned, len(run.errors)


def _view_dict(view: StockView) -> dict:
    return asdict(view)


def filter_dividend_b1(views: list[dict], trade_date: str) -> list[dict]:
    """只保留报告交易日出现真实 B1、白线严格高于有效黄线、收盘不破黄线且未触发任何选股风控/S卖出信号的个股。"""
    kept: list[dict] = []
    for view in views:
        yellow = float(view.get("yellow") or 0)
        white = float(view.get("white") or 0)
        if not (trade_date and view.get("as_of") == trade_date and view.get("b1_today") and not view.get("error") and 0 < yellow < white):
            continue
        raw_close = view.get("close")
        close = yellow if raw_close is None else float(raw_close)
        if close < yellow:
            continue
        exclusion = selection_exclusion(
            str(view.get("name") or ""),
            list(view.get("sells") or []),
            str(view.get("brick_action") or ""),
            int(view.get("red_bricks") or 0),
            bool(view.get("macd_veto")),
            close,
            yellow,
            white=white,
            green_before=int(view.get("green_before") or 0),
            new_low=bool(view.get("new_low")),
        )
        if exclusion:
            continue
        kept.append(view)
    return kept


def filter_dividend_weekly_b1(views: list[dict], trade_date: str) -> list[dict]:
    """红利组周线 B1 筛选：当周出现真实周 B1、周线白线严格高于有效周线黄线、收盘不破周线黄线，
    且日线未触发 ST / 近期 S 卖出信号 / MACD 一票否决 / 今日红砖翻绿。
    """
    kept: list[dict] = []
    for view in views:
        w_yellow = float(view.get("weekly_yellow") or 0)
        w_white = float(view.get("weekly_white") or 0)
        if not (
            trade_date
            and view.get("as_of") == trade_date
            and view.get("weekly_b1_today")
            and not view.get("error")
            and 0 < w_yellow < w_white
        ):
            continue
        raw_close = view.get("close")
        close = w_yellow if raw_close is None else float(raw_close)
        if close < w_yellow:
            continue
        exclusion = selection_exclusion(
            str(view.get("name") or ""),
            list(view.get("sells") or []),
            str(view.get("brick_action") or ""),
            int(view.get("red_bricks") or 0),
            bool(view.get("macd_veto")),
            close,
            w_yellow,
            white=w_white,
            green_before=int(view.get("green_before") or 0),
            new_low=bool(view.get("new_low")),
        )
        if exclusion:
            continue
        kept.append(view)
    return kept


# ───────────────────────── 工作台复核 ─────────────────────────

#: 复核一次最多看几只（每只约半秒）
REVIEW_LIMIT = 120
_CODE_RE = re.compile(r"(\d{6})(\.(SH|SZ|BJ))?|(\d{5})\.HK")
#: 港股复核只作参考：写进每只的 notes
HK_NOTES = [
    "港股仅作参考：选股与卖出规则按 A 股框架和参数，未在港股上验证",
    "本地没有港股除权记录，港股 K 线未复权，除权除息日附近的指标会失真",
    "活跃市值是 A 股指标，对港股只作背景",
]
HK_CHART_NOTES = [HK_NOTES[0], "日线与主图同源，按主图价格口径计算", HK_NOTES[2]]


def review_hk_bars(codes: list[str], source: str, payload: object) -> dict:
    """用工作台主图的一整段港股日线运行当前诊断。"""
    from modules.tdx_local_client import supplied_kline_snapshot

    code = codes[0].strip().upper() if len(codes) == 1 else ""
    if not re.fullmatch(r"[0-9]{5}\.HK", code):
        raise ValueError("--bars-stdin 仅接受一只港股（如 00700.HK）")
    if not isinstance(payload, dict) or payload.get("symbol") != code:
        raise ValueError("输入日线的 symbol 必须与复核代码一致")
    bars = payload.get("bars")
    if not isinstance(bars, list) or not bars:
        raise ValueError("没有可用的主图日线")

    rows: list[dict] = []
    for bar in bars:
        if not isinstance(bar, dict):
            raise ValueError("输入日线必须包含日期、开高低收和成交量")
        day = bar.get("date")
        if not isinstance(day, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) is None:
            raise ValueError("输入日线日期必须为 YYYY-MM-DD")
        trade_day = date.fromisoformat(day).strftime("%Y%m%d")
        if rows and trade_day <= rows[-1]["trade_date"]:
            raise ValueError("输入日线日期必须升序且唯一")

        values = [bar.get(key) for key in ("open", "high", "low", "close", "volume")]
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in values):
            raise ValueError(f"{day} 日线的开高低收和成交量必须为有限数字")
        opening, high, low, close, volume = values
        if not (0 < low <= min(opening, close) <= max(opening, close) <= high and volume >= 0):
            raise ValueError(f"{day} 日线的价格区间或成交量无效")
        prev_close = rows[-1]["close"] if rows else close
        rows.append({
            "ts_code": code, "trade_date": trade_day,
            "open": opening, "high": high, "low": low, "close": close,
            "vol": volume, "amount": 0, "pct_chg": round((close / prev_close - 1) * 100, 4),
        })

    with supplied_kline_snapshot(code, rows):
        return review_codes([code], source)


def review_codes(codes: list[str], source: str = "", now: datetime | None = None, trade_date: str = "") -> dict:
    """工作台用：按每日报告同一套规则复核几只股票（选股页签的过滤、Z哥诊断卡）。

    每只给出 status（kept 留下 / dropped 剔除 / stale 待复核）、剔除原因或买入理由，以及砖块、B1、卖出信号
    等要点。代码原样保留交易所（000001.SH 是上证指数，不能截成 000001 再按代码段推断成平安银行）。
    trade_date（选股日）给了时，本地数据早于它的标 stale：盘中通达信按当天实时数据选出，本地日线还停在昨天，
    不能拿昨天的卖出信号剔除今天才出现的信号。收盘后本地缺当天 K 线时用实时行情补一根，和报告口径一致。
    只读，不写任何文件；活跃市值只作背景。
    """
    from modules.tdx_local_client import clear_today_overlay, kline_snapshot, supplied_kline_read, to_symbol

    if trade_date:
        trade_date = datetime.strptime(trade_date.replace("-", ""), "%Y%m%d").strftime("%Y%m%d")
    current_now = now or datetime.now()
    historical = bool(trade_date and trade_date < current_now.strftime("%Y%m%d"))

    targets: list[str] = []
    seen: set[str] = set()
    for raw in codes:
        match = _CODE_RE.fullmatch(raw.strip().upper())
        if not match:
            continue
        code = f"{match.group(4)}.HK" if match.group(4) else f"{match.group(1)}{match.group(2) or ''}"
        if to_symbol(code) not in seen:
            seen.add(to_symbol(code))
            targets.append(code)
    targets = targets[:REVIEW_LIMIT]
    # 收盘后补当天 K 线只对 A 股，且只对按代码段推断得出同一交易所的（行情接口按代码段取市场，
    # 000001.SH 上证指数会被取成深市的 000001）；单只股票无 source 的工作台诊断在交易日 09:30 起即允许补当日盘中/尾盘 K 线
    overlay_codes = [c.split(".")[0] for c in targets if not c.endswith(".HK") and to_symbol(c) == to_symbol(c.split(".")[0])]
    single_live = len(targets) == 1 and not source and not trade_date
    intraday_live = single_live and current_now.weekday() < 5 and (9, 30) <= (current_now.hour, current_now.minute) < QUOTE_AFTER
    off_hours_live = single_live and (current_now.weekday() >= 5 or (current_now.hour, current_now.minute) < (9, 30))
    if not (overlay_codes and not historical):
        overlay = OverlayResult()
    elif intraday_live:
        try:
            overlay = prepare_today_overlay(overlay_codes, current_now, min_time=(9, 30))
        except TypeError:
            overlay = prepare_today_overlay(overlay_codes, now)
    elif off_hours_live:
        try:
            overlay = prepare_today_overlay(overlay_codes, current_now, allow_prior_closed=True)
        except TypeError:
            overlay = prepare_today_overlay(overlay_codes, now)
    else:
        overlay = prepare_today_overlay(overlay_codes, now)
    if overlay_codes and not historical and not supplied_kline_read():
        prepare_history_prefix(overlay_codes)
    items = []
    try:
        for code in targets:
            with kline_snapshot(trade_date if historical else ""):
                view = analyze_view(code)
            hk = code.endswith(".HK")
            stale = bool(trade_date) and not view.error and view.as_of != trade_date
            if stale:
                status, reason = "stale", f"本地数据截至 {view.as_of or '未知'}，缺少选股日 {trade_date} 的日线，待复核"
            else:
                reason = f"无法分析：{view.error}" if view.error else selection_exclusion(
                    view.name, view.sells, view.brick_action, view.red_bricks, view.macd_veto, view.close, view.yellow,
                    white=view.white, green_before=view.green_before, new_low=view.new_low,
                )
                status = "dropped" if reason else "kept"
            items.append({
                "code": code,
                "name": view.name,
                "market": "HK" if hk else "A",
                "status": status,
                "kept": status == "kept",
                "reason": reason,
                "reasons": buy_reasons(view, [source] if source else []) if status == "kept" else [],
                "view": _view_dict(view),
                "notes": (HK_CHART_NOTES if supplied_kline_read() else HK_NOTES) if hk else [],
            })
    finally:
        clear_today_overlay()
    background_day = trade_date or (items[0]["view"]["as_of"] if len(items) == 1 else "")
    amv = amv_summary(through=background_day) if background_day else amv_summary()
    if amv is not None:
        gate_level = amv.get("gate_level", "WAIT")
        _sync_kelly_with_amv_gate([it["view"] for it in items if isinstance(it.get("view"), dict)], gate_level)
        amv = {key: value for key, value in amv.items() if key != "series"}
    out: dict = {"ok": True, "items": items, "amv": amv, "overlay_date": overlay.trade_date}
    if (
        single_live
        and overlay.trade_date
        and overlay.trade_date == current_now.strftime("%Y%m%d")
        and (current_now.hour, current_now.minute) < QUOTE_AFTER
    ):
        iso_day = f"{overlay.trade_date[:4]}-{overlay.trade_date[4:6]}-{overlay.trade_date[6:]}"
        out["daily_bar"] = {"date": iso_day, "state": "forming"}
    return out


def collect_report(
    tdx_dir: Path | None = None,
    watch_file: Path | None = None,
    groups_file: Path | None = None,
    blocks: tuple[str, ...] | None = None,
    include_dividend: bool = True,
    use_quotes: bool = True,
    use_tq: bool = True,
    data_dir: Path | None = None,
    today: date | None = None,
    now: datetime | None = None,
) -> dict:
    from modules.tdx_local_client import TdxLocalClient, business_days_behind, clear_today_overlay
    from modules.tdx_selection import DEFAULT_BOARDS, STALE_DAYS

    now = now or datetime.now()
    today = today or now.date()
    tdx_dir = tdx_dir or default_tdx_dir()
    if tdx_dir is None:
        raise ValueError("没有配置通达信目录：在技能的 .env 里设置 TDX_DIR")
    if watch_file is None and groups_file is None:
        watch_file, groups_file = default_watch_files()
    blocks = configured_blocks() if blocks is None else blocks
    holdings, _ = read_dsh_watchlist(watch_file, groups_file)
    dividend = read_dividend_universe(tdx_dir) if include_dividend else {}
    client = TdxLocalClient(tdx_dir)
    local_date = client.latest_trade_date() or ""

    # 当天行情补齐：本地整体落后时补选股范围内全部个股，否则只补落后的几只和持仓、红利组
    stocks = [s for s in client.get_stock_list() if s["market"] in DEFAULT_BOARDS and not s["is_st"]]
    anchor_day = min(today, datetime.strptime(local_date, "%Y%m%d").date()) if local_date else today
    recent = (anchor_day - timedelta(days=STALE_DAYS)).strftime("%Y%m%d")
    active = [s for s in stocks if s["last_date"] >= recent]
    from modules.sector_breadth import CSI300_ETFS

    behind_local = business_days_behind(local_date, today) if local_date else 0
    lagging = [s["ts_code"].split(".")[0] for s in active if behind_local >= 1 or s["last_date"] < local_date]
    csi300_codes = [code for code, _ in CSI300_ETFS]
    universe = list(dict.fromkeys(holdings + list(dividend) + csi300_codes + lagging))
    backfilled = today < now.date()
    if backfilled:
        overlay = (prepare_today_overlay(universe, datetime.combine(today, datetime.min.time()).replace(hour=17),
                                         closing_day=today.strftime("%Y%m%d"))
                   if use_quotes and behind_local >= 1 else OverlayResult())
    else:
        overlay = prepare_today_overlay(universe, now) if use_quotes else OverlayResult()
    if use_quotes and holdings:
        prepare_history_prefix(holdings)
    data_date = max(local_date, overlay.trade_date)

    cache: dict[str, StockView] = {}

    def view_of(code: str) -> StockView:
        if code not in cache:
            cache[code] = analyze_view(code, dividend.get(code, ""))
        return cache[code]

    try:
        holding_views = [view_of(c) for c in holdings]

        # 选股：优先用通达信自己的公式引擎（通达信开着时），否则本地跑移植的公式；
        # 通达信一键选股写的结果文件只用来对照
        selection_picks, engine, engine_note, scanned, errors = run_block_selection(blocks, data_date, use_tq, now)
        sources: dict[str, list[str]] = {}
        block_info = []
        for name in blocks:
            local = selection_picks.get(name)
            block_info.append({
                "name": name,
                "formula": tdx_formula_names().get(name, name),
                "known": local is not None,
                "count": len(local or []),
                "tdx": compare_with_tdx(local or [], read_selection_block(tdx_dir, name, data_date), data_date),
            })
            for code in local or []:
                sources.setdefault(code, []).append(name)
        picks: list[dict] = []
        dropped: list[dict] = []
        for code, names in sources.items():
            v = view_of(code)
            reason = f"无法分析：{v.error}" if v.error else selection_exclusion(
                v.name, v.sells, v.brick_action, v.red_bricks, v.macd_veto, v.close, v.yellow,
                white=v.white, green_before=v.green_before, new_low=v.new_low,
            )
            if reason:
                dropped.append({"code": code, "name": v.name, "sources": names, "reason": reason, "as_of": v.as_of})
            else:
                picks.append({**_view_dict(v), "sources": names, "reasons": buy_reasons(v, names)})

        # P1：Top-Down 板块宽度聚类、5 日 L2 主力资金与汪汪队（沪深300 ETF）穿透温度计
        from modules.sector_breadth import (
            compute_csi300_etf_thermometer,
            compute_sector_breadth,
            enrich_picks_with_sectors,
        )

        sector_breadth_full = compute_sector_breadth(
            tdx_dir,
            as_of=data_date,
            pick_codes=[p["code"] for p in picks],
        )
        picks, pick_clusters = enrich_picks_with_sectors(picks, sector_breadth_full)
        picks.sort(
            key=lambda p: (
                0 if not p.get("b1_flaws") else 1,
                -len(p["sources"]),
                -(p.get("sector_breadth_pct") if p.get("sector_breadth_pct") is not None else -1.0),
                -p["b1_streak"],
                -float(p.get("effective_b1_score", p["b1_score"])),
            )
        )
        sector_breadth_out = {
            "as_of": sector_breadth_full.get("as_of", data_date),
            "total_sectors": sector_breadth_full.get("total_sectors", 0),
            "sectors": sector_breadth_full.get("sectors", []),
            "pick_clusters": pick_clusters,
        }
        csi300_thermometer = compute_csi300_etf_thermometer(tdx_dir, as_of=data_date)
        etf_penetration = None
        if os.environ.get("ZT_SKIP_ETF_PENETRATION") != "1":
            try:
                from modules.etf_penetration import update_and_get_penetration

                etf_penetration = update_and_get_penetration(
                    as_of=f"{today:%Y-%m-%d}",
                    offline=bool(backfilled),
                )
            except Exception as e:
                logger.warning("获取沪深 300 ETF 穿透率失败（已跳过）：%s", e)

        from modules.formula_replay_hook import capture_gold_amounts

        gold_amounts = capture_gold_amounts(data_dir, client, sources, data_date, today, now)
        if gold_amounts is None and data_dir is not None:
            existing_file = data_dir / f"{today:%Y-%m-%d}.json"
            if existing_file.is_file():
                try:
                    prev_gold = json.loads(existing_file.read_text(encoding="utf-8")).get("gold_observation_amounts")
                    if isinstance(prev_gold, dict) and prev_gold.get("date") == f"{today:%Y-%m-%d}":
                        gold_amounts = prev_gold
                except (OSError, ValueError):
                    pass

        dividend_section = None
        if include_dividend:
            views = [view_of(c) for c in dividend]
            views = [v for v in views if not (v.name and "ST" in v.name.upper())]
            order = {"电力": 0, "银行": 1, "保险": 2}
            view_dicts = [_view_dict(v) for v in views]
            weekly_b1 = filter_dividend_weekly_b1(
                [v for v in view_dicts if v.get("weekly_b1_today")],
                today.strftime("%Y%m%d"),
            )
            weekly_b1.sort(key=lambda v: (order.get(v["industry"], 9), -int(v.get("weekly_b1_streak") or 0), v["code"]))
            daily_b1_count = len(filter_dividend_b1([v for v in view_dicts if v.get("b1_today")], today.strftime("%Y%m%d")))
            dividend_section = {
                "total": len(views),
                "failed": sum(1 for v in views if v.error),
                "white_above_yellow": True,
                "timeframe": "weekly",
                "daily_b1_count": daily_b1_count,
                "b1": weekly_b1,
            }
        empty_follow_up: dict = {"entries": [], "summary": {}}
        follow_up = follow_up_section(load_history(data_dir, f"{today:%Y-%m-%d}")) if data_dir else empty_follow_up
    finally:
        clear_today_overlay()

    amv = amv_summary(through=today.strftime("%Y%m%d")) if backfilled else amv_summary()
    gate_level = (amv or {}).get("gate_level", "WAIT")
    holdings_out = [_view_dict(v) for v in holding_views]
    _sync_kelly_with_amv_gate(picks, gate_level)
    _sync_kelly_with_amv_gate(holdings_out, gate_level)
    if dividend_section and isinstance(dividend_section.get("b1"), list):
        _sync_kelly_with_amv_gate(dividend_section["b1"], gate_level)
    as_of = sorted({v.as_of for v in cache.values() if v.as_of})
    report = {
        "date": f"{today:%Y-%m-%d}",
        "generated_at": f"{now:%Y-%m-%d %H:%M}",
        "data_date": data_date,
        "backfilled": backfilled,
        "local_date": local_date,
        "behind_days": business_days_behind(data_date, today) if data_date else None,
        "stock_dates": [as_of[0], as_of[-1]] if as_of else [],
        "overlay": {
            "applied": overlay.applied,
            "trade_date": overlay.trade_date,
            "skipped": [{"code": c, "reason": r} for c, r in overlay.skipped],
            "error": overlay.error,
            "sources": overlay.sources,
        },
        "amv": amv,
        "amv_behind": bool(amv and data_date and amv["date"].replace("-", "") < data_date),
        "csi300_thermometer": csi300_thermometer,
        "etf_penetration": etf_penetration,
        "sector_breadth": sector_breadth_out,
        "holdings": holdings_out,
        "blocks": block_info,
        "selection": {
            "engine": engine,
            "note": engine_note,
            "scanned": scanned,
            "boards": list(DEFAULT_BOARDS),
            "errors": errors,
        },
        "picks": picks,
        "dropped": dropped,
        "gold_observation_amounts": gold_amounts,
        "dividend": dividend_section,
        "follow_up": follow_up,
        "rules": {
            "exclude": (f"近{SELL_LOOKBACK}日 S1/S2/S3、近{SELL_LOOKBACK}日红砖翻绿且不在白线之上（绿砖数满4块翻红且不创新低的除外）、"
                        "今日红砖翻绿、第4块红砖及以后、MACD一票否决、跌破黄线、ST"),
            "add": "持仓加仓只看 B1：今日有 B1 类买点即可加仓，连续几天一并标出",
            "amv": "活跃市值空头区间（BEAR）触发硬闸门：自动清空工作台「今日选股」推送（报告内保留候选作前向样本）；多头区间叠加 MA10 与上影线预警",
        },
    }
    return report


def picks_publish_error(report: dict) -> str:
    """只有报告当天的完整选股结果可以更新工作台。"""
    expected = report["date"].replace("-", "")
    actual = report["data_date"]
    if actual != expected:
        return f"股票日线截至 {actual or '未知'}，报告交易日为 {expected}；保留上次名单"
    selection = report["selection"]
    blocks = report["blocks"]
    if not blocks or not selection["scanned"] or selection["errors"] or any(not b["known"] for b in blocks):
        return "选股公式未完整执行；保留上次名单"
    if any(p["as_of"].replace("-", "") != expected for p in report["picks"]):
        return "入选股缺少报告当天的日线；保留上次名单"
    return ""


def signal_report_valid(report: dict) -> bool:
    """仅以信号日当天归档的完整扫描作前向样本；旧版本可没有工作台同步字段。"""
    sync = report.get("dsh_sync")
    if sync is not None and (not isinstance(sync, dict) or sync.get("ok") is not True):
        return False
    if report.get("generated_at") and str(report["generated_at"])[:10] != report.get("date"):
        return False
    try:
        return not picks_publish_error(report)
    except (KeyError, TypeError, AttributeError):
        return False


def write_report(
    out_dir: Path,
    sync_dsh: bool = True,
    amv_refresh: dict | None = None,
    allow_bear_sync: bool = False,
    **kwargs,
) -> Path:
    """生成当天报告：data/YYYY-MM-DD.json + YYYY-MM-DD.html，并刷新 index.html 指向最新一天。

    ``sync_dsh``：把入选名单交给工作台（写 report-picks.json，工作台一分钟内同步进「今日选股」分组）。
    当活跃市值处于空头区间（BEAR）且 ``allow_bear_sync=False`` 时，硬闸门生效：清空 report-picks.json 推送，
    防止熊市自动往工作台塞入大量选股标的。
    """
    from modules.daily_report_html import render_index, render_report

    data_dir = out_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    from modules.tdx_local_client import kline_snapshot
    target = kwargs.get("today")
    if target and target < (kwargs.get("now") or datetime.now()).date():
        with kline_snapshot(target.strftime("%Y%m%d")):
            report = collect_report(data_dir=data_dir, **kwargs)
        error = picks_publish_error(report)
        skipped = [s for s in report["overlay"]["skipped"] if "停牌或无成交" not in s["reason"]]
        applied = report["overlay"]["applied"]
        too_many_skipped = len(skipped) > max(30, applied // 10) if applied > 0 else bool(skipped)
        if error or too_many_skipped:
            raise ValueError(error or f"{len(skipped)} 只缺少可核实的目标日收盘行情，首只 {skipped[0]['code']}")
    else:
        report = collect_report(data_dir=data_dir, **kwargs)
    if amv_refresh is not None:
        report["amv_refresh"] = amv_refresh
    if sync_dsh:
        from modules.dsh_watchlist_sync import SyncResult, write_picks_file

        error = picks_publish_error(report)
        if error:
            logger.warning("今日选股未发布：%s", error)
            report["dsh_sync"] = asdict(SyncResult(error=error))
        else:
            amv_info = report.get("amv") or {}
            bear_gated = (not allow_bear_sync) and amv_info.get("state") == "BEAR"
            if bear_gated:
                gate_reason = (
                    f"活跃市值空头区间（第 {amv_info.get('days_in_state', 0)} 天），"
                    "硬闸门已拦截自动推送并清空工作台「今日选股」"
                )
                logger.info("0AMV 硬闸门生效：%s", gate_reason)
                report["dsh_sync"] = asdict(
                    write_picks_file([], report["date"], gated=True, gate_reason=gate_reason)
                )
            else:
                report["dsh_sync"] = asdict(write_picks_file(report["picks"], report["date"]))
    (data_dir / f"{report['date']}.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    days = report_days(data_dir)
    path = out_dir / f"{report['date']}.html"
    path.write_text(render_report(report, days), encoding="utf-8")
    (out_dir / "index.html").write_text(render_index(days), encoding="utf-8")
    return path

