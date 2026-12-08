"""Top-Down 板块宽度聚类、汪汪队（沪深300 ETF）穿透温度计与瑕疵 B1 识别。

所有通达信文件（tdxhy.cfg / tdxzs3.cfg / .day）均为严格只读；
资金流读取本地存档 data/em_moneyflow.sqlite（不存在或为空时自动降级，不影响主流程）。
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

#: 沪深 300 四大宽基 ETF（“汪汪队”护盘穿透监测池）
CSI300_ETFS: tuple[tuple[str, str], ...] = (
    ("510300", "华泰柏瑞沪深300ETF"),
    ("510310", "易方达沪深300ETF"),
    ("510330", "华夏沪深300ETF"),
    ("159919", "嘉实沪深300ETF"),
)

#: 板块宽度统计的最低有效成分股数量（过滤极小杂项分类）
MIN_SECTOR_MEMBERS = 5


# ───────────────────────── 通达信全市场行业映射（只读） ─────────────────────────


def parse_tdx_industry_names(tdxzs3_text: str) -> dict[str, str]:
    """解析 tdxzs3.cfg 中的通达信行业编码 → 中文名（含 5 位一级 Txxxx 与 7 位二级 Txxxxxx）。"""
    names: dict[str, str] = {}
    for line in tdxzs3_text.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 6:
            continue
        code = parts[5].strip()
        label = parts[0].strip()
        if code.startswith("T") and len(code) >= 5 and label:
            names[code] = label
    return names


def parse_full_industry_map(tdxhy_text: str, names: dict[str, str]) -> dict[str, tuple[str, str]]:
    """解析 tdxhy.cfg：返回 {6位代码: (一级行业代码 Txxxx, 一级行业名称)}。"""
    mapping: dict[str, tuple[str, str]] = {}
    for line in tdxhy_text.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 3:
            continue
        code = parts[1].strip()
        ind = parts[2].strip()
        if len(code) != 6 or not code.isdigit() or not ind.startswith("T") or len(ind) < 5:
            continue
        l1 = ind[:5]
        label = names.get(l1) or names.get(ind) or l1
        mapping[code] = (l1, label)
    return mapping


def read_tdx_industry_map(tdx_dir: Path) -> dict[str, tuple[str, str]]:
    """只读读取通达信全市场股票的一级行业归属。文件缺失时返回空字典。"""
    hq_cache = tdx_dir / "T0002" / "hq_cache"
    try:
        zs3 = (hq_cache / "tdxzs3.cfg").read_bytes().decode("gbk", "replace")
        hy = (hq_cache / "tdxhy.cfg").read_bytes().decode("gbk", "replace")
    except OSError:
        return {}
    return parse_full_industry_map(hy, parse_tdx_industry_names(zs3))


# ───────────────────────── 东财 L2 主力资金 5 日聚合 ─────────────────────────


def query_recent_moneyflow(
    codes: list[str] | None = None,
    *,
    days: int = 5,
    as_of: str = "",
    db_path: Path | None = None,
) -> dict[str, float]:
    """从 data/em_moneyflow.sqlite 汇总个股近 N 个交易日的主力净流入（单位：元）。"""
    from modules import em_moneyflow

    path = db_path or em_moneyflow.db_path()
    if not path.is_file():
        return {}
    as_of_int = int(as_of.replace("-", "")) if as_of and as_of.replace("-", "").isdigit() else None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        try:
            conn = sqlite3.connect(path)
        except sqlite3.Error as e:
            logger.warning("打开资金流数据库失败：%s", e)
            return {}
    try:
        if as_of_int is not None:
            date_rows = conn.execute(
                "SELECT DISTINCT trade_date FROM em_moneyflow WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
                (as_of_int, days),
            ).fetchall()
        else:
            date_rows = conn.execute(
                "SELECT DISTINCT trade_date FROM em_moneyflow ORDER BY trade_date DESC LIMIT ?",
                (days,),
            ).fetchall()
        if not date_rows:
            return {}
        min_date = date_rows[-1][0]
        max_date = date_rows[0][0]
        if codes:
            clean = [c.split(".")[0] for c in codes if c]
            if not clean:
                return {}
            placeholders = ",".join("?" for _ in clean)
            rows = conn.execute(
                f"SELECT code, SUM(main_net) FROM em_moneyflow "
                f"WHERE trade_date BETWEEN ? AND ? AND code IN ({placeholders}) GROUP BY code",
                [min_date, max_date, *clean],
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT code, SUM(main_net) FROM em_moneyflow "
                "WHERE trade_date BETWEEN ? AND ? GROUP BY code",
                (min_date, max_date),
            ).fetchall()
        return {str(c): float(v or 0.0) for c, v in rows}
    except sqlite3.Error as e:
        logger.warning("查询资金流聚合失败：%s", e)
        return {}
    finally:
        conn.close()


# ───────────────────────── 全市场板块多头宽度与中军聚类 ─────────────────────────


def _fast_dual_line_bull(closes: np.ndarray) -> bool:
    """用最后至少 114 根收盘价快速判断：白线 > 黄线 且 收盘 >= 黄线。"""
    n = len(closes)
    if n < 114:
        return False
    c = closes.astype(np.float64, copy=False)
    # EMA(EMA(C, 10), 10)
    alpha = 2.0 / 11.0
    one_minus = 9.0 / 11.0
    e1 = np.empty(n, dtype=np.float64)
    e1[0] = c[0]
    for i in range(1, n):
        e1[i] = alpha * c[i] + one_minus * e1[i - 1]
    w = e1[0]
    for i in range(1, n):
        w = alpha * e1[i] + one_minus * w
    ma14 = float(np.mean(c[-14:]))
    ma28 = float(np.mean(c[-28:]))
    ma57 = float(np.mean(c[-57:]))
    ma114 = float(np.mean(c[-114:]))
    yellow = (ma14 + ma28 + ma57 + ma114) / 4.0
    last_c = float(c[-1])
    return bool(yellow > 0 and w > yellow and last_c >= yellow)


def classify_sector_tier(breadth_pct: float, mf_5d_yi: float | None) -> str:
    """按白线>黄线宽度与 5 日主力资金净流入对板块分层。"""
    if breadth_pct >= 65.0 or (breadth_pct >= 55.0 and (mf_5d_yi is None or mf_5d_yi > 0)):
        return "主线板块"
    if breadth_pct >= 40.0:
        return "次主线/轮动"
    return "弱势/冷门"


def compute_sector_breadth(
    tdx_dir: Path,
    *,
    as_of: str = "",
    pick_codes: list[str] | None = None,
    mf_db: Path | None = None,
    top_n: int = 12,
) -> dict:
    """统计通达信全市场一级行业的多头宽度（白>黄且收≥黄占比）、5 日主力资金与中军代表股。"""
    from modules.tdx_local_client import TdxLocalClient, tdx_qfq_coefficients, to_symbol

    ind_map = read_tdx_industry_map(tdx_dir)
    if not ind_map:
        return {"sectors": [], "by_industry": {}, "stock_industry": {}, "as_of": as_of}

    client = TdxLocalClient(tdx_dir)
    stock_list = client.get_stock_list()
    name_map = {s["ts_code"].split(".")[0]: s.get("name", "") for s in stock_list}
    active_stocks = [s for s in stock_list if not s.get("is_st") and s["ts_code"].split(".")[0] in ind_map]

    mf_5d = query_recent_moneyflow(days=5, as_of=as_of, db_path=mf_db)
    pick_set = {c.split(".")[0] for c in (pick_codes or [])}
    as_of_int = int(as_of.replace("-", "")) if as_of and as_of.replace("-", "").isdigit() else None

    buckets: dict[str, dict] = {}
    stock_amount: dict[str, float] = {}

    events_map = client._events()
    for s in active_stocks:
        code = s["ts_code"].split(".")[0]
        ind_code, ind_name = ind_map[code]
        series = client.raw_series(code)
        if series is None or len(series["date"]) < 114:
            continue
        dates = series["date"]
        closes = series["close"]
        amounts = series["amount_yuan"]
        if as_of_int is not None:
            mask = dates <= as_of_int
            if int(np.sum(mask)) < 114:
                continue
            dates = dates[mask]
            closes = closes[mask]
            amounts = amounts[mask]
        tail_dates = dates[-160:]
        tail_closes = closes[-160:]
        sym = to_symbol(code)
        ev = events_map.get(sym)
        if ev is not None and len(ev) > 0:
            a, b = tdx_qfq_coefficients(tail_dates, ev)
            qfq_closes = tail_closes * a + b
        else:
            qfq_closes = tail_closes
        is_bull = _fast_dual_line_bull(qfq_closes)
        avg_amt_5d = float(np.mean(amounts[-5:])) / 1e8 if len(amounts) >= 5 else float(amounts[-1]) / 1e8
        stock_amount[code] = avg_amt_5d

        bucket = buckets.setdefault(
            ind_code,
            {
                "industry_code": ind_code,
                "industry_name": ind_name,
                "member_count": 0,
                "bull_count": 0,
                "pick_count": 0,
                "mf_5d_yuan": 0.0,
                "mf_covered": 0,
                "members": [],
            },
        )
        bucket["member_count"] += 1
        if is_bull:
            bucket["bull_count"] += 1
        if code in pick_set:
            bucket["pick_count"] += 1
        mf_val = mf_5d.get(code)
        if mf_val is not None:
            bucket["mf_5d_yuan"] += mf_val
            bucket["mf_covered"] += 1
        bucket["members"].append((code, name_map.get(code, code), is_bull, avg_amt_5d, mf_val or 0.0))

    by_industry: dict[str, dict] = {}
    sectors: list[dict] = []
    leader_codes: set[str] = set()
    for ind_code, b in buckets.items():
        if b["member_count"] < MIN_SECTOR_MEMBERS:
            continue
        breadth_pct = round(b["bull_count"] / b["member_count"] * 100.0, 1)
        mf_5d_yi = round(b["mf_5d_yuan"] / 1e8, 2) if b["mf_covered"] > 0 else None
        tier = classify_sector_tier(breadth_pct, mf_5d_yi)
        # 按 5 日均成交额挑出前 20%（至少前 2 只）作为板块中军
        members_sorted = sorted(b["members"], key=lambda m: (m[2], m[3]), reverse=True)
        leader_cutoff = max(2, len(members_sorted) // 5)
        for m in members_sorted[:leader_cutoff]:
            leader_codes.add(m[0])
        leaders = [
            {"code": m[0], "name": m[1], "avg_amt_5d_yi": round(m[3], 2)}
            for m in members_sorted[:3]
        ]
        summary = {
            "industry_code": ind_code,
            "industry_name": b["industry_name"],
            "member_count": b["member_count"],
            "bull_count": b["bull_count"],
            "white_above_yellow_ratio": breadth_pct,
            "mf_5d_net_yi": mf_5d_yi,
            "pick_count": b["pick_count"],
            "tier": tier,
            "leaders": leaders,
        }
        by_industry[ind_code] = summary
        sectors.append(summary)

    sectors.sort(
        key=lambda s: (
            s["white_above_yellow_ratio"],
            s["mf_5d_net_yi"] if s["mf_5d_net_yi"] is not None else -1e9,
            s["pick_count"],
        ),
        reverse=True,
    )
    return {
        "as_of": as_of,
        "total_sectors": len(sectors),
        "sectors": sectors[:top_n],
        "by_industry": by_industry,
        "stock_industry": {c: {"industry_code": ic, "industry_name": iname} for c, (ic, iname) in ind_map.items()},
        "leader_codes": sorted(leader_codes),
    }


def enrich_picks_with_sectors(picks: list[dict], breadth_report: dict | None) -> tuple[list[dict], list[dict]]:
    """为今日选股注入行业宽度、5日资金流、中军标签，并生成按主线板块聚类的摘要列表。"""
    if not picks or not breadth_report:
        return picks, []
    stock_ind = breadth_report.get("stock_industry") or {}
    by_ind = breadth_report.get("by_industry") or {}
    leaders = set(breadth_report.get("leader_codes") or [])

    clusters_map: dict[str, dict] = {}
    enriched: list[dict] = []
    for p in picks:
        code = str(p.get("code", "")).split(".")[0]
        info = stock_ind.get(code)
        ind_code = info["industry_code"] if info else ""
        ind_name = info["industry_name"] if info else (p.get("industry") or "其他")
        sec = by_ind.get(ind_code)
        breadth_pct = sec["white_above_yellow_ratio"] if sec else None
        mf_5d_yi = sec["mf_5d_net_yi"] if sec else None
        tier = sec["tier"] if sec else "弱势/冷门"
        is_leader = code in leaders

        item = {
            **p,
            "industry_code": ind_code,
            "industry_name": ind_name,
            "sector_breadth_pct": breadth_pct,
            "sector_mf_5d_yi": mf_5d_yi,
            "sector_tier": tier,
            "is_sector_leader": is_leader,
        }
        enriched.append(item)

        c_key = ind_code or ind_name
        cl = clusters_map.setdefault(
            c_key,
            {
                "industry_code": ind_code,
                "industry_name": ind_name,
                "white_above_yellow_ratio": breadth_pct,
                "mf_5d_net_yi": mf_5d_yi,
                "tier": tier,
                "codes": [],
                "names": [],
            },
        )
        cl["codes"].append(code)
        cl["names"].append(p.get("name") or code)

    clusters = sorted(
        clusters_map.values(),
        key=lambda c: (
            len(c["codes"]),
            c["white_above_yellow_ratio"] if c["white_above_yellow_ratio"] is not None else -1.0,
            c["mf_5d_net_yi"] if c["mf_5d_net_yi"] is not None else -1e9,
        ),
        reverse=True,
    )
    return enriched, clusters


# ───────────────────────── 汪汪队（沪深 300 ETF）穿透温度计 ─────────────────────────


def evaluate_csi300_thermometer_rows(etf_rows: dict[str, list[dict]]) -> dict | None:
    """纯函数：根据四大沪深 300 ETF 日线（amount 单位：千元）计算汪汪队护盘穿透温度计。"""
    details: list[dict] = []
    today_total_yi = 0.0
    avg20_total_yi = 0.0
    avg3_total_yi = 0.0
    pct_chgs: list[float] = []
    lower_shadows: list[float] = []
    trade_date = ""

    for code, label in CSI300_ETFS:
        rows = etf_rows.get(code) or []
        if len(rows) < 5:
            continue
        last = rows[-1]
        trade_date = max(trade_date, str(last.get("trade_date") or ""))
        amounts_yi = [float(r.get("amount") or 0.0) / 100_000.0 for r in rows]
        today_yi = amounts_yi[-1]
        # 20 日均额不含今日，避免当日巨量拉高分母
        hist = amounts_yi[-21:-1] if len(amounts_yi) > 1 else amounts_yi
        avg20_yi = sum(hist) / len(hist) if hist else 0.0
        avg3_yi = sum(amounts_yi[-3:]) / min(3, len(amounts_yi))
        vol_ratio = (today_yi / avg20_yi) if avg20_yi > 0 else 0.0

        o = float(last.get("open") or 0.0)
        h = float(last.get("high") or 0.0)
        l = float(last.get("low") or 0.0)
        c = float(last.get("close") or 0.0)
        full_range = h - l
        lower_shadow = max(0.0, min(o, c) - l)
        lower_ratio = (lower_shadow / full_range) if full_range > 0 else 0.0
        pct = float(last.get("pct_chg") or 0.0)

        today_total_yi += today_yi
        avg20_total_yi += avg20_yi
        avg3_total_yi += avg3_yi
        pct_chgs.append(pct)
        lower_shadows.append(lower_ratio)
        details.append(
            {
                "code": code,
                "name": label,
                "close": round(c, 3),
                "pct_chg": round(pct, 2),
                "amount_yi": round(today_yi, 2),
                "avg20_yi": round(avg20_yi, 2),
                "vol_ratio": round(vol_ratio, 2),
            }
        )

    if not details or avg20_total_yi <= 0:
        return None

    total_ratio = today_total_yi / avg20_total_yi
    ratio_3d = avg3_total_yi / avg20_total_yi
    avg_pct = sum(pct_chgs) / len(pct_chgs)
    avg_lower_shadow = sum(lower_shadows) / len(lower_shadows)

    if total_ratio >= 2.0 and (avg_pct >= 0 or avg_lower_shadow >= 0.35):
        status = "重手护盘"
        level = "HIGH"
        hint = (
            f"四大300ETF合计成交 {today_total_yi:.1f} 亿（20日均量 {total_ratio:.2f}x），"
            "触发重手护盘特征，警惕权重护盘但中小盘承压的指数穿透失真"
        )
    elif total_ratio >= 1.5:
        status = "明显放量干预"
        level = "ELEVATED"
        hint = (
            f"四大300ETF合计成交 {today_total_yi:.1f} 亿（20日均量 {total_ratio:.2f}x），"
            "权重资金明显放量，留意大盘指数与个股体感分化"
        )
    elif total_ratio >= 1.2:
        status = "温和放量"
        level = "WARM"
        hint = f"四大300ETF合计成交 {today_total_yi:.1f} 亿（20日均量 {total_ratio:.2f}x），权重温和活跃"
    else:
        status = "常态波动"
        level = "NORMAL"
        hint = f"四大300ETF合计成交 {today_total_yi:.1f} 亿（20日均量 {total_ratio:.2f}x），无明显异常护盘穿透"

    return {
        "trade_date": trade_date,
        "status": status,
        "level": level,
        "today_amount_yi": round(today_total_yi, 2),
        "avg20_amount_yi": round(avg20_total_yi, 2),
        "vol_ratio": round(total_ratio, 2),
        "vol_ratio_3d": round(ratio_3d, 2),
        "avg_pct_chg": round(avg_pct, 2),
        "lower_shadow_ratio": round(avg_lower_shadow, 3),
        "hint": hint,
        "etfs": details,
    }


def compute_csi300_etf_thermometer(tdx_dir: Path, *, as_of: str = "") -> dict | None:
    """从本地通达信读取四大沪深 300 ETF 日线并计算汪汪队穿透温度计。"""
    from modules.tdx_local_client import TdxLocalClient, kline_snapshot

    client = TdxLocalClient(tdx_dir)
    etf_rows: dict[str, list[dict]] = {}
    with kline_snapshot(as_of):
        for code, _ in CSI300_ETFS:
            rows = client.get_kline_dicts(code, days=30, basis="display")
            if rows:
                etf_rows[code] = rows
    return evaluate_csi300_thermometer_rows(etf_rows)


# ───────────────────────── 瑕疵 B1 识别与扣分 ─────────────────────────


def detect_b1_flaws(rows: list[dict]) -> tuple[list[str], int]:
    """检测 B1 常见三类高危瑕疵形态，返回 (瑕疵标签列表, 扣分总计)。

    1. 阶梯量派发：近 6 日内出现连续 3 天放量（V[t] > V[t-1] > V[t-2]）且重心下移/连阴，扣 15 分；
    2. 高点后 3/4 阴量线：近 20 日阶段高点（距今 1~15 日）之后出现成交量 >= 20 日最大量 75% 的大阴线且未收复其开盘价，扣 15 分；
    3. 近 10 日倍量长阴未反包：近 10 日内存在成交量 >= 前日 1.9 倍（或 20 日均量 1.8 倍）的长阴线（跌幅 <= -3% 且收阴）且至今未收复其开盘价，扣 12 分。
    """
    n = len(rows)
    if n < 20:
        return [], 0

    C = np.array([float(r["close"]) for r in rows], dtype=np.float64)
    O = np.array([float(r["open"]) for r in rows], dtype=np.float64)
    H = np.array([float(r["high"]) for r in rows], dtype=np.float64)
    V = np.array([float(r["vol"]) for r in rows], dtype=np.float64)

    flaws: list[str] = []
    penalty = 0
    latest_close = float(C[-1])

    # 1) 阶梯量派发（检查最近 6 日内任意连续 3 日窗口）
    step_hit = False
    start_step = max(2, n - 6)
    for i in range(start_step, n):
        if V[i] > V[i - 1] > V[i - 2] > 0:
            bearish_days = sum(
                1
                for k in (i - 2, i - 1, i)
                if (C[k] < O[k]) or (k > 0 and C[k] < C[k - 1])
            )
            if bearish_days >= 2 and C[i] < max(O[i - 2], C[i - 2]):
                step_hit = True
                break
    if step_hit:
        flaws.append("瑕疵:阶梯量派发")
        penalty += 15

    # 2) 高点后 3/4 阴量线（近 20 日最高点后出现 >= 75% 峰值成交量的大阴线，且收盘仍未站回该阴线开盘价）
    w20_start = n - 20
    w20_H = H[w20_start:]
    w20_V = V[w20_start:]
    max_v20 = float(np.max(w20_V)) if len(w20_V) else 0.0
    peak_rel = int(np.argmax(w20_H))
    peak_abs = w20_start + peak_rel
    days_since_peak = (n - 1) - peak_abs
    if max_v20 > 0 and 1 <= days_since_peak <= 15:
        for i in range(peak_abs, n):
            prev_c = C[i - 1] if i > 0 else O[i]
            pct = (C[i] / prev_c - 1.0) * 100.0 if prev_c > 0 else 0.0
            body_drop = (O[i] - C[i]) / O[i] * 100.0 if O[i] > 0 else 0.0
            is_big_bear = (C[i] < O[i]) and (pct <= -3.0 or body_drop >= 2.5)
            if is_big_bear and V[i] >= max_v20 * 0.75 and latest_close < O[i]:
                flaws.append("瑕疵:高点后3/4阴量压制")
                penalty += 15
                break

    # 3) 近 10 日倍量长阴未反包（含真跌 >= 3% 或高开低走阴实体 >= 3%）
    avg_v20 = float(np.mean(w20_V)) if len(w20_V) else 0.0
    start_double = max(1, n - 10)
    for i in range(start_double, n):
        prev_c = C[i - 1]
        prev_v = V[i - 1]
        pct = (C[i] / prev_c - 1.0) * 100.0 if prev_c > 0 else 0.0
        body_drop = (O[i] - C[i]) / O[i] * 100.0 if O[i] > 0 else 0.0
        vol_spike = (prev_v > 0 and V[i] >= prev_v * 1.9) or (avg_v20 > 0 and V[i] >= avg_v20 * 1.8)
        if C[i] < O[i] and (pct <= -3.0 or body_drop >= 3.0) and vol_spike and latest_close < O[i]:
            flaws.append("瑕疵:近10日倍量阴未反包")
            penalty += 12
            break

    return flaws, penalty
