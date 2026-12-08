"""沪深 300 ETF 穿透率（T+1）计算与本地历史存档。

核心公式（对齐群聊 & Z 哥口径）：
    沪深300 ETF 穿透率 = 沪深300 全部场内 ETF 合计规模 / 沪深300 指数调整自由流通市值 × 100%

数据来源（均为免付费官方公开接口，自动绕过本机代理，网络异常时优雅降级为本地缓存）：
- 份额（T+1）：上交所官方 ETF 规模接口（支持任意历史日期）+ 深交所官方 ETF 列表接口（逐日存档）
- 指数收盘与权重：中证指数官网（csindex.com.cn）日行情与月末官方权重文件（000300closeweight.xls）
- ETF 收盘价：优先本地通达信 .day（只读），缺失日由腾讯/新浪/深交所公开行情补齐

历史校准锚点：
- 924 行情峰值：≈ 5.2%
- 2026-11-30（T+1 对应 11-27）：≈ 2.62%
"""

from __future__ import annotations

import json
import logging
import os
import re
import struct
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

#: 国内官方接口直连，绕过本机代理（避免 127.0.0.1:7890 代理断开）
DIRECT_PROXIES: dict[str, str] = {"http": "", "https": ""}
DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
}

#: Z 哥 924 行情历史最高穿透率锚点（%）
BENCHMARK_924_PCT = 5.2

#: 2026-11-30 经中证官方权重（000300closeweight.xls）+ 100%靠档蓝筹簇校准的自由流通市值/点位比值（亿元/点）
#: 234,100 亿元 / 4114.32 点 = 56.8988 亿/点
DEFAULT_DIVISOR_YI_PER_PT = 56.8988

#: 上交所纯跟踪沪深 300 的宽基 ETF 代码白名单（排除增强/现金流/AH/红利/ESG 等衍生品）
SSE_PURE_300_CODES: tuple[str, ...] = (
    "510300",  # 华泰柏瑞沪深300ETF
    "510310",  # 易方达沪深300ETF
    "510330",  # 华夏沪深300ETF
    "515330",  # 天弘沪深300ETF
    "510360",  # 广发沪深300ETF
    "515390",  # 华安沪深300ETF
    "510380",  # 国寿安保沪深300ETF
    "510350",  # 工银沪深300ETF
    "510320",  # 中金沪深300ETF
    "515380",  # 泰康沪深300ETF
    "515660",  # 国联安沪深300ETF
    "563520",  # 永赢沪深300ETF
    "515310",  # 汇添富沪深300ETF
    "561930",  # 招商沪深300ETF
    "510390",  # 平安沪深300ETF
    "515130",  # 博时沪深300ETF
    "510370",  # 兴业沪深300ETF
    "515360",  # 方正富邦沪深300ETF
    "515350",  # 民生加银沪深300ETF
)

#: 深交所纯跟踪沪深 300 的宽基 ETF 兜底代码
SZSE_PURE_300_CODES: tuple[str, ...] = (
    "159919",  # 嘉实沪深300ETF
    "159673",  # 鹏华沪深300ETF
    "159925",  # 南方沪深300ETF
    "159330",  # 东财沪深300ETF
    "159300",  # 富国沪深300ETF
    "159393",  # 万家沪深300ETF
)

#: 四大核心沪深 300 ETF（汪汪队主渠道）
TOP4_CODES: tuple[str, ...] = ("510300", "510310", "510330", "159919")

_NON_PURE_KEYWORDS: tuple[str, ...] = (
    "增强", "增ETF", "ETF增", "价值", "红利", "成长", "低波", "质量", "ESG",
    "医药", "卫生", "消费", "金融", "地产", "信息", "科技", "工业", "材料",
    "能源", "公用", "电信", "非银", "银行", "军工", "制造", "可选", "主要",
    "现金", "AH", "HGS", "指增", "策略", "动量", "贝塔", "等权", "周期",
    "港", "美", "纳斯", "标普", "日经", "恒生", "500", "1000", "2000",
    "创业", "科创", "双创", "北证", "债",
)


def default_cache_path() -> Path:
    root = Path(__file__).resolve().parent.parent
    data_dir = os.environ.get("DATA_DIR")
    if data_dir:
        return Path(data_dir) / "csi300_etf_penetration.json"
    return root / "data" / "csi300_etf_penetration.json"


def _is_pure_300_name(name: str) -> bool:
    if "300" not in name:
        return False
    return not any(k in name for k in _NON_PURE_KEYWORDS)


# ───────────────────────── 纯 Python BIFF8 (.xls) 解析（中证官方权重表） ─────────────────────────


def _decode_rk(rk: int) -> float:
    if rk & 0x02:
        val = float(struct.unpack("<i", struct.pack("<I", rk & 0xFFFFFFFC))[0] >> 2)
    else:
        val = struct.unpack("<d", struct.pack("<II", 0, rk & 0xFFFFFFFC))[0]
    if rk & 0x01:
        val /= 100.0
    return val


def parse_biff8_xls(raw: bytes) -> list[list]:
    """极简只读 BIFF8 .xls 解析器，用于读取中证官网 000300closeweight.xls（零第三方依赖）。"""
    if len(raw) < 512 or raw[:4] != b"\xd0\xcf\x11\xe0":
        return []
    sector_shift = struct.unpack_from("<H", raw, 30)[0]
    sec_size = 1 << sector_shift
    first_dir_sec = struct.unpack_from("<i", raw, 48)[0]
    difat = [struct.unpack_from("<i", raw, 76 + 4 * i)[0] for i in range(109)]
    fat: list[int] = []
    for s in difat:
        if s < 0:
            break
        off = 512 + s * sec_size
        if off + sec_size <= len(raw):
            fat.extend(struct.unpack_from(f"<{sec_size // 4}i", raw, off))

    def read_chain(start_sec: int) -> bytes:
        chunks = []
        s = start_sec
        seen: set[int] = set()
        while 0 <= s < len(fat) and s not in seen:
            seen.add(s)
            off = 512 + s * sec_size
            chunks.append(raw[off : off + sec_size])
            s = fat[s]
        return b"".join(chunks)

    dir_bytes = read_chain(first_dir_sec)
    wb_start = None
    wb_size = 0
    for i in range(0, len(dir_bytes), 128):
        entry = dir_bytes[i : i + 128]
        if len(entry) < 128:
            break
        nlen = struct.unpack_from("<H", entry, 64)[0]
        name = entry[: max(0, nlen - 2)].decode("utf-16le", errors="ignore")
        if name.lower() in ("workbook", "book"):
            wb_start = struct.unpack_from("<i", entry, 116)[0]
            wb_size = struct.unpack_from("<I", entry, 120)[0]
            break
    if wb_start is None:
        return []
    wb = read_chain(wb_start)[:wb_size]

    pos = 0
    sst: list[str] = []
    cells: dict[tuple[int, int], object] = {}
    while pos + 4 <= len(wb):
        rec_id, rec_len = struct.unpack_from("<HH", wb, pos)
        pos += 4
        data = wb[pos : pos + rec_len]
        pos += rec_len
        if rec_id == 0x00FC:  # SST
            chunks = [data]
            while pos + 4 <= len(wb):
                nid, nlen = struct.unpack_from("<HH", wb, pos)
                if nid != 0x003C:
                    break
                pos += 4
                chunks.append(wb[pos : pos + nlen])
                pos += nlen
            ci = 0
            off = 8
            if len(chunks[0]) < 8:
                continue
            _, total_u = struct.unpack_from("<II", chunks[0], 0)

            def read_bytes(n: int) -> bytes:
                nonlocal ci, off
                out = b""
                while n > 0 and ci < len(chunks):
                    avail = len(chunks[ci]) - off
                    take = min(n, avail)
                    out += chunks[ci][off : off + take]
                    off += take
                    n -= take
                    if off >= len(chunks[ci]) and n > 0:
                        ci += 1
                        off = 0
                return out

            for _ in range(total_u):
                if ci >= len(chunks):
                    break
                if off >= len(chunks[ci]):
                    ci += 1
                    off = 0
                    if ci >= len(chunks):
                        break
                hdr = read_bytes(3)
                if len(hdr) < 3:
                    break
                cch = struct.unpack("<H", hdr[:2])[0]
                flags = hdr[2]
                rich = (flags & 0x08) != 0
                ext = (flags & 0x04) != 0
                is_u16 = (flags & 0x01) != 0
                rt = struct.unpack("<H", read_bytes(2))[0] if rich else 0
                ex_sz = struct.unpack("<I", read_bytes(4))[0] if ext else 0
                chars: list[str] = []
                rem = cch
                while rem > 0 and ci < len(chunks):
                    if off >= len(chunks[ci]):
                        ci += 1
                        if ci >= len(chunks):
                            break
                        is_u16 = (chunks[ci][0] & 0x01) != 0
                        off = 1
                    bpc = 2 if is_u16 else 1
                    avail_chars = (len(chunks[ci]) - off) // bpc
                    take = min(rem, avail_chars)
                    raw_s = chunks[ci][off : off + take * bpc]
                    off += take * bpc
                    rem -= take
                    chars.append(raw_s.decode("utf-16le" if is_u16 else "latin1"))
                sst.append("".join(chars))
                if rt:
                    read_bytes(4 * rt)
                if ex_sz:
                    read_bytes(ex_sz)
        elif rec_id == 0x00FD and len(data) >= 10:
            r, c, _, idx = struct.unpack_from("<HHHI", data, 0)
            cells[(r, c)] = sst[idx] if idx < len(sst) else ""
        elif rec_id == 0x0203 and len(data) >= 14:
            r, c, _ = struct.unpack_from("<HHH", data, 0)
            cells[(r, c)] = struct.unpack_from("<d", data, 6)[0]
        elif rec_id == 0x027E and len(data) >= 10:
            r, c, _, rk = struct.unpack_from("<HHHI", data, 0)
            cells[(r, c)] = _decode_rk(rk)
        elif rec_id == 0x00BD and len(data) >= 6:
            r, c1 = struct.unpack_from("<HH", data, 0)
            for k in range((len(data) - 6) // 6):
                _, rk = struct.unpack_from("<HI", data, 4 + k * 6)
                cells[(r, c1 + k)] = _decode_rk(rk)
        elif rec_id == 0x0204 and len(data) >= 8:
            r, c, _, slen = struct.unpack_from("<HHHH", data, 0)
            cells[(r, c)] = data[8 : 8 + slen].decode("latin1", errors="ignore")

    if not cells:
        return []
    max_r = max(r for r, _ in cells)
    max_c = max(c for _, c in cells)
    return [[cells.get((r, c), "") for c in range(max_c + 1)] for r in range(max_r + 1)]


# ───────────────────────── 数据采集函数 ─────────────────────────


def fetch_csi300_index_closes(start_date: str, end_date: str, *, timeout: float = 12.0) -> dict[str, float]:
    """从中证指数官网拉取沪深 300（000300）日收盘点位，返回 {YYYY-MM-DD: close}。"""
    url = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
    params = {
        "indexCode": "000300",
        "startDate": start_date.replace("-", ""),
        "endDate": end_date.replace("-", ""),
    }
    r = requests.get(
        url,
        params=params,
        headers={**DEFAULT_HEADERS, "Referer": "https://www.csindex.com.cn/"},
        proxies=DIRECT_PROXIES,
        timeout=timeout,
    )
    r.raise_for_status()
    data = r.json().get("data") or []
    out: dict[str, float] = {}
    for row in data:
        td = str(row.get("tradeDate") or "").strip()
        close = row.get("close")
        if len(td) == 8 and close is not None:
            out[f"{td[:4]}-{td[4:6]}-{td[6:8]}"] = float(close)
    return out


def fetch_sse_csi300_shares(stat_date: str, *, timeout: float = 12.0) -> dict[str, float]:
    """从上交所官网拉取指定交易日（T+1）纯沪深 300 ETF 份额，返回 {6位代码: 万份}。"""
    url = "https://query.sse.com.cn/commonQuery.do"
    params = {
        "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
        "STAT_DATE": stat_date,
    }
    r = requests.get(
        url,
        params=params,
        headers={**DEFAULT_HEADERS, "Referer": "https://www.sse.com.cn/"},
        proxies=DIRECT_PROXIES,
        timeout=timeout,
    )
    r.raise_for_status()
    rows = r.json().get("result") or []
    whitelist = set(SSE_PURE_300_CODES)
    out: dict[str, float] = {}
    for row in rows:
        code = str(row.get("SEC_CODE") or "").strip()
        name = str(row.get("SEC_NAME") or "").strip()
        if not code:
            continue
        if code in whitelist or (code.startswith(("51", "56", "58")) and _is_pure_300_name(name)):
            try:
                vol = float(row.get("TOT_VOL") or 0)
            except (TypeError, ValueError):
                continue
            if vol > 0:
                out[code] = vol
    return out


def fetch_szse_csi300_shares(*, timeout: float = 12.0) -> tuple[str, dict[str, float]]:
    """从深交所官网拉取最新 T+1 纯沪深 300 ETF 份额，返回 (份额日期 YYYY-MM-DD, {6位代码: 万份})。"""
    url = "https://www.szse.cn/api/report/ShowReport/data"
    headers = {**DEFAULT_HEADERS, "Referer": "https://www.szse.cn/"}
    share_date = ""
    out: dict[str, float] = {}
    for page in range(1, 6):
        r = requests.get(
            url,
            params={
                "SHOWTYPE": "JSON",
                "CATALOGID": "1945",
                "TABKEY": "tab1",
                "txtQueryKeyAndJC": "沪深300",
                "PAGENO": str(page),
            },
            headers=headers,
            proxies=DIRECT_PROXIES,
            timeout=timeout,
        )
        r.raise_for_status()
        arr = r.json()
        if not arr:
            break
        block = arr[0]
        meta = block.get("metadata") or {}
        if not share_date:
            dqgm_hdr = str((meta.get("cols") or {}).get("dqgm") or "")
            m = re.search(r"(\d{4}-\d{2}-\d{2})", dqgm_hdr)
            if m:
                share_date = m.group(1)
        rows = block.get("data") or []
        if not rows:
            break
        for row in rows:
            idx = str(row.get("nhzs") or "").strip()
            if not (idx.startswith("000300") or idx.startswith("399300")):
                continue
            m_c = re.search(r"<u>(\d{6})</u>", str(row.get("sys_key") or ""))
            m_n = re.search(r"<u>([^<]+)</u>", str(row.get("kzjcurl") or ""))
            code = m_c.group(1) if m_c else ""
            name = m_n.group(1) if m_n else ""
            if not code or any(k in name for k in _NON_PURE_KEYWORDS):
                continue
            try:
                gm = float(str(row.get("dqgm") or "0").replace(",", ""))
            except ValueError:
                continue
            if gm > 0:
                out[code] = gm
        if page >= int(meta.get("pagecount") or 1):
            break
    return share_date, out


def fetch_tencent_etf_quotes(codes: list[str], *, timeout: float = 10.0) -> dict[str, tuple[str, float, float]]:
    """一次请求从腾讯行情拿到多只 ETF 的最新价与昨收：{code: (YYYY-MM-DD, close, pre_close)}。"""
    if not codes:
        return {}
    qt_codes = ",".join(("sh" if c.startswith(("5", "6")) else "sz") + c for c in codes)
    r = requests.get(
        f"http://qt.gtimg.cn/q={qt_codes}",
        headers=DEFAULT_HEADERS,
        proxies=DIRECT_PROXIES,
        timeout=timeout,
    )
    r.raise_for_status()
    out: dict[str, tuple[str, float, float]] = {}
    for line in r.text.splitlines():
        if "=" not in line:
            continue
        left, right = line.split("=", 1)
        code = left[-6:]
        parts = right.strip('"; ').split("~")
        if len(parts) > 31:
            try:
                close = float(parts[3] or 0)
                pre_close = float(parts[4] or 0)
                ts = str(parts[30] or "")
                dt = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}" if len(ts) >= 8 and ts[:8].isdigit() else ""
                if close > 0:
                    out[code] = (dt, close, pre_close)
            except (ValueError, IndexError):
                continue
    return out


def fetch_sina_etf_history(code: str, datalen: int = 35, *, timeout: float = 10.0) -> dict[str, float]:
    """从新浪接口拉取单只 ETF 最近 N 个交易日收盘价 {YYYY-MM-DD: close}。"""
    prefix = "sh" if code.startswith(("5", "6")) else "sz"
    url = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
    r = requests.get(
        url,
        params={"symbol": f"{prefix}{code}", "scale": "240", "ma": "no", "datalen": str(datalen)},
        headers=DEFAULT_HEADERS,
        proxies=DIRECT_PROXIES,
        timeout=timeout,
    )
    r.raise_for_status()
    rows = r.json()
    if not isinstance(rows, list):
        return {}
    out: dict[str, float] = {}
    for row in rows:
        day = str(row.get("day") or "")[:10]
        try:
            close = float(row.get("close") or 0)
        except (TypeError, ValueError):
            continue
        if len(day) == 10 and close > 0:
            out[day] = close
    return out


def _read_tdx_etf_closes(codes: list[str], count: int = 45) -> dict[str, dict[str, float]]:
    """只读读取本地通达信 .day 里的 ETF 日收盘价（零网络耗时）。"""
    out: dict[str, dict[str, float]] = {}
    try:
        from modules.tdx_local_client import TdxLocalClient

        tdx_dir = os.environ.get("TDX_DIR")
        if not tdx_dir or not Path(tdx_dir).is_dir():
            return out
        client = TdxLocalClient(tdx_dir)
        for code in codes:
            sfx = "SH" if code.startswith(("5", "6")) else "SZ"
            kl = client.get_kline_dicts(f"{code}.{sfx}", count=count) or []
            if kl:
                out[code] = {
                    f"{str(k['date'])[:4]}-{str(k['date'])[4:6]}-{str(k['date'])[6:8]}": float(k["close"])
                    for k in kl
                    if k.get("date") and k.get("close")
                }
    except Exception as e:
        logger.debug("读取本地 TDX ETF 日线失败（忽略）：%s", e)
    return out


def calibrate_free_float_divisor(
    existing_cal: dict | None = None,
    *,
    timeout: float = 15.0,
) -> dict:
    """利用中证官网最新 000300closeweight.xls + 100% 靠档蓝筹簇，自动校准沪深 300 自由流通市值/点位比值。

    仅当官网权重文件日期晚于缓存时重算；网络异常时保留现有缓存或回退到 DEFAULT_DIVISOR_YI_PER_PT。
    """
    fallback = dict(existing_cal or {})
    fallback.setdefault("divisor_yi_per_pt", DEFAULT_DIVISOR_YI_PER_PT)
    try:
        url = "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/closeweight/000300closeweight.xls"
        r = requests.get(
            url,
            headers={**DEFAULT_HEADERS, "Referer": "https://www.csindex.com.cn/"},
            proxies=DIRECT_PROXIES,
            timeout=timeout,
        )
        r.raise_for_status()
        rows = parse_biff8_xls(r.content)
        if len(rows) < 50:
            return fallback
        data = rows[1:]
        w_date_raw = str(data[0][0]).strip()
        if len(w_date_raw) != 8 or not w_date_raw.isdigit():
            return fallback
        if existing_cal and existing_cal.get("weight_date") == w_date_raw and existing_cal.get("divisor_yi_per_pt"):
            return existing_cal

        w_date_dash = f"{w_date_raw[:4]}-{w_date_raw[4:6]}-{w_date_raw[6:8]}"
        idx_closes = fetch_csi300_index_closes(w_date_dash, w_date_dash, timeout=timeout)
        idx_close = idx_closes.get(w_date_dash)
        if not idx_close:
            return fallback

        cons = []
        for row in data:
            if len(row) < 10:
                continue
            code = str(row[4]).strip().zfill(6)
            ex = str(row[7]).strip()
            try:
                w = float(row[9])
            except (TypeError, ValueError):
                continue
            if w > 0:
                cons.append((code, "sh" if "上海" in ex else "sz", w))
        top25 = sorted(cons, key=lambda x: x[2], reverse=True)[:25]

        # 一次腾讯行情拿 A 股流通股本（对全流通 A+H 蓝筹与主板蓝筹均精准）
        qt_codes = ",".join(f"{p}{c}" for c, p, _ in top25)
        rq = requests.get(
            f"http://qt.gtimg.cn/q={qt_codes}",
            headers=DEFAULT_HEADERS,
            proxies=DIRECT_PROXIES,
            timeout=timeout,
        )
        rq.raise_for_status()
        float_shares_yi: dict[str, float] = {}
        for line in rq.text.splitlines():
            if "=" not in line:
                continue
            left, right = line.split("=", 1)
            code = left[-6:]
            parts = right.strip('"; ').split("~")
            if len(parts) > 45:
                try:
                    px = float(parts[3] or 0)
                    fmv = float(parts[44] or 0)
                    if px > 0 and fmv > 0:
                        float_shares_yi[code] = fmv / px
                except ValueError:
                    continue

        implied_vals: list[float] = []
        for code, _, w in top25:
            fsh = float_shares_yi.get(code)
            if not fsh:
                continue
            hist = fetch_sina_etf_history(code, datalen=30, timeout=8.0)
            c_t0 = hist.get(w_date_dash)
            if not c_t0:
                continue
            implied_vals.append((fsh * c_t0) / (w / 100.0))

        if len(implied_vals) < 6:
            return fallback
        implied_vals.sort()
        # 剔除个别含高管锁定股的极小异常值（如 index 0），在后续 100% 靠档蓝筹簇（index 1..7）取中位数
        cluster = implied_vals[1 : min(8, len(implied_vals))]
        ffmv_yi = cluster[len(cluster) // 2]
        divisor = ffmv_yi / idx_close
        # 合理性保护（沪深 300 自由流通除数历史上在 40~80 亿/点区间）
        if not (35.0 <= divisor <= 95.0):
            return fallback
        return {
            "weight_date": w_date_raw,
            "index_close": round(idx_close, 2),
            "free_float_mv_yi": round(ffmv_yi, 1),
            "divisor_yi_per_pt": round(divisor, 4),
            "updated_at": date.today().isoformat(),
        }
    except Exception as e:
        logger.warning("自动校准沪深 300 自由流通市值除数失败，沿用缓存：%s", e)
        return fallback


# ───────────────────────── 核心汇总与状态评估 ─────────────────────────


def classify_penetration(pct: float, delta_5d_pct: float | None = None) -> tuple[str, str, str]:
    """返回 (level, status_label, hint)。"""
    if pct >= 4.5:
        level, label = "HIGH", "高位密集托底"
        base = f"接近 924 峰值（{BENCHMARK_924_PCT:.1f}%），宽基护盘筹码极重"
    elif pct >= 3.5:
        level, label = "ELEVATED", "偏高护盘区"
        base = f"处于相对高位（924 峰值的 {pct / BENCHMARK_924_PCT * 100:.0f}%），大资金托底特征明显"
    elif pct >= 2.5:
        level, label = "NORMAL", "中性常态区"
        base = f"约为 924 峰值（{BENCHMARK_924_PCT:.1f}%）的一半左右，前期护盘筹码已消化大半"
    else:
        level, label = "LOW", "低位自然区"
        base = f"处于较低水位（不足 924 峰值的半数），市场以自然资金博弈为主"

    if delta_5d_pct is not None:
        if delta_5d_pct >= 0.08:
            base += f"；近 5 日穿透率上升 {delta_5d_pct:+.2f}pct，宽基有明显净申购托底"
        elif delta_5d_pct <= -0.08:
            base += f"；近 5 日穿透率回落 {delta_5d_pct:+.2f}pct，宽基份额持续净赎回"
    return level, label, base


def _load_cache(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"calibration": {}, "szse_shares_by_date": {}, "daily": {}}


def _save_cache(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as e:
        logger.warning("保存 ETF 穿透率缓存失败：%s", e)


def _compute_day_record(
    day: str,
    sse_shares: dict[str, float],
    szse_shares: dict[str, float],
    szse_exact: bool,
    etf_prices: dict[str, dict[str, float]],
    idx_closes: dict[str, float],
    divisor_yi_per_pt: float,
) -> dict | None:
    idx_close = idx_closes.get(day)
    if not idx_close or idx_close <= 0 or not sse_shares:
        return None
    free_float_yi = idx_close * divisor_yi_per_pt
    if free_float_yi <= 0:
        return None

    def _etf_price(code: str) -> float:
        p_map = etf_prices.get(code) or {}
        if day in p_map and p_map[day] > 0:
            return p_map[day]
        # 若该小 ETF 缺该日价，用最近一日价按沪深 300 点位等比折算
        if p_map:
            nearest_day = min(p_map.keys(), key=lambda d: abs((date.fromisoformat(d) - date.fromisoformat(day)).days))
            ref_idx = idx_closes.get(nearest_day)
            if ref_idx and ref_idx > 0:
                return p_map[nearest_day] * (idx_close / ref_idx)
            return p_map[nearest_day]
        return 0.0

    sse_aum_yi = 0.0
    szse_aum_yi = 0.0
    top4_aum_yi = 0.0
    counted = 0
    for code, sh_wan in sse_shares.items():
        px = _etf_price(code)
        if px <= 0:
            continue
        aum = sh_wan * px / 1e4  # 万份 * 元 = 万元 -> /1e4 = 亿元
        sse_aum_yi += aum
        counted += 1
        if code in TOP4_CODES:
            top4_aum_yi += aum

    for code, sh_wan in szse_shares.items():
        px = _etf_price(code)
        if px <= 0:
            continue
        aum = sh_wan * px / 1e4
        szse_aum_yi += aum
        counted += 1
        if code in TOP4_CODES:
            top4_aum_yi += aum

    total_aum_yi = sse_aum_yi + szse_aum_yi
    if total_aum_yi <= 0:
        return None
    penetration_pct = total_aum_yi / free_float_yi * 100.0
    return {
        "date": day,
        "penetration_pct": round(penetration_pct, 2),
        "etf_total_aum_yi": round(total_aum_yi, 2),
        "sse_aum_yi": round(sse_aum_yi, 2),
        "szse_aum_yi": round(szse_aum_yi, 2),
        "top4_aum_yi": round(top4_aum_yi, 2),
        "index_close": round(idx_close, 2),
        "index_free_float_yi": round(free_float_yi, 1),
        "etf_count": counted,
        "szse_exact": szse_exact,
    }


def _build_summary(daily_map: dict[str, dict], as_of: str | None = None, calibration: dict | None = None) -> dict | None:
    if not daily_map:
        return None
    dates = sorted(d for d in daily_map.keys() if not as_of or d <= as_of)
    if not dates:
        dates = sorted(daily_map.keys())
    latest = daily_map[dates[-1]]
    prev = daily_map[dates[-2]] if len(dates) >= 2 else None
    prev5 = daily_map[dates[-6]] if len(dates) >= 6 else (daily_map[dates[0]] if len(dates) >= 2 else None)

    pct = float(latest["penetration_pct"])
    delta_pct = round(pct - float(prev["penetration_pct"]), 2) if prev else None
    delta_5d_pct = round(pct - float(prev5["penetration_pct"]), 2) if prev5 else None
    aum_delta_yi = round(float(latest["etf_total_aum_yi"]) - float(prev["etf_total_aum_yi"]), 1) if prev else None

    level, status, hint = classify_penetration(pct, delta_5d_pct)
    series = [
        {
            "date": d,
            "penetration_pct": daily_map[d]["penetration_pct"],
            "etf_total_aum_yi": daily_map[d]["etf_total_aum_yi"],
            "index_close": daily_map[d]["index_close"],
        }
        for d in dates[-30:]
    ]
    return {
        "trade_date": latest["date"],
        "penetration_pct": pct,
        "delta_pct": delta_pct,
        "delta_5d_pct": delta_5d_pct,
        "etf_total_aum_yi": latest["etf_total_aum_yi"],
        "aum_delta_yi": aum_delta_yi,
        "top4_aum_yi": latest["top4_aum_yi"],
        "index_close": latest["index_close"],
        "index_free_float_yi": latest["index_free_float_yi"],
        "etf_count": latest["etf_count"],
        "benchmark_924_pct": BENCHMARK_924_PCT,
        "ratio_to_924_pct": round(pct / BENCHMARK_924_PCT * 100.0, 1),
        "level": level,
        "status": status,
        "hint": hint,
        "szse_exact": bool(latest.get("szse_exact", True)),
        "calibration_date": (calibration or {}).get("weight_date", "20261130"),
        "series": series,
    }


def update_and_get_penetration(
    *,
    as_of: str | None = None,
    backfill_days: int = 20,
    cache_path: Path | None = None,
    offline: bool = False,
) -> dict | None:
    """更新并读取沪深 300 ETF 穿透率（T+1），附带近 20~30 日历史趋势曲线。

    - 若网络可用：自动拉取最新 T+1 上交所/深交所份额与中证 300 收盘点位，缺失交易日自动回补并落盘。
    - 若网络不可用或 offline=True：自动降级为本地缓存中的最新有效记录，绝不阻塞日报主流程。
    """
    path = cache_path or default_cache_path()
    cache = _load_cache(path)
    daily_map: dict[str, dict] = dict(cache.get("daily") or {})
    szse_by_date: dict[str, dict[str, float]] = dict(cache.get("szse_shares_by_date") or {})
    cal: dict = dict(cache.get("calibration") or {})

    if offline:
        return _build_summary(daily_map, as_of=as_of, calibration=cal)

    try:
        end_dt = date.fromisoformat(as_of) if as_of else date.today()
        start_dt = end_dt - timedelta(days=max(45, backfill_days * 2 + 10))

        # 1. 拉取中证 000300 官方交易日收盘点位
        idx_closes = fetch_csi300_index_closes(start_dt.isoformat(), end_dt.isoformat())
        if not idx_closes:
            return _build_summary(daily_map, as_of=as_of, calibration=cal)

        # 2. 校准自由流通市值除数（仅月末新权重发布时重算）
        cal = calibrate_free_float_divisor(cal)
        divisor = float(cal.get("divisor_yi_per_pt") or DEFAULT_DIVISOR_YI_PER_PT)

        # 3. 拉取深交所最新 T+1 份额并落盘
        szse_date, szse_latest = fetch_szse_csi300_shares()
        if szse_date and szse_latest:
            szse_by_date[szse_date] = szse_latest

        # 决定需要计算/更新的交易日列表（最近 backfill_days 个交易日内缺失的，外加最新的 T+1 日）
        all_trade_days = sorted(d for d in idx_closes.keys() if d <= end_dt.isoformat())
        target_days = all_trade_days[-backfill_days:]
        missing_days = [
            d for d in target_days
            if d not in daily_map or (szse_date and d == szse_date and not daily_map[d].get("szse_exact"))
        ]

        if missing_days:
            # 收集每个缺失日的 SSE 份额（跳过交易所尚未公布 T+1 份额的当天）
            sse_by_day: dict[str, dict[str, float]] = {}
            all_etf_codes: set[str] = set(SSE_PURE_300_CODES) | set(SZSE_PURE_300_CODES)
            for d in missing_days:
                try:
                    sh = fetch_sse_csi300_shares(d)
                except Exception as e:
                    logger.debug("上交所 %s ETF 份额暂不可用：%s", d, e)
                    continue
                if sh:
                    sse_by_day[d] = sh
                    all_etf_codes.update(sh.keys())
            for sh_map in szse_by_date.values():
                all_etf_codes.update(sh_map.keys())

            if sse_by_day:
                # 准备 ETF 收盘价：本地 TDX -> 新浪历史 -> 腾讯实时/昨收补缺
                codes_sorted = sorted(all_etf_codes)
                etf_prices = _read_tdx_etf_closes(codes_sorted, count=max(45, backfill_days + 15))
                needed_days = set(sse_by_day.keys())

                # 先用一次腾讯行情补齐最新交易日 & 昨收
                try:
                    tq = fetch_tencent_etf_quotes(codes_sorted)
                    for code, (q_dt, close, pre_close) in tq.items():
                        if q_dt and close > 0:
                            etf_prices.setdefault(code, {})[q_dt] = close
                        # 若盘中 q_dt 是今天，pre_close 即上一交易日（T+1 目标日）收盘价
                        if pre_close > 0 and all_trade_days:
                            prev_td = [x for x in all_trade_days if not q_dt or x < q_dt]
                            if prev_td and prev_td[-1] not in etf_prices.get(code, {}):
                                etf_prices.setdefault(code, {})[prev_td[-1]] = pre_close
                except Exception as e:
                    logger.debug("腾讯 ETF 行情补缺失败：%s", e)

                # 对仍缺历史收盘价的 ETF 用新浪历史 K 线补齐（仅补缺失的，通常首次回补跑一次）
                for code in codes_sorted:
                    have = set(etf_prices.get(code, {}).keys())
                    if not needed_days.issubset(have):
                        try:
                            sina_hist = fetch_sina_etf_history(code, datalen=max(35, backfill_days + 10))
                            if sina_hist:
                                etf_prices.setdefault(code, {}).update(sina_hist)
                        except Exception:
                            pass

                # 逐日计算穿透率并写入 daily_map
                for d, sse_sh in sorted(sse_by_day.items()):
                    if d in szse_by_date:
                        sz_sh, sz_exact = szse_by_date[d], True
                    elif szse_by_date:
                        nearest_sz = min(
                            szse_by_date.keys(),
                            key=lambda x: abs((date.fromisoformat(x) - date.fromisoformat(d)).days),
                        )
                        sz_sh, sz_exact = szse_by_date[nearest_sz], False
                    else:
                        sz_sh, sz_exact = {}, False
                    rec = _compute_day_record(d, sse_sh, sz_sh, sz_exact, etf_prices, idx_closes, divisor)
                    if rec:
                        daily_map[d] = rec

        cache["calibration"] = cal
        cache["szse_shares_by_date"] = szse_by_date
        cache["daily"] = daily_map
        _save_cache(path, cache)
    except Exception as e:
        logger.warning("更新沪深 300 ETF 穿透率失败，降级使用本地缓存：%s", e)

    return _build_summary(daily_map, as_of=as_of, calibration=cal)
