"""本地固定路径每日日线增量同步（通达信官网 g4day 压缩包优先，免费批量行情兜底）。

设计原则：
- 绝不修改用户本机通达信（D:/new_tdx64）原目录，只做只读底座；
- 每日增量以单日精简 JSON（YYYYMMDD.json）存放在固定目录（默认 DSH_HOME/daily-bars）；
- 每个文件包含沪深两市全部 A 股与场内 ETF 的当日原始日线：[open, high, low, close, vol_shou, amount_yuan]；
- 交易工作台后端批量选股与本地 K 线加载器统一读取该目录，实现零网络延迟的全市场秒扫。
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import struct
import time
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Iterable

import requests

logger = logging.getLogger(__name__)

DIRECT_PROXIES: dict[str, str] = {"http": "", "https": ""}
DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}

TDX_LIST_URL = "https://www.tdx.com.cn/tdxonline/down/datadown_dc.html"
TDX_G4DAY_URL = "https://www.tdx.com.cn/products/data/data/g4day/{ymd}.zip"

COD_RECORD_SIZE = 150
MDT_RECORD_SIZE = 256

_STOCK_PREFIXES: dict[str, tuple[str, ...]] = {
    "sh": ("600", "601", "603", "605", "688", "689"),
    "sz": ("000", "001", "002", "003", "300", "301", "302"),
    "bj": ("920", "430", "83", "87", "88"),
}
_ETF_PREFIXES: dict[str, tuple[str, ...]] = {
    "sh": ("51", "56", "58"),
    "sz": ("159",),
}


def is_tracked_symbol(key: str) -> bool:
    """只保留 A 股个股与沪深场内 ETF（键形如 sh600519 / sz159919）。"""
    if len(key) != 8:
        return False
    mkt, code = key[:2].lower(), key[2:]
    if not code.isdigit():
        return False
    return code.startswith(_STOCK_PREFIXES.get(mkt, ())) or code.startswith(_ETF_PREFIXES.get(mkt, ()))


def default_daily_bars_dir() -> Path:
    explicit = os.environ.get("DSH_DAILY_BARS_DIR", "").strip()
    if explicit:
        return Path(explicit)
    dsh_home = os.environ.get("ZT_DSH_HOME", "").strip() or os.environ.get("DSH_HOME", "").strip()
    if dsh_home:
        return Path(dsh_home) / "daily-bars"
    # 回退到技能目录下 data/daily-bars
    return Path(__file__).resolve().parent.parent / "data" / "daily-bars"


def parse_tdx_g4_zip(raw_zip: bytes, expected_ymd: str | None = None) -> tuple[str, dict[str, list[float]]]:
    """解析通达信官网四代每日数据包（g4day/YYYYMMDD.zip）。

    返回 (YYYYMMDD, {sh600519: [open, high, low, close, vol_shou, amount_yuan]})。
    """
    bars: dict[str, list[float]] = {}
    detected_ymd = expected_ymd or ""
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        names = {n.lower(): n for n in zf.namelist()}
        for mkt in ("sh", "sz"):
            cod_key = next((k for k in names if k.startswith(mkt) and k.endswith(".cod")), None)
            mdt_key = next((k for k in names if k.startswith(mkt) and k.endswith(".mdt")), None)
            if not cod_key or not mdt_key:
                continue
            if not detected_ymd:
                m = re.search(r"(\d{6})\.cod$", cod_key)
                if m:
                    detected_ymd = "20" + m.group(1)
            cod = zf.read(names[cod_key])
            mdt = zf.read(names[mdt_key])
            n_cod = len(cod) // COD_RECORD_SIZE
            n_mdt = len(mdt) // MDT_RECORD_SIZE
            n = min(n_cod, n_mdt)
            for i in range(n):
                c_off = i * COD_RECORD_SIZE
                code = cod[c_off : c_off + 6].decode("ascii", errors="ignore").strip("\x00 ")
                key = f"{mkt}{code}"
                if not is_tracked_symbol(key):
                    continue
                m_off = i * MDT_RECORD_SIZE
                _pre, o, h, l, c = struct.unpack_from("<5f", mdt, m_off + 4)
                vol_shou = struct.unpack_from("<I", mdt, m_off + 32)[0]
                amt_yuan = struct.unpack_from("<f", mdt, m_off + 40)[0]
                if not (c > 0 and o > 0 and h >= l > 0 and h >= o and h >= c and l <= o and l <= c):
                    continue
                if vol_shou <= 0:
                    continue
                prec = 3 if code.startswith(_ETF_PREFIXES.get(mkt, ())) else 2
                bars[key] = [
                    round(float(o), prec),
                    round(float(h), prec),
                    round(float(l), prec),
                    round(float(c), prec),
                    int(vol_shou),
                    round(float(amt_yuan), 2) if amt_yuan > 0 else 0.0,
                ]
    return detected_ymd, bars


def fetch_available_tdx_dates(*, timeout: float = 12.0) -> list[str]:
    """从通达信官网列表页获取最近可下载的 g4day 日期列表（升序 YYYYMMDD）。"""
    r = requests.get(TDX_LIST_URL, headers=DEFAULT_HEADERS, proxies=DIRECT_PROXIES, timeout=timeout)
    r.raise_for_status()
    found = sorted(set(re.findall(r"/g4day/(20\d{6})\.zip", r.text, re.I)))
    return found


def download_tdx_g4_zip(ymd: str, *, timeout: float = 30.0) -> bytes:
    """下载单个交易日的通达信官网 g4day 压缩包（仅 1 次 HTTP 请求）。"""
    url = TDX_G4DAY_URL.format(ymd=ymd)
    r = requests.get(
        url,
        headers={**DEFAULT_HEADERS, "Referer": TDX_LIST_URL},
        proxies=DIRECT_PROXIES,
        timeout=timeout,
    )
    r.raise_for_status()
    if len(r.content) < 1024 or r.content[:2] != b"PK":
        raise ValueError(f"下载内容不是有效 zip（{len(r.content)} bytes）")
    return r.content


def _collect_local_symbols(tdx_dir: Path | None) -> list[str]:
    """从本机通达信 vipdoc 枚举所有 A 股与 ETF 键（sh600519 等），供腾讯批量兜底使用。"""
    if not tdx_dir or not tdx_dir.is_dir():
        return []
    keys: list[str] = []
    for mkt in ("sh", "sz", "bj"):
        lday = tdx_dir / "vipdoc" / mkt / "lday"
        if not lday.is_dir():
            continue
        for p in lday.iterdir():
            if p.suffix.lower() != ".day":
                continue
            k = p.stem.lower()
            if is_tracked_symbol(k):
                keys.append(k)
    return sorted(set(keys))


def fetch_tencent_batch_day(
    keys: Iterable[str],
    *,
    batch_size: int = 60,
    pause_sec: float = 0.35,
    timeout: float = 10.0,
) -> tuple[str, dict[str, list[float]]]:
    """兜底通道：分批调用腾讯免费公开行情（每批 60 只带停顿，全市场约 80~90 次请求）。"""
    key_list = list(keys)
    bars: dict[str, list[float]] = {}
    trade_ymd = ""
    for start in range(0, len(key_list), batch_size):
        chunk = key_list[start : start + batch_size]
        if start > 0 and pause_sec > 0:
            time.sleep(pause_sec)
        try:
            r = requests.get(
                "http://qt.gtimg.cn/q=" + ",".join(chunk),
                headers=DEFAULT_HEADERS,
                proxies=DIRECT_PROXIES,
                timeout=timeout,
            )
            r.raise_for_status()
        except Exception as e:
            logger.warning("腾讯批量行情第 %d 批失败：%s", start // batch_size + 1, e)
            continue
        for line in r.text.splitlines():
            if "=" not in line:
                continue
            left, right = line.split("=", 1)
            m = re.search(r"v_([a-z]{2}\d{6})$", left.strip(), re.I)
            if not m:
                continue
            key = m.group(1).lower()
            parts = right.strip('"; ').split("~")
            if len(parts) < 38:
                continue
            try:
                c = float(parts[3] or 0)
                o = float(parts[5] or 0)
                vol_shou = int(float(parts[6] or 0))
                ts = str(parts[30] or "")
                h = float(parts[33] or 0)
                l = float(parts[34] or 0)
                amt_wan = float(parts[37] or 0)
            except (ValueError, IndexError):
                continue
            if len(ts) >= 8 and ts[:8].isdigit():
                d = ts[:8]
                if d > trade_ymd:
                    trade_ymd = d
            if not (c > 0 and o > 0 and h >= l > 0 and vol_shou > 0):
                continue
            prec = 3 if key[2:].startswith(_ETF_PREFIXES.get(key[:2], ())) else 2
            bars[key] = [
                round(o, prec),
                round(h, prec),
                round(l, prec),
                round(c, prec),
                vol_shou,
                round(amt_wan * 10000.0, 2) if amt_wan > 0 else 0.0,
            ]
    return trade_ymd, bars


def write_daily_bars_file(out_dir: Path, ymd: str, source: str, bars: dict[str, list[float]]) -> Path:
    """原子落盘单日增量 JSON（YYYYMMDD.json）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{ymd}.json"
    tmp = out_dir / f"{ymd}.json.tmp"
    payload = {
        "date": ymd,
        "source": source,
        "synced_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(bars),
        "bars": bars,
    }
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(target)
    return target


def read_daily_bars_meta(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("bars"), dict):
            return data
    except (OSError, ValueError):
        pass
    return None


def local_tdx_latest_date(tdx_dir: Path | None) -> str:
    """读取本机通达信 sh000001.day 最后一根日期（YYYYMMDD）。"""
    if not tdx_dir:
        return ""
    p = tdx_dir / "vipdoc" / "sh" / "lday" / "sh000001.day"
    if not p.is_file():
        return ""
    try:
        size = p.stat().st_size
        if size < 32:
            return ""
        with p.open("rb") as f:
            f.seek(size - 32)
            ymd = struct.unpack("<I", f.read(4))[0]
        return str(ymd) if 19900101 <= ymd <= 21001231 else ""
    except OSError:
        return ""


def sync_daily_bars(
    *,
    out_dir: Path | None = None,
    tdx_dir: Path | None = None,
    from_zip: Path | None = None,
    target_date: str | None = None,
    keep_recent_days: int = 10,
    fallback_tencent: bool = True,
    force: bool = False,
) -> dict:
    """同步每日日线增量到本地固定目录。

    优先级：
    1. 若指定 from_zip：直接离线导入该通达信 g4day 压缩包；
    2. 否则查询通达信官网最新 g4day 日期，补齐本机通达信之后（或最近若干天内）尚未入库的日期；
    3. 若今天已收盘（>=15:05）且官网尚未放出当天包、本机通达信也没有今天，则用腾讯批量行情兜底。
    """
    dest = out_dir or default_daily_bars_dir()
    if tdx_dir is None:
        raw_tdx = os.environ.get("TDX_DIR", "").strip()
        tdx_dir = Path(raw_tdx) if raw_tdx else None

    result: dict = {
        "out_dir": str(dest),
        "tdx_latest": local_tdx_latest_date(tdx_dir),
        "synced": [],
        "skipped": [],
        "errors": [],
    }

    if from_zip is not None:
        ymd, bars = parse_tdx_g4_zip(from_zip.read_bytes(), expected_ymd=target_date)
        if not ymd or not bars:
            raise ValueError(f"未能从 {from_zip} 解析出有效日线数据")
        p = write_daily_bars_file(dest, ymd, "tdx-g4day-local", bars)
        result["synced"].append({"date": ymd, "source": "tdx-g4day-local", "count": len(bars), "file": str(p)})
        return result

    tdx_latest = result["tdx_latest"]
    try:
        avail = fetch_available_tdx_dates()
    except Exception as e:
        avail = []
        result["errors"].append(f"获取通达信官网日期列表失败：{e}")

    if target_date:
        want = [target_date.replace("-", "")]
    elif avail:
        newer = [d for d in avail if not tdx_latest or d > tdx_latest]
        # 即使本地通达信已同步到最新，也把官网最新 1 天同步一份进固定目录作为热备
        want = newer if newer else avail[-1:]
        want = want[-keep_recent_days:]
    else:
        want = []

    for ymd in want:
        existing_file = dest / f"{ymd}.json"
        if existing_file.is_file() and not force:
            meta = read_daily_bars_meta(existing_file)
            if meta and str(meta.get("source", "")).startswith("tdx-g4day"):
                result["skipped"].append(ymd)
                continue
        if avail and ymd not in avail:
            continue
        try:
            raw_zip = download_tdx_g4_zip(ymd)
            parsed_ymd, bars = parse_tdx_g4_zip(raw_zip, expected_ymd=ymd)
            if bars:
                p = write_daily_bars_file(dest, parsed_ymd or ymd, "tdx-g4day", bars)
                result["synced"].append({"date": parsed_ymd or ymd, "source": "tdx-g4day", "count": len(bars), "file": str(p)})
        except Exception as e:
            result["errors"].append(f"下载 {ymd} 官网包失败：{e}")

    # 兜底：工作日 15:05 后，若今天既不在本地通达信也不在官网已同步列表中，则用腾讯批量行情补齐
    now = datetime.now()
    today_ymd = date.today().strftime("%Y%m%d")
    synced_dates = {item["date"] for item in result["synced"]} | set(result["skipped"])
    need_today_fallback = (
        fallback_tencent
        and now.weekday() < 5
        and (now.hour, now.minute) >= (15, 5)
        and (not tdx_latest or tdx_latest < today_ymd)
        and today_ymd not in synced_dates
        and (not target_date or target_date.replace("-", "") == today_ymd)
    )
    if need_today_fallback:
        keys = _collect_local_symbols(tdx_dir)
        if keys:
            t_ymd, bars = fetch_tencent_batch_day(keys)
            if t_ymd == today_ymd and len(bars) >= 500:
                p = write_daily_bars_file(dest, t_ymd, "tencent-batch", bars)
                result["synced"].append({"date": t_ymd, "source": "tencent-batch", "count": len(bars), "file": str(p)})

    return result
