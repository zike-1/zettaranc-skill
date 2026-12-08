"""双硬止损线（关键K低点×0.98 + 刀哥 -7%/-9.5%）与凯利/台费单股仓位上限计算。

纯函数实现，无外部 IO 依赖，可供持股诊断、每日选股报告、Z哥诊断浮窗与 14:35 尾盘巡检统一复用。
"""

from __future__ import annotations

from typing import Sequence


def _extract_ohlcv(row: object) -> tuple[str, float, float, float, float, float]:
    """兼容 dict 与 DailyData 对象，提取 (trade_date, open, high, low, close, vol)。"""
    if isinstance(row, dict):
        return (
            str(row.get("trade_date", "")),
            float(row.get("open", 0.0)),
            float(row.get("high", 0.0)),
            float(row.get("low", 0.0)),
            float(row.get("close", 0.0)),
            float(row.get("vol", 0.0)),
        )
    return (
        str(getattr(row, "trade_date", "")),
        float(getattr(row, "open", 0.0)),
        float(getattr(row, "high", 0.0)),
        float(getattr(row, "low", 0.0)),
        float(getattr(row, "close", 0.0)),
        float(getattr(row, "vol", 0.0)),
    )


def compute_dual_stop_loss(
    rows: Sequence[object],
    *,
    entry_price: float | None = None,
    yellow_line: float = 0.0,
    lookback: int = 10,
) -> dict:
    """计算双硬止损线：

    1. 结构止损线：近 lookback 日内关键支撑 K 线（优先最近中阳/放量起涨阳线，否则取近 5 日最低点 K 线）
       最低价 × 0.98；
    2. 刀哥双硬止损线：以参考买入价（entry_price 或最新收盘）为基准，-7.0% 减半仓、-9.5% 无条件清仓；
    3. 有效主止损（primary_stop）：在结构止损与 -7% 减半线之间取较高者（保护更紧，且严格低于参考价）。
    """
    if not rows:
        return {}
    parsed = [_extract_ohlcv(r) for r in rows[-max(lookback, 20) :]]
    last_date, _, _, last_low, last_close, _ = parsed[-1]
    ref_price = float(entry_price) if entry_price and entry_price > 0 else last_close
    if ref_price <= 0:
        return {}

    window = parsed[-lookback:] if len(parsed) >= lookback else parsed
    vols = [p[5] for p in parsed]
    avg_vol = sum(vols) / len(vols) if vols else 0.0

    # 识别关键支撑 K 线：从近到远找涨幅 >= 3% 且收阳（或放量 >= 1.3x 均量的实体阳线）的起涨关键 K
    key_bar = None
    for idx in range(len(window) - 1, -1, -1):
        d, o, h, l, c, v = window[idx]
        prev_c = window[idx - 1][4] if idx > 0 else (parsed[-(len(window) + 1)][4] if len(parsed) > len(window) else o)
        pct = (c / prev_c - 1.0) * 100.0 if prev_c > 0 else 0.0
        body = (c - o) / o * 100.0 if o > 0 else 0.0
        if c > o and (pct >= 3.0 or (body >= 2.0 and avg_vol > 0 and v >= avg_vol * 1.3)):
            key_bar = (d, l, "关键阳K")
            break
    if key_bar is None:
        recent5 = window[-5:]
        min_bar = min(recent5, key=lambda x: x[3] if x[3] > 0 else float("inf"))
        key_bar = (min_bar[0], min_bar[3], "近5日低点K")

    key_date, key_low, key_kind = key_bar
    structure_stop = round(key_low * 0.98, 2) if key_low > 0 else round(last_low * 0.98, 2)
    hard_stop_half = round(ref_price * 0.93, 2)   # -7.0% 减半线
    hard_stop_clear = round(ref_price * 0.905, 2)  # -9.5% 清仓线
    yellow_stop = round(yellow_line * 0.98, 2) if yellow_line > 0 else None

    structure_pct = round((structure_stop / ref_price - 1.0) * 100.0, 2)
    # 主防守止损：在不高于 ref_price * 0.99 的前提下，取结构止损与 -7% 减半线中较近（较高）的一档
    if structure_stop < ref_price * 0.99:
        primary_stop = max(structure_stop, hard_stop_half)
        primary_source = "结构止损(关键K×0.98)" if structure_stop >= hard_stop_half else "刀哥一档硬止损(-7%)"
    else:
        primary_stop = hard_stop_half
        primary_source = "刀哥一档硬止损(-7%)"
    primary_stop_pct = round((primary_stop / ref_price - 1.0) * 100.0, 2)

    breached: list[str] = []
    if last_close <= hard_stop_clear:
        breached.append(f"触及-9.5%清仓线({hard_stop_clear:.2f})")
    elif last_close <= hard_stop_half:
        breached.append(f"触及-7%减半线({hard_stop_half:.2f})")
    if structure_stop > 0 and last_close < structure_stop:
        breached.append(f"跌破结构止损({structure_stop:.2f})")

    return {
        "as_of": last_date,
        "ref_price": round(ref_price, 2),
        "key_bar_date": key_date,
        "key_bar_kind": key_kind,
        "key_bar_low": round(key_low, 2),
        "structure_stop": structure_stop,
        "structure_stop_pct": structure_pct,
        "hard_stop_half": hard_stop_half,
        "hard_stop_clear": hard_stop_clear,
        "yellow_stop": yellow_stop,
        "primary_stop": round(primary_stop, 2),
        "primary_stop_pct": primary_stop_pct,
        "primary_source": primary_source,
        "breached": breached,
    }


def compute_kelly_position_cap(
    *,
    stop_loss_pct: float = 7.0,
    target_gain_pct: float = 15.0,
    win_rate: float = 0.52,
    table_fee_pct: float = 1.5,
    amv_gate_level: str = "OPEN",
    flaw_penalty: int = 0,
) -> dict:
    """按雾雨“凯利公式 + 台费封顶”模型计算单股仓位上限（%）。

    - 全凯利 f* = (p * b - (1 - p)) / b，实战采用半凯利（Half-Kelly）；
    - 台费模型：单笔最大可承受总资产亏损 table_fee_pct（默认 1.5%） / 止损幅度 stop_loss_pct；
    - 两者取小值，再乘以 0AMV 闸门系数（OPEN=1.0, CAUTION/WAIT=0.5, CLOSED=0.0）与瑕疵扣分折减。
    """
    p = max(0.05, min(0.95, float(win_rate)))
    # 止损幅度下限保底 3.0%，避免极窄止损导致台费倒推出不合理的满仓比例
    risk_pct = max(3.0, abs(float(stop_loss_pct)))
    reward_pct = max(3.0, abs(float(target_gain_pct)))
    odds_b = min(4.0, max(0.5, reward_pct / risk_pct))

    full_kelly = (p * odds_b - (1.0 - p)) / odds_b
    full_kelly_pct = round(max(0.0, full_kelly) * 100.0, 2)
    half_kelly_pct = round(max(0.0, full_kelly * 0.5) * 100.0, 2)

    fee = max(0.2, min(5.0, float(table_fee_pct)))
    table_fee_cap_pct = round(min(40.0, (fee / risk_pct) * 100.0), 2)

    gate = str(amv_gate_level or "WAIT").upper()
    env_map = {
        "OPEN": (1.0, 25.0),
        "CAUTION": (0.5, 15.0),
        "WAIT": (0.5, 15.0),
        "CLOSED": (0.0, 0.0),
    }
    env_mult, env_hard_cap = env_map.get(gate, (0.5, 15.0))

    # 每 15 分瑕疵扣分额外折减 25% 上限（最低保留 0.3x）
    flaw_mult = max(0.3, 1.0 - (max(0, int(flaw_penalty)) / 15.0) * 0.25)

    base_cap = min(half_kelly_pct, table_fee_cap_pct) if half_kelly_pct > 0 else 0.0
    suggested_cap_pct = round(min(env_hard_cap, base_cap * env_mult * flaw_mult), 1)

    if gate == "CLOSED":
        summary = "0AMV空头禁开新仓（上限 0%）"
    elif suggested_cap_pct <= 0:
        summary = f"期望值为负（胜率{p*100:.0f}%/赔率{odds_b:.2f}），建议观望（上限 0%）"
    else:
        summary = (
            f"建议上限 {suggested_cap_pct:.1f}%（半凯利 {half_kelly_pct:.1f}% / 台费{fee:.1f}%上限 {table_fee_cap_pct:.1f}%"
            + (f" · 闸门{env_mult:.1f}x" if env_mult < 1.0 else "")
            + (f" · 瑕疵折减{flaw_mult:.2f}x" if flaw_mult < 1.0 else "")
            + "）"
        )

    return {
        "win_rate": round(p, 4),
        "odds_b": round(odds_b, 2),
        "stop_loss_pct": round(risk_pct, 2),
        "target_gain_pct": round(reward_pct, 2),
        "full_kelly_pct": full_kelly_pct,
        "half_kelly_pct": half_kelly_pct,
        "table_fee_pct": round(fee, 2),
        "table_fee_cap_pct": table_fee_cap_pct,
        "amv_gate_level": gate,
        "env_multiplier": env_mult,
        "flaw_multiplier": round(flaw_mult, 2),
        "suggested_cap_pct": suggested_cap_pct,
        "summary": summary,
    }
