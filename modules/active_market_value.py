#!/usr/bin/env python3
"""
模块说明：活跃市值（0AMV）闸门（Backtest 专用；Simulator 不消费）。
CLI 入口：`zt sync 0amv --csv <path> --duckdb <path>` 导入；下游 `apply_active_mv_gate` 由 b1_b2 / portfolio 调用。

活跃市值（0AMV）数据加载与择时信号模块。

数据源：指南针 0AMV 活跃市值指数日线 CSV（date/open/high/low/close/volume/amount）。
规则（来自 zettaranc 体系）：
- 日环比 >= +4%   → 多头信号（增量资金进场）
- 日环比 <= -2.3% → 空头信号（资金离场）
"""

from __future__ import annotations

import bisect
import csv
import logging
import os
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Optional


@dataclass
class ActiveMarketValuePoint:
    """0AMV 活跃市值单日数据。"""

    date: str  # YYYY-MM-DD
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float
    pct_chg: float = 0.0
    cum2_pct: float = 0.0  # 两日累计涨幅（今日 close / 前2个交易日 close - 1）
    signal: str = "NEUTRAL"  # UP / DOWN / NEUTRAL


@dataclass(frozen=True)
class SignalThresholds:
    """活跃市值信号阈值：按【当日】涨跌幅判定多空。"""

    up: float = 4.0
    down: float = -2.3


SIGNAL_THRESHOLDS = SignalThresholds()


def default_path() -> Path:
    """默认 CSV 路径。优先读 DATA_DIR 环境变量，缺省时回退到包内 data/ 目录。"""
    data_dir = os.getenv("DATA_DIR")
    if data_dir:
        return Path(data_dir) / "0amv_active_market_value.csv"
    return Path(__file__).resolve().parent.parent / "data" / "0amv_active_market_value.csv"


def _finalize_points(raw_rows: list[dict]) -> list[ActiveMarketValuePoint]:
    """把原始 OHLCV 行转成 ActiveMarketValuePoint，并计算 pct/cum2/signal。"""
    points: list[ActiveMarketValuePoint] = []
    prev_close: float | None = None
    for row in raw_rows:
        close = float(row["close"])
        pct_chg = (close / prev_close - 1.0) * 100.0 if prev_close and prev_close > 0 else 0.0
        if pct_chg >= SIGNAL_THRESHOLDS.up:
            signal = "UP"
        elif pct_chg <= SIGNAL_THRESHOLDS.down:
            signal = "DOWN"
        else:
            signal = "NEUTRAL"
        points.append(
            ActiveMarketValuePoint(
                date=str(row["date"]).strip(),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=close,
                volume=float(row["volume"]),
                amount=float(row["amount"]),
                pct_chg=round(pct_chg, 4),
                signal=signal,
            )
        )
        prev_close = close

    # 两日累计涨幅：今日 close / 前 2 个交易日 close - 1
    for i, point in enumerate(points):
        if i >= 2 and points[i - 2].close > 0:
            point.cum2_pct = round((point.close / points[i - 2].close - 1.0) * 100.0, 4)
    return points


def _read_csv_rows(csv_path: Path) -> list[dict]:
    """从 CSV 读取原始行（单行解析失败时跳过并 warning,而不是整文件 abort）。"""
    raw_rows: list[dict] = []
    with csv_path.open(encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for line_no, row in enumerate(reader, start=2):  # 行号从 2 开始（标题行占 1）
            try:
                raw_rows.append(
                    {
                        "date": row["date"],
                        "open": row["open"],
                        "high": row["high"],
                        "low": row["low"],
                        "close": row["close"],
                        "volume": row["volume"],
                        "amount": row["amount"],
                    }
                )
            except KeyError as e:
                logging.getLogger(__name__).warning("0AMV CSV 第 %d 行缺字段 %s，已跳过", line_no, e)
                continue
    return raw_rows


def _read_duckdb_rows(duckdb_path: str) -> list[dict]:
    """从 DuckDB 的 active_market_value 表读取原始行。"""
    try:
        import duckdb  # noqa: PLC0415
    except ImportError as e:
        raise RuntimeError("需要安装 duckdb 包才能读取 DuckDB") from e

    con = duckdb.connect(duckdb_path, read_only=True)
    try:
        rows = con.execute(
            "SELECT CAST(date AS VARCHAR) AS date, open, high, low, close, volume, amount "
            "FROM active_market_value ORDER BY date"
        ).fetchall()
    finally:
        con.close()

    return [
        {"date": r[0], "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5], "amount": r[6]}
        for r in rows
    ]


# mtime 感知的 lru_cache:key 是 (path, mtime)，文件变更时自动失效，避免 lru_cache
# 单纯用 path 导致的"热重载后拿到旧数据"和"长跑进程内存泄漏"两个问题。
@lru_cache(maxsize=8)
def _load_csv_cached(path: str, mtime: float) -> list[ActiveMarketValuePoint]:
    """从 CSV 加载（按 (path, mtime) 缓存）。"""
    return _finalize_points(_read_csv_rows(Path(path)))


@lru_cache(maxsize=8)
def _load_duckdb_cached(duckdb_path: str, mtime: float) -> list[ActiveMarketValuePoint]:
    """从 DuckDB 的 active_market_value 表加载（按 (path, mtime) 缓存）。"""
    return _finalize_points(_read_duckdb_rows(duckdb_path))


def _safe_mtime(path: str) -> float:
    """取 path 的 mtime;文件不存在返回 0（让 cache 命中一个稳定的空 key）。"""
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return 0.0


def _build_index(points: list[ActiveMarketValuePoint]) -> dict[str, ActiveMarketValuePoint]:
    """date → point 的 O(1) 索引，替代线性扫描。"""
    return {p.date: p for p in points}


# 同样按 (path, mtime) 缓存索引;索引失效时点列表也失效（同一 mtime 触发）。
@lru_cache(maxsize=8)
def _index_csv_cached(path: str, mtime: float) -> dict[str, ActiveMarketValuePoint]:
    return _build_index(_load_csv_cached(path, mtime))


@lru_cache(maxsize=8)
def _index_duckdb_cached(duckdb_path: str, mtime: float) -> dict[str, ActiveMarketValuePoint]:
    return _build_index(_load_duckdb_cached(duckdb_path, mtime))


def _compass_points() -> list[ActiveMarketValuePoint] | None:
    """配置了指南针目录时返回活跃市值序列（文件读取已按修改时间缓存）。"""
    from .compass_vdat import read_amv_rows

    rows = read_amv_rows()
    return _finalize_points(rows) if rows else None


def clear_cache() -> None:
    """显式清空所有 0AMV 缓存（测试/CSV 热重载时调用）。"""
    _load_csv_cached.cache_clear()
    _load_duckdb_cached.cache_clear()
    _index_csv_cached.cache_clear()
    _index_duckdb_cached.cache_clear()


def _load_index_and_rows(
    path: str | None, duckdb_path: str | None
) -> tuple[list[ActiveMarketValuePoint], dict[str, ActiveMarketValuePoint]]:
    """返回 (rows, date→point 索引)。O(1) 查找用索引，需要 idx 算 cum 用 rows。

    没有显式指定数据源时优先读指南针本地文件（配置 ZHINANZHEN_DATA_DIR）。
    优先 DuckDB，失败/空时回退 CSV。两边都按 (path, mtime) 缓存，文件变更自动失效。
    """
    if not path and not duckdb_path:
        local = _compass_points()
        if local:
            return local, {p.date: p for p in local}
    if duckdb_path:
        mtime = _safe_mtime(duckdb_path)
        try:
            rows = _load_duckdb_cached(duckdb_path, mtime)
            if rows:
                return rows, _index_duckdb_cached(duckdb_path, mtime)
        except Exception:  # noqa: BLE001
            pass
    csv_path = str(path or default_path())
    mtime = _safe_mtime(csv_path)
    rows = _load_csv_cached(csv_path, mtime)
    return rows, _index_csv_cached(csv_path, mtime)


def load_active_market_value(
    path: str | None = None,
    duckdb_path: str | None = None,
) -> list[ActiveMarketValuePoint]:
    """加载 0AMV 日线数据（按 (path, mtime) 缓存，文件变更自动失效）。

    优先 DuckDB（active_market_value 表），未提供 DuckDB 或表为空时使用 CSV。

    Args:
        path: CSV 路径；None 使用项目默认路径（优先 DATA_DIR）。
        duckdb_path: DuckDB 数据库路径；提供时优先从 DuckDB 读取。

    Returns:
        按日期升序的活跃市值点列表。
    """
    if not path and not duckdb_path:
        local = _compass_points()
        if local:
            return local
    if duckdb_path:
        try:
            mtime = _safe_mtime(duckdb_path)
            rows = _load_duckdb_cached(duckdb_path, mtime)
            if rows:
                return rows
        except Exception:  # noqa: BLE001
            # DuckDB 表不存在或读取失败时回退 CSV
            pass
    csv_path = str(path or default_path())
    return _load_csv_cached(csv_path, _safe_mtime(csv_path))


def _normalize_query_date(date: str) -> str:
    """把 YYYYMMDD 转成 CSV 里的 YYYY-MM-DD。"""
    s = str(date).replace("-", "")
    if len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return str(date)


def get_active_market_value(
    date: str | None = None,
    path: str | None = None,
    duckdb_path: str | None = None,
) -> ActiveMarketValuePoint | None:
    """获取指定日期或最新一日的活跃市值数据。"""
    rows, index = _load_index_and_rows(path, duckdb_path)
    if not rows:
        return None

    if date is None:
        return rows[-1]

    target = _normalize_query_date(date)
    return index.get(target)


def get_active_market_signal(
    date: str | None = None,
    up_threshold: float = SIGNAL_THRESHOLDS.up,
    down_threshold: float = SIGNAL_THRESHOLDS.down,
    path: str | None = None,
    duckdb_path: str | None = None,
) -> str:
    """获取活跃市值择时信号：UP / DOWN / NEUTRAL；无数据返回 NEUTRAL。"""
    point = get_active_market_value(date, path, duckdb_path)
    if point is None:
        return "NEUTRAL"
    if point.pct_chg >= up_threshold:
        return "UP"
    if point.pct_chg <= down_threshold:
        return "DOWN"
    return "NEUTRAL"


@dataclass(frozen=True)
class MarketState:
    """活跃市值多空状态。"""

    date: str  # YYYY-MM-DD
    state: str  # BULL / BEAR / UNKNOWN
    pct_chg: float
    two_day_sum: float
    since: str  # 当前状态从哪天开始


def market_states(points: list[ActiveMarketValuePoint]) -> list[MarketState]:
    """按用户文档的口径逐日计算多空状态。

    - 单日变化率 >= +4%，或连续两日变化率算术相加 >= +4% → 多头
    - 单日变化率 <= -2.3% → 空头，且优先于两日多头条件
    - 其余情况延续上一状态
    """
    states: list[MarketState] = []
    state = "UNKNOWN"
    since = ""
    prev_close: float | None = None
    prev_pct: float | None = None
    for point in points:
        pct = (point.close / prev_close - 1.0) * 100.0 if prev_close else None
        two_day = pct + prev_pct if pct is not None and prev_pct is not None else None
        new_state = state
        if pct is not None:
            if pct <= SIGNAL_THRESHOLDS.down:
                new_state = "BEAR"
            elif pct >= SIGNAL_THRESHOLDS.up or (two_day is not None and two_day >= SIGNAL_THRESHOLDS.up):
                new_state = "BULL"
        if new_state != state:
            state = new_state
            since = point.date
        states.append(MarketState(point.date, state, round(pct or 0.0, 4), round(two_day or 0.0, 4), since))
        prev_close = point.close
        prev_pct = pct
    return states


def next_day_triggers(state: MarketState) -> dict[str, float | None]:
    """下一交易日单日变化率到多少会翻转状态，当前状态已是那一方时为 None。

    转多：>= ``next_day_bull_at``；转空：<= ``next_day_bear_at``。今天跌时两日条件比单日
    条件更难，门槛取单日的 +4%。
    """
    bull_at = min(SIGNAL_THRESHOLDS.up, SIGNAL_THRESHOLDS.up - state.pct_chg)
    return {
        "next_day_bull_at": None if state.state == "BULL" else round(bull_at, 4),
        "next_day_bear_at": None if state.state == "BEAR" else SIGNAL_THRESHOLDS.down,
    }


def _sma_list(values: list[float], n: int) -> list[float | None]:
    """简单移动平均 MA(x, n)，不足 n 根返回 None。"""
    out: list[float | None] = [None] * len(values)
    if n <= 0 or len(values) < n:
        return out
    running = sum(values[:n])
    out[n - 1] = running / n
    for i in range(n, len(values)):
        running += values[i] - values[i - n]
        out[i] = running / n
    return out


def _ema_list(values: list[float], n: int) -> list[float | None]:
    """通达信口径 EMA(x, n)：Y = (2*X + (N-1)*Y') / (N+1)。"""
    if not values or n <= 0:
        return []
    out: list[float | None] = []
    y = values[0]
    out.append(y)
    den = n + 1.0
    for v in values[1:]:
        y = (2.0 * v + (n - 1.0) * y) / den
        out.append(y)
    return out


def _amv_line_position(close: float, white: float | None, yellow: float | None) -> str:
    """0AMV 相对自身黄白双线的位置。"""
    if white is None or yellow is None or min(close, white, yellow) <= 0:
        return "数据不足"
    if close >= max(white, yellow):
        return "白线上方" if white >= yellow else "双线上方（白在黄下）"
    if close >= min(white, yellow):
        return "白黄之间" if white >= yellow else "白线上方、黄线下方"
    return "跌破黄线" if white >= yellow else "双线下方"


def classify_amv_macd(closes: list[float]) -> dict:
    """计算 0AMV 的标准 MACD(12,26,9) 并识别 Z 哥体系的周期阶段。

    - 0轴上二次金叉主升：DIF>0 且 DEA>0 且 DIF>=DEA，且本轮连续位于 0 轴之上以来经历过回踩死叉后再次金叉；
    - 刚过0轴震荡：DIF>0 且 DIF>=DEA，但刚上穿 0 轴尚未形成二次金叉，易震荡反复；
    - 0轴上死叉警戒：水上(DIF>0 或 DEA>0)但 DIF<DEA，警惕主升浪衰减；
    - 0轴下金叉修复：DIF<=0 且 DIF>=DEA，仍属水下修复/筑底；
    - 0轴下空头：DIF<=0 且 DIF<DEA，空头压制。
    """
    n = len(closes)
    if n < 35:
        return {
            "macd_dif": None,
            "macd_dea": None,
            "macd_hist": None,
            "macd_phase": "数据不足",
            "macd_phase_code": "INSUFFICIENT",
            "macd_hint": "活跃市值历史不足 35 日，暂不判别 MACD 阶段",
        }
    ema12 = _ema_list(closes, 12)
    ema26 = _ema_list(closes, 26)
    difs = [float(a) - float(b) for a, b in zip(ema12, ema26)]
    deas = [float(v) for v in _ema_list(difs, 9)]
    hists = [2.0 * (d - e) for d, e in zip(difs, deas)]

    dif_now = difs[-1]
    dea_now = deas[-1]
    hist_now = hists[-1]

    # 追踪最近一次 DIF 上穿 0 轴以来，水上阶段出现过几次「多头段」（首次上穿/金叉算第 1 段，死叉后再金叉算第 2 段+）
    above_zero_start = n - 1
    while above_zero_start > 0 and difs[above_zero_start - 1] > 0:
        above_zero_start -= 1
    bull_waves_above_zero = 0
    if dif_now > 0:
        in_bull = False
        for i in range(above_zero_start, n):
            if difs[i] >= deas[i]:
                if not in_bull:
                    bull_waves_above_zero += 1
                    in_bull = True
            else:
                in_bull = False

    if dif_now > 0 and dea_now > 0 and dif_now >= dea_now and bull_waves_above_zero >= 2:
        phase = "0轴上二次金叉主升"
        code = "BULL_SECOND_CROSS"
        hint = "0轴之上二次金叉（主升浪特征）：趋势流畅度最高，可顺势紧跟主线板块"
    elif dif_now > 0 and dif_now >= dea_now:
        phase = "刚过0轴震荡"
        code = "JUST_ABOVE_ZERO"
        hint = "刚上穿0轴首次多头：常有震荡反复与假突破，仓位宜克制、等二次金叉确认主升"
    elif (dif_now > 0 or dea_now > 0) and dif_now < dea_now:
        phase = "0轴上死叉警戒"
        code = "ABOVE_ZERO_DEAD_CROSS"
        hint = "0轴上方死叉/回落：警惕本轮多头主升告一段落，优先防守保利润"
    elif dif_now <= 0 and dif_now >= dea_now:
        phase = "0轴下金叉修复"
        code = "BELOW_ZERO_REBOUND"
        hint = "0轴下方金叉修复：仍属水下筑底或超跌反抽，切忌提前重仓博弈"
    else:
        phase = "0轴下空头"
        code = "BELOW_ZERO_BEAR"
        hint = "0轴下方空头水下压制：整体环境偏弱，防守控仓为主"

    return {
        "macd_dif": round(dif_now, 2),
        "macd_dea": round(dea_now, 2),
        "macd_hist": round(hist_now, 2),
        "macd_phase": phase,
        "macd_phase_code": code,
        "macd_hint": hint,
    }


def amv_series_metrics(points: list[ActiveMarketValuePoint]) -> list[dict]:
    """逐日计算 0AMV 的 MA10、自身黄白双线与上影线指标（用于 K 线叠加与闸门评估）。"""
    if not points:
        return []
    closes = [p.close for p in points]
    ma10 = _sma_list(closes, 10)
    ema10 = _ema_list(closes, 10)
    white = _ema_list([v for v in ema10 if v is not None], 10) if ema10 else [None] * len(closes)
    ma14 = _sma_list(closes, 14)
    ma28 = _sma_list(closes, 28)
    ma57 = _sma_list(closes, 57)
    ma114 = _sma_list(closes, 114)

    metrics: list[dict] = []
    for i, p in enumerate(points):
        y_parts = (ma14[i], ma28[i], ma57[i], ma114[i])
        yellow_val = sum(y_parts) / 4.0 if all(v is not None for v in y_parts) else None
        full_range = p.high - p.low
        upper_shadow = max(0.0, p.high - max(p.open, p.close))
        prev_close = points[i - 1].close if i > 0 else p.open
        shadow_ratio = (upper_shadow / full_range) if full_range > 0 else 0.0
        shadow_pct = (upper_shadow / prev_close * 100.0) if prev_close > 0 else 0.0
        shadow_warn = bool(full_range > 0 and shadow_ratio >= 0.45 and shadow_pct >= 1.5)
        metrics.append(
            {
                "date": p.date,
                "ma10": round(ma10[i], 2) if ma10[i] is not None else None,
                "white": round(white[i], 2) if white[i] is not None else None,
                "yellow": round(yellow_val, 2) if yellow_val is not None else None,
                "upper_shadow_ratio": round(shadow_ratio, 4),
                "upper_shadow_pct": round(shadow_pct, 2),
                "upper_shadow_warning": shadow_warn,
            }
        )
    return metrics


def _count_recent_fakeouts(states: list[MarketState], window: int = 20, max_bull_days: int = 3) -> int:
    """统计最近 window 个交易日内，持续不超过 max_bull_days 天即转空的短命 BULL 次数。"""
    if len(states) < 2:
        return 0
    recent = states[-window:]
    fakeouts = 0
    bull_run = 0
    for s in recent:
        if s.state == "BULL":
            bull_run += 1
        elif s.state == "BEAR":
            if 0 < bull_run <= max_bull_days:
                fakeouts += 1
            bull_run = 0
        else:
            bull_run = 0
    return fakeouts


def amv_technical_snapshot(
    points: list[ActiveMarketValuePoint],
    states: list[MarketState] | None = None,
) -> dict | None:
    """计算最新一日 0AMV 的完整择时技术快照（MA10、黄白双线、上影预警、多头天数与硬闸门等级）。"""
    if not points:
        return None
    states = states if states is not None else market_states(points)
    if not states:
        return None
    metrics = amv_series_metrics(points)
    last_point = points[-1]
    last_state = states[-1]
    last_m = metrics[-1]

    days_in_state = sum(1 for s in states if s.since == last_state.since and s.state == last_state.state)
    bull_days = days_in_state if last_state.state == "BULL" else 0

    # 本轮状态自翻转前一日收盘起的累计涨跌幅
    state_start_idx = next((i for i, s in enumerate(states) if s.date == last_state.since), 0)
    base_idx = max(0, state_start_idx - 1)
    base_close = points[base_idx].close
    state_cum_pct = round((last_point.close / base_close - 1.0) * 100.0, 2) if base_close > 0 else 0.0

    ma10 = last_m["ma10"]
    white = last_m["white"]
    yellow = last_m["yellow"]
    above_ma10 = bool(ma10 is not None and last_point.close >= ma10)
    dist_ma10_pct = round((last_point.close / ma10 - 1.0) * 100.0, 2) if ma10 and ma10 > 0 else None
    above_white = bool(white is not None and last_point.close >= white)
    above_yellow = bool(yellow is not None and last_point.close >= yellow)
    white_above_yellow = bool(white is not None and yellow is not None and white >= yellow)
    line_pos = _amv_line_position(last_point.close, white, yellow)
    shadow_warn = bool(last_m["upper_shadow_warning"])
    fakeouts_20d = _count_recent_fakeouts(states, window=20)
    macd_info = classify_amv_macd([p.close for p in points])

    prev_close = points[-2].close if len(points) >= 2 else last_point.open
    intraday_max_pct = round((last_point.high / prev_close - 1.0) * 100.0, 2) if prev_close > 0 else 0.0
    intraday_fakeout_warning = bool(
        intraday_max_pct >= 3.5 and (last_state.state != "BULL" or shadow_warn)
    )

    warnings: list[str] = []
    if intraday_fakeout_warning:
        warnings.append(
            f"防半场开香槟：盘中一度冲高 +{intraday_max_pct:.2f}% 后回吐至 {last_point.pct_chg:+.2f}%，"
            "早盘冲高未守稳，严禁追高"
        )
    if shadow_warn:
        if last_state.state == "BULL":
            warnings.append(
                f"长上影衰减预警（上影占振幅 {last_m['upper_shadow_ratio'] * 100:.0f}%，回吐 {last_m['upper_shadow_pct']:.1f}%），谨防多头转折"
            )
        else:
            warnings.append(
                f"长上影受阻预警（上影占振幅 {last_m['upper_shadow_ratio'] * 100:.0f}%，回吐 {last_m['upper_shadow_pct']:.1f}%），上方抛压仍重"
            )
    if last_state.state == "BULL" and ma10 is not None and not above_ma10:
        warnings.append(f"多头但仍处 0AMV MA10（{ma10:,.0f}）下方（{dist_ma10_pct:+.2f}%），警惕弱反抽/假多头")
    if last_state.state == "BULL" and fakeouts_20d >= 2:
        warnings.append(f"近20日已出现 {fakeouts_20d} 次短命多头假突破，控仓防反复")
    if macd_info["macd_phase_code"] == "ABOVE_ZERO_DEAD_CROSS":
        warnings.append("0AMV MACD 水上死叉警戒：主升浪动能衰减，注意逢高兑现与防守")

    if last_state.state == "BEAR":
        gate_level = "CLOSED"
        gate_hint = "空头区间硬闸门关闭：停止自动推送今日选股，仅做持仓防守与减仓"
    elif last_state.state == "BULL":
        if (ma10 is not None and not above_ma10) or shadow_warn:
            gate_level = "CAUTION"
            gate_hint = "多头但触发 MA10/上影线预警：可小仓试错，警惕假多头回踩"
        else:
            gate_level = "OPEN"
            gate_hint = f"多头第 {bull_days} 天且站稳 MA10：闸门开放，按 B1/板块主线节奏执行"
    else:
        gate_level = "WAIT"
        gate_hint = "活跃市值状态未知，观望为主"

    return {
        "close": round(last_point.close, 2),
        "ma10": ma10,
        "above_ma10": above_ma10,
        "dist_ma10_pct": dist_ma10_pct,
        "white": white,
        "yellow": yellow,
        "above_white": above_white,
        "above_yellow": above_yellow,
        "white_above_yellow": white_above_yellow,
        "line_position": line_pos,
        "upper_shadow_ratio": last_m["upper_shadow_ratio"],
        "upper_shadow_pct": last_m["upper_shadow_pct"],
        "upper_shadow_warning": shadow_warn,
        "intraday_max_pct": intraday_max_pct,
        "intraday_fakeout_warning": intraday_fakeout_warning,
        "macd_dif": macd_info["macd_dif"],
        "macd_dea": macd_info["macd_dea"],
        "macd_hist": macd_info["macd_hist"],
        "macd_phase": macd_info["macd_phase"],
        "macd_phase_code": macd_info["macd_phase_code"],
        "macd_hint": macd_info["macd_hint"],
        "days_in_state": days_in_state,
        "bull_days": bull_days,
        "state_cum_pct": state_cum_pct,
        "recent_fakeouts_20d": fakeouts_20d,
        "gate_level": gate_level,
        "gate_hint": gate_hint,
        "warnings": warnings,
        "series_metrics": metrics,
    }


def current_market_state() -> MarketState | None:
    """最新的多空状态；没有活跃市值数据时返回 None。"""
    try:
        states = market_states(load_active_market_value())
    except (OSError, ValueError) as e:
        logging.getLogger(__name__).debug("读取活跃市值失败: %s", e)
        return None
    return states[-1] if states else None


def amv_entry_filter() -> dict[str, bool] | None:
    """择时结果 {YYYYMMDD: 能否开仓}：多头区间才开仓。没有数据时返回 None。"""
    try:
        states = market_states(load_active_market_value())
    except (OSError, ValueError) as e:
        logging.getLogger(__name__).debug("读取活跃市值失败: %s", e)
        return None
    if not states:
        return None
    return {s.date.replace("-", ""): s.state == "BULL" for s in states}


def format_active_market_value(point: ActiveMarketValuePoint) -> str:
    """人类可读输出。"""
    signal_text = {
        "UP": "多头（+4% 以上）",
        "DOWN": "空头（-2.3% 以下）",
        "NEUTRAL": "中性",
    }.get(point.signal, point.signal)
    return (
        f"活跃市值(0AMV) · {point.date}\n收盘: {point.close:,.2f}\n日环比: {point.pct_chg:+.2f}%\n信号: {signal_text}"
    )


def import_0amv_csv_to_duckdb(csv_path: str, duckdb_path: str) -> int:
    """把 0AMV CSV 导入 DuckDB 的 active_market_value 表。

    Args:
        csv_path: 源 CSV 路径。
        duckdb_path: 目标 DuckDB 数据库路径。

    Returns:
        导入行数。
    """
    try:
        import duckdb  # noqa: PLC0415
    except ImportError as e:
        raise RuntimeError("需要安装 duckdb 包") from e

    points = load_active_market_value(path=csv_path)
    if not points:
        return 0

    con = duckdb.connect(duckdb_path)
    try:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS active_market_value (
                date DATE PRIMARY KEY,
                open DOUBLE,
                high DOUBLE,
                low DOUBLE,
                close DOUBLE,
                volume DOUBLE,
                amount DOUBLE,
                source VARCHAR,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        con.executemany(
            """
            INSERT INTO active_market_value
                (date, open, high, low, close, volume, amount, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, '0amv_csv', now())
            ON CONFLICT (date) DO UPDATE SET
                open = excluded.open,
                high = excluded.high,
                low = excluded.low,
                close = excluded.close,
                volume = excluded.volume,
                amount = excluded.amount,
                source = excluded.source,
                updated_at = now()
            """,
            [
                (
                    point.date,
                    point.open,
                    point.high,
                    point.low,
                    point.close,
                    point.volume,
                    point.amount,
                )
                for point in points
            ],
        )
    finally:
        con.close()
    return len(points)


# ---- 兼容层：闸门 API 的旧导入路径 ----
# 闸门判定已迁至 modules/active_market_gate。该 module 依赖本 module 的加载器，
# 若在此处直接 `from .active_market_gate import ...` 会形成循环导入，
# 因此用 PEP 562 的模块级 __getattr__ 惰性转出：
#     from modules.active_market_value import get_active_market_gate  ← 仍然可用
# 包已发布到 PyPI，旧路径必须保持可用。

_GATE_EXPORTS = frozenset(
    {
        "GateAction",
        "GateConfig",
        "GateThresholds",
        "GATE_THRESHOLDS",
        "get_active_market_gate",
        "apply_active_mv_gate",
        "evaluate",
    }
)


def __getattr__(name: str):
    if name in _GATE_EXPORTS:
        from . import active_market_gate

        return getattr(active_market_gate, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted([*globals().keys(), *_GATE_EXPORTS])


if __name__ == "__main__":
    import argparse
    import json
    import sys
    from pathlib import Path

    # 直接以脚本方式运行（python modules/active_market_value.py）时 sys.path[0]
    # 是 modules/ 目录，会遮蔽标准库 statistics（modules/statistics/）；闸门 module
    # 的包内导入也需要仓库根目录。换成仓库根目录。
    if __package__ in (None, ""):
        sys.path[0] = str(Path(__file__).resolve().parent.parent)

    from modules.active_market_gate import get_active_market_gate

    parser = argparse.ArgumentParser(description="活跃市值 0AMV")
    parser.add_argument("--date", default=None, help="日期 YYYY-MM-DD，默认最新")
    parser.add_argument("--path", default=None, help="CSV 路径")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    point = get_active_market_value(args.date, args.path)
    if point is None:
        print("未找到数据")
        raise SystemExit(1)

    gate = get_active_market_gate(args.date, path=args.path)

    if args.json:
        data = point.__dict__.copy()
        data["gate"] = gate
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        print(format_active_market_value(point))
        print(f"全局闸门: {gate}")
