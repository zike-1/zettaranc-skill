"""每日选股报告的 HTML 渲染（单文件、无外部依赖，离线可开）。

数据来自 ``daily_selection_report.collect_report``。A 股习惯：红 = 涨 / 多头 / 红砖，绿 = 跌 / 空头 / 绿砖。
"""

from __future__ import annotations

from datetime import datetime
from html import escape

WEEKDAYS = "一二三四五六日"

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--text:#1d2129;--muted:#86909c;--line:#e5e6eb;--soft:#f2f3f5;
--up:#e8384f;--up-bg:#fdecee;--down:#1aa260;--down-bg:#e6f6ee;--warn:#d97706;--warn-bg:#fff7e6;
--accent:#3b6fe0;--accent-bg:#ebf1fd;--shadow:0 1px 2px rgba(0,0,0,.04),0 2px 8px rgba(0,0,0,.04)}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#121417;--card:#1c1f24;--text:#e6e8eb;
--muted:#8a929c;--line:#2c3036;--soft:#24282e;--up:#ff5c6f;--up-bg:#3a1d22;--down:#35c47c;--down-bg:#16301f;
--warn:#f0a43a;--warn-bg:#35290f;--accent:#6c95f0;--accent-bg:#1c2740;--shadow:none}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",
"Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
.wrap{max-width:1080px;margin:0 auto;padding:24px 16px 64px}
header{display:flex;flex-wrap:wrap;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:16px}
h1{font-size:24px;margin:0;font-weight:650;letter-spacing:.5px}
.sub{color:var(--muted);font-size:13px}
nav{display:flex;gap:8px;align-items:center;font-size:13px}
nav a,nav select{color:var(--text);background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:4px 10px;text-decoration:none;font:inherit}
nav a.off{color:var(--muted);pointer-events:none;opacity:.5}
.notes{display:flex;flex-direction:column;gap:6px;margin-bottom:16px}
.note{background:var(--warn-bg);color:var(--warn);border-radius:10px;padding:8px 12px;font-size:13px}
.note.info{background:var(--accent-bg);color:var(--accent)}
section{margin-top:28px}
h2{font-size:17px;margin:0 0 4px;font-weight:650;display:flex;align-items:baseline;gap:8px}
h2 .count{font-size:13px;color:var(--muted);font-weight:400}
.lead{color:var(--muted);font-size:13px;margin:0 0 12px}
.card{background:var(--card);border-radius:14px;box-shadow:var(--shadow);border:1px solid var(--line);padding:14px 16px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.amv{display:grid;grid-template-columns:minmax(220px,1fr) 2fr;gap:20px;align-items:center}
@media (max-width:640px){.amv{grid-template-columns:1fr}}
.state{display:inline-block;font-size:28px;font-weight:700;padding:2px 16px;border-radius:12px}
.bull{color:var(--up);background:var(--up-bg)}.bear{color:var(--down);background:var(--down-bg)}
.unknown{color:var(--muted);background:var(--soft)}
.amv .meta{margin-top:8px;color:var(--muted);font-size:13px}
.amv svg{width:100%;height:84px;display:block}
.amv svg.kline{height:150px;border-radius:6px}
.up{color:var(--up)}.down{color:var(--down)}.muted{color:var(--muted)}
.stock-head{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.stock-name{font-weight:650;font-size:16px}
.code{color:var(--muted);font-size:12px;margin-left:6px;font-variant-numeric:tabular-nums}
.px{font-variant-numeric:tabular-nums;font-size:14px;white-space:nowrap}
.bricks{display:flex;align-items:center;gap:3px;margin:10px 0 8px;font-size:12px;color:var(--muted)}
.brick{width:14px;height:10px;border-radius:2px}
.brick.r{background:var(--up)}.brick.g{background:var(--down)}
.bricks span{margin-left:6px}
.rows{display:flex;flex-direction:column;gap:5px;font-size:13.5px}
.row{display:flex;gap:8px;align-items:baseline}
.row .k{color:var(--muted);flex:0 0 36px}
.tags{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
.tag{font-size:12.5px;padding:2px 9px;border-radius:999px;background:var(--soft);color:var(--text);line-height:1.6}
.tag.src{background:var(--accent-bg);color:var(--accent)}
.tag.buy{background:var(--up-bg);color:var(--up)}
.tag.sell{background:var(--down-bg);color:var(--down)}
.tag.fly{background:var(--warn-bg);color:var(--warn)}
.tag.ind{background:var(--soft);color:var(--muted)}
.blocks{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
.block{font-size:13px;padding:6px 12px;border-radius:10px;background:var(--card);border:1px solid var(--line)}
.block b{font-weight:650}.block .ok{color:var(--down)}.block .stale{color:var(--warn)}
.empty{color:var(--muted);text-align:center;padding:22px 12px;font-size:14px}
details{margin-top:12px}
summary{cursor:pointer;color:var(--muted);font-size:13px}
table{width:100%;border-collapse:collapse;font-size:13px;margin-top:8px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
th{color:var(--muted);font-weight:500}
td.num,th.num{text-align:right}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:12px}
.stat .label{color:var(--muted);font-size:12.5px}
.stat .value{font-size:22px;font-weight:650;font-variant-numeric:tabular-nums}
.stat .hint{color:var(--muted);font-size:12px}
footer{margin-top:40px;color:var(--muted);font-size:12.5px;line-height:1.8}
.scroll{overflow-x:auto}
.tip-anchor{position:relative}
.tip{display:inline-flex;align-items:center}
.tip-btn{border:0;background:transparent;color:var(--muted);font:inherit;font-size:13px;padding:0 3px;cursor:help;line-height:1}
.tip-btn:hover,.tip-btn:focus-visible{color:var(--text);outline:none}
.tip-pop{display:none;position:absolute;left:0;top:100%;z-index:20;width:min(420px,calc(100vw - 48px));
background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:10px;padding:10px 12px;
box-shadow:0 6px 20px rgba(0,0,0,.14);font-size:12.5px;font-weight:400;line-height:1.55;white-space:pre-line;text-align:left}
.tip:hover .tip-pop,.tip:focus-within .tip-pop{display:block}
"""


def _e(value) -> str:
    return escape(str(value), quote=True)


def _pct(value: float | None, digits: int = 2) -> str:
    if value is None:
        return '<span class="muted">—</span>'
    cls = "up" if value > 0 else "down" if value < 0 else "muted"
    return f'<span class="{cls}">{value:+.{digits}f}%</span>'


def _date_cn(text: str) -> str:
    """2026-11-03 / 20261103 → 11月3日 周二"""
    digits = text.replace("-", "")
    try:
        d = datetime.strptime(digits, "%Y%m%d")
    except ValueError:
        return text
    return f"{d.month}月{d.day}日 周{WEEKDAYS[d.weekday()]}"


def _ymd(text: str) -> str:
    digits = text.replace("-", "")
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}" if len(digits) == 8 else text


# ───────────────────────── 组件 ─────────────────────────


def _amv_kline(series: list[dict]) -> str:
    """活跃市值日 K 线（2026-11-05）：红涨绿跌的蜡烛，背景按当天多空状态铺浅红 / 浅绿，
    并叠加 MA10（虚线）与 0AMV 自身黄白双线（若有数据）。

    旧报告的 series 只有收盘价，退回折线（_sparkline）。
    """
    points = [p for p in series if p.get("close") and all(p.get(k) for k in ("open", "high", "low"))]
    if len(points) < 2 or len(points) < len([p for p in series if p.get("close")]):
        return _sparkline(series)
    width, height, pad_x, pad_y = 600, 150, 4, 8
    all_vals = [p["low"] for p in points] + [p["high"] for p in points]
    for key in ("ma10", "white", "yellow"):
        all_vals.extend(float(p[key]) for p in points if p.get(key))
    lo = min(all_vals)
    hi = max(all_vals)
    span = hi - lo or 1
    step = (width - pad_x * 2) / len(points)
    body = max(1.0, step * 0.62)

    def y(v: float) -> float:
        return pad_y + (hi - v) / span * (height - pad_y * 2)

    bands, candles = [], []
    for i, p in enumerate(points):
        x0 = pad_x + i * step
        cx = x0 + step / 2
        bg = {"BULL": "var(--up-bg)", "BEAR": "var(--down-bg)"}.get(p.get("state", ""), "")
        if bg:
            bands.append(f'<rect x="{x0:.1f}" y="0" width="{step + 0.3:.1f}" height="{height}" fill="{bg}"/>')
        up = p["close"] >= p["open"]
        color = "var(--up)" if up else "var(--down)"
        top, bottom = y(max(p["open"], p["close"])), y(min(p["open"], p["close"]))
        candles.append(
            f'<line x1="{cx:.1f}" y1="{y(p["high"]):.1f}" x2="{cx:.1f}" y2="{y(p["low"]):.1f}" stroke="{color}" stroke-width="1"/>'
            f'<rect x="{cx - body / 2:.1f}" y="{top:.1f}" width="{body:.1f}" height="{max(1.0, bottom - top):.1f}" fill="{color}"/>'
        )

    overlays = []
    for key, stroke, dash in (
        ("yellow", "#d97706", ""),
        ("white", "#64748b", ""),
        ("ma10", "#3b6fe0", ' stroke-dasharray="4 3"'),
    ):
        pts = [
            f"{pad_x + i * step + step / 2:.1f},{y(float(p[key])):.1f}"
            for i, p in enumerate(points)
            if p.get(key)
        ]
        if len(pts) >= 2:
            overlays.append(
                f'<polyline fill="none" stroke="{stroke}" stroke-width="1.3"{dash} points="{" ".join(pts)}"/>'
            )

    return (
        f'<svg class="kline" viewBox="0 0 {width} {height}" preserveAspectRatio="none" role="img" '
        f'aria-label="活跃市值近{len(points)}个交易日日K线，背景红色为多头区间，绿色为空头区间，叠加MA10与黄白双线">'
        + "".join(bands) + "".join(candles) + "".join(overlays) + "</svg>"
    )


def _sparkline(series: list[dict]) -> str:
    """活跃市值走势：按当天多空状态给线段上色。"""
    points = [p for p in series if p.get("close")]
    if len(points) < 2:
        return ""
    width, height, pad = 600, 84, 6
    lo = min(p["close"] for p in points)
    hi = max(p["close"] for p in points)
    span = hi - lo or 1
    step = (width - pad * 2) / (len(points) - 1)

    def xy(i: int, p: dict) -> tuple[float, float]:
        return pad + i * step, height - pad - (p["close"] - lo) / span * (height - pad * 2)

    color = {"BULL": "var(--up)", "BEAR": "var(--down)"}
    segments = []
    for i in range(1, len(points)):
        x1, y1 = xy(i - 1, points[i - 1])
        x2, y2 = xy(i, points[i])
        stroke = color.get(points[i]["state"], "var(--muted)")
        segments.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{stroke}" stroke-width="2" stroke-linecap="round"/>')
    lx, ly = xy(len(points) - 1, points[-1])
    last_color = color.get(points[-1]["state"], "var(--muted)")
    return (
        f'<svg viewBox="0 0 {width} {height}" preserveAspectRatio="none" role="img" '
        f'aria-label="活跃市值近{len(points)}天走势，红色为多头区间，绿色为空头区间">'
        + "".join(segments)
        + f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="3.5" fill="{last_color}"/></svg>'
    )


def _amv_card(amv: dict | None, behind: bool) -> str:
    if not amv:
        return '<div class="card empty">没有读到活跃市值数据（指南针 Z_SK/day.vdat）。</div>'
    label, cls = {"BULL": ("多头", "bull"), "BEAR": ("空头", "bear")}.get(amv["state"], ("未知", "unknown"))
    since = _date_cn(amv["since"]).split(" ")[0] if amv.get("since") else ""
    stale = f'<div class="note" style="margin-top:8px">活跃市值还停在 {_e(_date_cn(amv["date"]))}，指南针没更新到最新交易日</div>' if behind else ""

    gate_badges = {
        "OPEN": ('<span class="tag buy">闸门开放</span>',),
        "CAUTION": ('<span class="tag fly">谨慎多头</span>',),
        "CLOSED": ('<span class="tag sell">空头禁推</span>',),
    }
    badge = gate_badges.get(amv.get("gate_level", ""), ("",))[0]

    macd_phase = str(amv.get("macd_phase") or "")
    macd_code = str(amv.get("macd_phase_code") or "")
    macd_badge = ""
    if macd_phase and macd_code != "INSUFFICIENT":
        macd_cls = (
            "buy"
            if macd_code == "BULL_SECOND_CROSS"
            else "fly"
            if macd_code in ("JUST_ABOVE_ZERO", "ABOVE_ZERO_DEAD_CROSS")
            else "sell"
            if macd_code == "BELOW_ZERO_BEAR"
            else ""
        )
        macd_tip = _hover_tip(
            "0AMV MACD 周期与防半场开香槟说明",
            (
                "【0AMV MACD 周期】\n"
                "• 0轴上二次金叉主升：最流畅主升浪，顺势紧跟主线\n"
                "• 刚过0轴震荡：首次上穿常有反复与假突破，仓位宜克制\n"
                "• 0轴上死叉警戒：动能衰减，防主升告一段落\n"
                "• 0轴下修复/空头：水下压制，防守为主\n"
                "【防半场开香槟】上午盘中冲过 +4% 仅做观察记录，必须等 14:35 尾盘或收盘确认守稳且无长上影大幅回吐。"
            ),
        )
        macd_badge = f'<span class="tag {macd_cls}">MACD:{_e(macd_phase)}</span>{macd_tip}'

    tech_parts: list[str] = []
    if amv.get("ma10"):
        ma_tag = "站上MA10" if amv.get("above_ma10") else "MA10下方"
        dist = amv.get("dist_ma10_pct")
        tech_parts.append(f"{ma_tag}" + (f"({dist:+.1f}%)" if dist is not None else ""))
    if amv.get("line_position") and amv.get("line_position") != "数据不足":
        tech_parts.append(f"双线：{amv['line_position']}")
    if amv.get("bull_at") is not None:
        tech_parts.append(f"次日转多 ≥ +{amv['bull_at']:.2f}%")
    if amv.get("bear_at") is not None:
        tech_parts.append(f"次日转空 ≤ {amv['bear_at']:.1f}%")
    tech_line = f'<div class="meta">{" · ".join(_e(t) for t in tech_parts)}</div>' if tech_parts else ""

    warn_html = "".join(
        f'<div class="note" style="margin-top:6px">⚠ {_e(w)}</div>'
        for w in (amv.get("warnings") or [])
    )
    legend = '<div class="sub" style="margin-top:4px;text-align:right">虚蓝=MA10 · 灰=0AMV白线 · 橙=0AMV黄线</div>' if any(
        p.get("ma10") for p in (amv.get("series") or [])
    ) else ""

    return (
        '<div class="card amv"><div>'
        f'<div class="tip-anchor" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap"><div class="state {cls}">{label}</div>{badge}{macd_badge}</div>'
        f'<div class="meta">第 {amv["days_in_state"]} 天（自 {_e(since)}）· 当日 {_pct(amv["pct_chg"])}</div>'
        f'{tech_line}{warn_html}{stale}</div><div>'
        f'{_amv_kline(amv.get("series", []))}{legend}'
        "</div></div>"
    )


def _bricks(view: dict) -> str:
    if view["brick"] == "红砖翻绿":
        return '<div class="bricks"><i class="brick r"></i><i class="brick g"></i><span>红砖翻绿</span></div>'
    count = 0
    kind = ""
    if view["brick_trend"] == "RED":
        count, kind = view["red_bricks"], "r"
    elif view["brick_trend"] == "GREEN":
        digits = "".join(ch for ch in view["brick"] if ch.isdigit())
        count, kind = (int(digits) if digits else 0), "g"
    shown = "".join(f'<i class="brick {kind}"></i>' for _ in range(min(count, 6)))
    more = "…" if count > 6 else ""
    return f'<div class="bricks">{shown}{more}<span>{_e(view["brick"])}</span></div>'


def _head(view: dict, extra: str = "") -> str:
    return (
        '<div class="stock-head"><div>'
        f'<span class="stock-name">{_e(view["name"] or view["code"])}</span><span class="code">{_e(view["code"])}</span>{extra}'
        f'</div><div class="px">{view["close"]:.2f} {_pct(view["pct_chg"])}</div></div>'
    )


def _holding_card(view: dict) -> str:
    if view.get("error"):
        return f'<div class="card">{_head({**view, "close": 0, "pct_chg": None})}<div class="muted">无法分析：{_e(view["error"])}</div></div>'
    add = f'<span class="tag buy">{_e(view["add_verdict"])}</span>' if view["add_verdict"] else '<span class="muted">今日无B1，不加</span>'
    fly = f'<span class="tag fly">{_e(view["flyaway"])}</span>' if view["flyaway"] else '<span class="muted">无</span>'
    sells = "".join(f'<span class="tag sell">{_e(s)}</span>' for s in view["sells_today"])
    earlier = [s for s in view["sells"] if s not in view["sells_today"]]
    if earlier:
        sells += f'<span class="muted" style="font-size:12px">近{5}日还有 {_e("、".join(earlier))}</span>'
    sells = sells or '<span class="muted">无</span>'
    ds = view.get("dual_stop") or {}
    stop_row = ""
    if ds.get("structure_stop"):
        stop_row = (
            f'<div class="row"><span class="k">止损</span><span class="muted">'
            f'结构 {ds["structure_stop"]:.2f} · -7% {ds["hard_stop_half"]:.2f} · -9.5% {ds["hard_stop_clear"]:.2f}</span></div>'
        )
    line_row = ""
    w_px = float(view.get("white") or 0)
    y_px = float(view.get("yellow") or 0)
    if w_px > 0 or y_px > 0:
        w_txt = f"白 {w_px:g}" if w_px > 0 else "白 —"
        y_txt = f"黄 {y_px:g}" if y_px > 0 else "黄 —"
        pos_txt = f" · {view['line']}" if view.get("line") else ""
        ma240_tag = f' <span class="tag fly">⚠ {_e(view["ma240_pressure"])}</span>' if view.get("ma240_pressure") else ""
        line_row = f'<div class="row"><span class="k">双线</span><span class="muted">{_e(w_txt)} / {_e(y_txt)}{_e(pos_txt)}{ma240_tag}</span></div>'
    return (
        f'<div class="card">{_head(view)}{_bricks(view)}<div class="rows">'
        f'<div class="row"><span class="k">加仓</span><span>{add}</span></div>'
        f'<div class="row"><span class="k">放飞</span><span>{fly}</span></div>'
        f'<div class="row"><span class="k">卖出</span><span class="tags" style="margin:0">{sells}</span></div>'
        f'{line_row}'
        f'{stop_row}'
        f'<div class="row"><span class="k">BOLL</span><span class="muted">日 {_e(view["boll_day"])} · 周 {_e(view["boll_week"])}</span></div>'
        "</div></div>"
    )


def _penetration_sparkline(series: list[dict]) -> str:
    """沪深 300 ETF 穿透率近 N 日走势折线图（内联 SVG）。"""
    points = [p for p in (series or []) if p.get("penetration_pct") is not None]
    if len(points) < 2:
        return ""
    width, height, pad_x, pad_y = 320, 44, 4, 6
    vals = [float(p["penetration_pct"]) for p in points]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 0.1
    step = (width - pad_x * 2) / (len(points) - 1)

    coords = [
        (pad_x + i * step, height - pad_y - (v - lo) / span * (height - pad_y * 2))
        for i, v in enumerate(vals)
    ]
    pts_str = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    area_str = f"{coords[0][0]:.1f},{height - pad_y:.1f} {pts_str} {coords[-1][0]:.1f},{height - pad_y:.1f}"
    lx, ly = coords[-1]
    return (
        f'<svg viewBox="0 0 {width} {height}" style="width:100%;max-width:340px;height:44px;display:block" '
        f'preserveAspectRatio="none" role="img" aria-label="沪深300 ETF 穿透率近{len(points)}日走势">'
        f'<polygon points="{area_str}" fill="rgba(59,111,224,.10)"/>'
        f'<polyline fill="none" stroke="var(--accent)" stroke-width="1.8" points="{pts_str}"/>'
        f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="3" fill="var(--accent)"/>'
        "</svg>"
    )


_PENETRATION_GUIDE = (
    "【含义】全市场沪深300场内ETF合计规模 ÷ 沪深300自由流通市值（次日出数，看国家队锁仓水位）。\n"
    "• <2.5% 低位吸筹：前期筹码已吐清，多在磨底，别急盼立刻反转\n"
    "• 2.5%–3.5% 中性爬坡：托而不举、兜底防崩，缺场外合力时较磨人\n"
    "• 3.5%–4.5%+ 高位锁仓：底部坐实近临界点火区（924峰值约5.2%）\n"
    "【用法】重点看近5日方向（连升=净申购兜底，高位连降=逢高兑现降温）；搭配活跃市值转多更可靠。"
)

_THERMOMETER_GUIDE = (
    "【含义】四大300ETF当日成交额 ÷ 20日均量，判断当天国家队有没有盘中/尾盘动手干预。\n"
    "• <1.2x 常态波动：自然博弈，盘面信号最真实\n"
    "• 1.2x–1.5x 温和放量：轻度护盘或做T，先观察\n"
    "• ≥1.5x 明显干预 / ≥2.0x 重手护盘：警惕“拉权重、砸中小盘”的指数失真\n"
    "【口诀】温度计爆表+活跃市值空头=只托不举，勿追高；看能否连拉抗砸并带动场外跟进。"
)


def _hover_tip(label: str, text: str) -> str:
    return (
        f'<span class="tip">'
        f'<button type="button" class="tip-btn" aria-label="{_e(label)}">ⓘ</button>'
        f'<span role="tooltip" class="tip-pop">{_e(text)}</span>'
        f"</span>"
    )


def _thermometer_card(thermo: dict | None, penetration: dict | None = None) -> str:
    """汪汪队温度计：沪深 300 ETF 穿透率（T+1）+ 四大 300ETF 当日量能。"""
    if not thermo and not penetration:
        return ""

    parts: list[str] = []

    if penetration and penetration.get("penetration_pct") is not None:
        p_lvl = {
            "HIGH": "sell",
            "ELEVATED": "fly",
            "NORMAL": "src",
            "LOW": "buy",
        }.get(penetration.get("level", ""), "")
        pct_val = float(penetration["penetration_pct"])
        d1 = penetration.get("delta_pct")
        d5 = penetration.get("delta_5d_pct")
        d1_html = f"日 {d1:+.2f}pct" if d1 is not None else ""
        d5_html = f"5日 {d5:+.2f}pct" if d5 is not None else ""
        deltas = " · ".join(x for x in (d1_html, d5_html) if x)
        bench = float(penetration.get("benchmark_924_pct") or 5.2)
        ratio = float(penetration.get("ratio_to_924_pct") or (pct_val / bench * 100.0))
        aum = float(penetration.get("etf_total_aum_yi") or 0)
        ffmv = float(penetration.get("index_free_float_yi") or 0) / 1e4
        td = penetration.get("trade_date", "")
        spark = _penetration_sparkline(penetration.get("series") or [])
        series = penetration.get("series") or []
        span_txt = (
            f"{series[0]['date'][5:]} ({series[0]['penetration_pct']:.2f}%) → {series[-1]['date'][5:]} ({series[-1]['penetration_pct']:.2f}%)"
            if len(series) >= 2
            else ""
        )
        parts.append(
            '<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap">'
            '<div style="flex:1;min-width:240px">'
            '<div class="tip-anchor" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">'
            f'<b>沪深300 ETF 穿透率（T+1 · {_e(td)}）</b>'
            f'{_hover_tip("沪深300 ETF穿透率说明", _PENETRATION_GUIDE)}'
            f'<span style="font-size:20px;font-weight:700;font-variant-numeric:tabular-nums">{pct_val:.2f}%</span>'
            f'<span class="tag {p_lvl}">{_e(penetration.get("status", ""))}</span>'
            '</div>'
            f'<div class="sub" style="margin-top:4px">{_e(deltas)}'
            f'{" · " if deltas else ""}924峰值 {bench:.1f}%（当前占比 {ratio:.0f}%）· '
            f'全市场{int(penetration.get("etf_count") or 0)}只300ETF合计 {aum:,.0f}亿 / 自由流通 {ffmv:.2f}万亿</div>'
            f'<div class="sub" style="margin-top:4px">{_e(penetration.get("hint", ""))}</div>'
            '</div>'
            + (
                f'<div style="min-width:220px;flex:0 1 320px">{spark}'
                f'<div class="sub" style="font-size:11px;text-align:right">{_e(span_txt)}</div></div>'
                if spark
                else ""
            )
            + '</div>'
        )

    if thermo:
        level_cls = {
            "HIGH": "fly",
            "ELEVATED": "fly",
            "WARM": "src",
            "NORMAL": "",
        }.get(thermo.get("level", ""), "")
        etfs = " · ".join(
            f"{_e(e['code'])} {e['amount_yi']:.1f}亿({e['vol_ratio']:.1f}x)"
            for e in (thermo.get("etfs") or [])
        )
        divider = ' style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)"' if parts else ""
        parts.append(
            f'<div{divider}>'
            '<div class="tip-anchor" style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">'
            f'<div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap"><b>汪汪队穿透温度计（四大300ETF量能）</b>'
            f'{_hover_tip("汪汪队量能温度计说明", _THERMOMETER_GUIDE)}'
            f' <span class="tag {level_cls}">{_e(thermo.get("status", ""))}</span></div>'
            f'<div class="sub">合计 <b>{thermo.get("today_amount_yi", 0):.1f} 亿</b> · 20日均量 <b>{thermo.get("vol_ratio", 0):.2f}x</b> · 3日均 {thermo.get("vol_ratio_3d", 0):.2f}x</div>'
            '</div>'
            f'<div class="sub" style="margin-top:4px">{_e(thermo.get("hint", ""))}</div>'
            + (f'<div class="sub" style="margin-top:4px">{etfs}</div>' if etfs else "")
            + '</div>'
        )

    return f'<div class="card" style="margin-top:12px">{"".join(parts)}</div>'


def _sector_breadth_panel(breadth: dict | None) -> str:
    """Top-Down 主线板块宽度 Top 10 与今日选股板块聚类。"""
    if not breadth:
        return ""
    sectors = breadth.get("sectors") or []
    clusters = breadth.get("pick_clusters") or []
    if not sectors and not clusters:
        return ""

    cluster_html = ""
    if clusters:
        chips = []
        for c in clusters[:8]:
            br = f"宽度{c['white_above_yellow_ratio']:.0f}%" if c.get("white_above_yellow_ratio") is not None else ""
            mf = (
                f"5日{c['mf_5d_net_yi']:+.1f}亿"
                if c.get("mf_5d_net_yi") is not None
                else ""
            )
            meta = " ".join(x for x in (br, mf) if x)
            cls = "buy" if c.get("tier") == "主线板块" else "src" if c.get("tier") == "次主线/轮动" else ""
            chips.append(
                f'<div class="block"><b>{_e(c["industry_name"])}</b> {len(c["codes"])} 只'
                + (f' <span class="tag {cls}">{_e(meta)}</span>' if meta else "")
                + '</div>'
            )
        cluster_html = f'<div class="blocks" style="margin-bottom:10px">{"".join(chips)}</div>'

    table_html = ""
    if sectors:
        rows = []
        for s in sectors[:10]:
            tier = s.get("tier", "")
            tcls = "buy" if tier == "主线板块" else "src" if tier == "次主线/轮动" else ""
            mf_val = s.get("mf_5d_net_yi")
            mf_html = (
                f'<span class="{"up" if mf_val > 0 else "down" if mf_val < 0 else "muted"}">{mf_val:+.1f}亿</span>'
                if mf_val is not None
                else '<span class="muted">—</span>'
            )
            leaders = "、".join(_e(l["name"]) for l in (s.get("leaders") or [])[:2])
            rows.append(
                f'<tr><td><b>{_e(s["industry_name"])}</b> <span class="tag {tcls}">{_e(tier)}</span></td>'
                f'<td class="num">{s["white_above_yellow_ratio"]:.1f}% ({s["bull_count"]}/{s["member_count"]})</td>'
                f'<td class="num">{mf_html}</td>'
                f'<td class="num">{s.get("pick_count", 0)}</td>'
                f'<td class="muted">{leaders}</td></tr>'
            )
        table_html = (
            '<details open><summary>全市场主线板块宽度 Top 10（白线&gt;黄线且站稳黄线占比 + 5日主力资金）</summary>'
            '<div class="card scroll" style="margin-top:8px"><table><thead><tr>'
            '<th>行业 / 分层</th><th class="num">多头宽度</th><th class="num">5日主力净流入</th>'
            '<th class="num">今日选股</th><th>中军代表</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div></details>'
        )
    return cluster_html + table_html


def _pick_card(pick: dict) -> str:
    extra = ""
    ind = pick.get("industry_name") or pick.get("industry") or ""
    if ind:
        br = pick.get("sector_breadth_pct")
        br_txt = f" {br:.0f}%" if br is not None else ""
        extra += f' <span class="tag ind">{_e(ind + br_txt)}</span>'
    if pick.get("is_sector_leader"):
        extra += ' <span class="tag src">中军</span>'
    tags = []
    for reason in pick["reasons"]:
        cls = "src" if reason.endswith("选出") else "buy" if ("B1" in reason) else ""
        tags.append(f'<span class="tag {cls}">{_e(reason)}</span>')
    for flaw in (pick.get("b1_flaws") or []):
        tags.append(f'<span class="tag fly">⚠ {_e(flaw)}</span>')
    if pick.get("ma240_pressure"):
        tags.append(f'<span class="tag fly">⚠ {_e(pick["ma240_pressure"])}</span>')
    penalty = int(pick.get("b1_flaw_penalty") or 0)
    if penalty > 0:
        tags.append(f'<span class="tag sell">瑕疵扣 {penalty} 分</span>')
    mf_yi = pick.get("sector_mf_5d_yi")
    sub_parts: list[str] = []
    if pick.get("sector_tier"):
        sub_parts.append(
            f'板块：{_e(pick.get("sector_tier", ""))}'
            + (f' · 5日主力 {mf_yi:+.1f}亿' if mf_yi is not None else "")
        )
    ds = pick.get("dual_stop") or {}
    if ds.get("structure_stop"):
        sub_parts.append(f'止损：结构 {ds["structure_stop"]:.2f} / -7% {ds["hard_stop_half"]:.2f} / -9.5% {ds["hard_stop_clear"]:.2f}')
    ks = pick.get("kelly_sizing") or {}
    if ks.get("suggested_cap_pct") is not None:
        sub_parts.append(f'仓位上限：{ks["suggested_cap_pct"]:.1f}%')
    sub = "".join(f'<div class="sub" style="margin-top:6px">{part}</div>' for part in sub_parts)
    return f'<div class="card">{_head(pick, extra)}<div class="tags">{"".join(tags)}</div>{sub}</div>'


def _dividend_card(view: dict, weekly: bool = False) -> str:
    if weekly:
        w_streak = int(view.get("weekly_b1_streak") or 0)
        tag = f"连续{w_streak}周B1" if w_streak > 1 else (view.get("weekly_b1_text") or f"本周{view.get('weekly_b1_today', '周B1')}")
        w_white = float(view.get("weekly_white") or 0)
        w_yellow = float(view.get("weekly_yellow") or 0)
        line_hint = f" · 周白 {w_white:.2f} / 周黄 {w_yellow:.2f}" if w_white > 0 and w_yellow > 0 else ""
    else:
        tag = f"连续{view['b1_streak']}天B1" if view["b1_streak"] > 1 else (view["b1_text"] or f"今日{view['b1_today']}")
        line_hint = ""
    return (
        f'<div class="card">{_head(view, f" <span class=\"tag ind\">{_e(view["industry"])}</span>")}'
        f'<div class="tags"><span class="tag buy">{_e(tag)}</span><span class="tag">{_e(view["brick"])}</span></div>'
        f'<div class="sub" style="margin-top:8px">BOLL 日 {_e(view["boll_day"])} · 周 {_e(view["boll_week"])}{_e(line_hint)}</div></div>'
    )


def _section(title: str, count: str, lead: str, body: str, anchor: str) -> str:
    count_html = f'<span class="count">{_e(count)}</span>' if count else ""
    lead_html = f'<p class="lead">{lead}</p>' if lead else ""
    return f'<section id="{anchor}"><h2>{_e(title)}{count_html}</h2>{lead_html}{body}</section>'


def _notes(report: dict) -> str:
    notes: list[tuple[str, str]] = []
    behind = report.get("behind_days")
    if behind:
        notes.append(("", f"行情数据最新到 {_ymd(report['data_date'])}，比最近工作日晚 {behind} 个工作日。"))
    overlay = report.get("overlay", {})
    if overlay.get("applied"):
        by_source = "、".join(f"{k} {v} 只" for k, v in (overlay.get("sources") or {}).items())
        notes.append(("info", f"本地通达信还没有 {_ymd(overlay['trade_date'])} 的数据，已用实时行情补齐 {overlay['applied']} 只"
                      + (f"（{_e(by_source)}）" if by_source else "") + "。"))
    if overlay.get("error"):
        notes.append(("", f"实时行情补齐失败：{_e(overlay['error'])}"))
    skipped = overlay.get("skipped") or []
    if skipped:
        sample = "、".join(f"{s['code']}（{s['reason']}）" for s in skipped[:5])
        notes.append(("", f"{len(skipped)} 只没补上当天：{_e(sample)}{'…' if len(skipped) > 5 else ''}"))
    refresh = report.get("amv_refresh")
    if refresh and refresh.get("error"):
        notes.append(("", f"自动更新活跃市值没成功：{_e(refresh['error'])}"))
    dates = report.get("stock_dates") or []
    if len(dates) == 2 and dates[0] != dates[1]:
        notes.append(("", f"各股数据日期不一致：{_ymd(dates[0])} ~ {_ymd(dates[1])}（停牌或未补齐）。"))
    if not notes:
        return ""
    return '<div class="notes">' + "".join(f'<div class="note {cls}">{text}</div>' for cls, text in notes) + "</div>"


def _nav(current: str, days: list[str]) -> str:
    idx = days.index(current) if current in days else len(days) - 1
    prev_day = days[idx - 1] if idx > 0 else ""
    next_day = days[idx + 1] if idx + 1 < len(days) else ""
    options = "".join(
        f'<option value="{_e(d)}.html"{" selected" if d == current else ""}>{_e(d)}</option>' for d in reversed(days)
    )
    return (
        "<nav>"
        f'<a class="{"" if prev_day else "off"}" href="{_e(prev_day)}.html">‹ 前一天</a>'
        f'<select onchange="location.href=this.value" aria-label="选择日期">{options}</select>'
        f'<a class="{"" if next_day else "off"}" href="{_e(next_day)}.html">后一天 ›</a>'
        "</nav>"
    )


def _block_chip(b: dict) -> str:
    """一个选股公式：本地结果只数 + 与通达信一键选股的对照。"""
    if not b.get("known", True):
        return f'<div class="block"><b>{_e(b["name"])}</b> <span class="stale">通达信没开，且本地没有移植这个公式</span></div>'
    tdx = b.get("tdx") or {}
    if tdx.get("missing"):
        compare = '<span class="muted">通达信里没有这个板块</span>'
    elif not tdx.get("fresh"):
        compare = f'<span class="muted">通达信结果是 {_e(tdx.get("updated_at", "")[5:] or "?")} 的，不对照</span>'
    else:
        only_local, only_tdx = tdx.get("only_local", []), tdx.get("only_tdx", [])
        if not only_local and not only_tdx:
            compare = f'<span class="ok">与通达信一致（{tdx["count"]} 只）</span>'
        else:
            parts = []
            if only_local:
                parts.append(f"本地多 {_e('、'.join(only_local))}")
            if only_tdx:
                parts.append(f"通达信多 {_e('、'.join(only_tdx))}")
            compare = f'<span class="stale">与通达信不同：{"；".join(parts)}</span>'
    return f'<div class="block"><b>{_e(b["name"])}</b> {b["count"]} 只 · {compare}</div>'


def _sync_text(sync: dict | None) -> str:
    if not sync:
        return ""
    if not sync.get("ok"):
        return f'<span style="color:var(--warn)">没有交给工作台：{_e(sync.get("error", ""))}</span>'
    if sync.get("gated"):
        reason = sync.get("gate_reason") or "活跃市值空头区间，硬闸门已拦截推送"
        return f'<span style="color:var(--warn)">🔒 {_e(reason)}（下方候选仅供复盘观察）。</span>'
    return f"名单已交给工作台，一分钟内同步到「{_e(sync['group'])}」分组。"


def _follow_up(follow: dict) -> str:
    entries = follow.get("entries", [])
    if not entries:
        return '<div class="card empty">从今天开始记录入选的票，5 个交易日后出现第一批结果。</div>'
    stats = []
    for n, s in sorted(follow.get("summary", {}).items(), key=lambda kv: int(kv[0])):
        stats.append(
            f'<div class="card stat"><div class="label">入选后 {n} 个交易日</div>'
            f'<div class="value">{_pct(s["avg"])}</div>'
            f'<div class="hint">{s["count"]} 只 · 胜率 {s["win_rate"]:.0f}% · 相对上证 {s["avg_excess"]:+.2f}%</div></div>'
        )
    stats_html = f'<div class="stats">{"".join(stats)}</div>' if stats else ""
    rows = []
    for e in entries[:60]:
        rows.append(
            f"<tr><td>{_e(_ymd(e['date']))}</td><td>{_e(e['name'])} <span class=\"code\">{_e(e['code'])}</span></td>"
            f"<td>{_e('、'.join(e['sources']))}</td>"
            + "".join(f'<td class="num">{_pct(e["returns"].get(n))}</td>' for n in ("5", "10"))
            + f'<td class="num">{_pct(e["bench"].get("5"))}</td></tr>'
        )
    table = (
        '<div class="card scroll"><table><thead><tr><th>入选日</th><th>股票</th><th>来源</th>'
        '<th class="num">5日</th><th class="num">10日</th><th class="num">上证5日</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div>'
    )
    return stats_html + table


# ───────────────────────── 页面 ─────────────────────────


def render_report(report: dict, days: list[str]) -> str:
    date_text = report["date"]
    holdings = report.get("holdings", [])
    holding_body = (
        f'<div class="grid">{"".join(_holding_card(v) for v in holdings)}</div>'
        if holdings else '<div class="card empty">工作台「持仓」分组是空的。</div>'
    )

    blocks_html = "".join(_block_chip(b) for b in report.get("blocks", []))
    sel = report.get("selection") or {}
    if sel.get("scanned"):
        engine = sel.get("engine") or "本地移植"
        blocks_html += (
            f'<div class="block muted">{_e(engine)}引擎扫描 {sel["scanned"]} 只，取{_e("、".join(sel.get("boards", [])))}'
            + (f'，{sel["errors"]} 只出错' if sel.get("errors") else "") + "</div>"
        )
    if sel.get("note"):
        blocks_html += f'<div class="block"><span class="stale">{_e(sel["note"])}</span></div>'
    picks = report.get("picks", [])
    dropped = report.get("dropped", [])
    pick_cards = (
        f'<div class="grid">{"".join(_pick_card(p) for p in picks)}</div>'
        if picks else '<div class="card empty">今天的选股结果过滤后没有剩下的。</div>'
    )
    dropped_html = ""
    if dropped:
        rows = "".join(
            f"<tr><td>{_e(d['name'] or d['code'])} <span class=\"code\">{_e(d['code'])}</span></td>"
            f"<td>{_e('、'.join(d['sources']))}</td><td>{_e(d['reason'])}</td></tr>"
            for d in dropped
        )
        dropped_html = (
            f'<details><summary>过滤掉 {len(dropped)} 只（点开看原因）</summary><div class="card scroll" style="margin-top:8px">'
            f'<table><thead><tr><th>股票</th><th>来源</th><th>原因</th></tr></thead><tbody>{rows}</tbody></table></div></details>'
        )
    picks_body = f'{_sector_breadth_panel(report.get("sector_breadth"))}<div class="blocks" style="margin-top:10px">{blocks_html}</div>{pick_cards}{dropped_html}'

    dividend = report.get("dividend")
    dividend_html = ""
    if dividend is not None:
        b1 = dividend["b1"]
        is_weekly = dividend.get("timeframe") == "weekly"
        filtered = dividend.get("white_above_yellow")
        if is_weekly:
            title_div = "红利组 · 周线B1"
            criteria = "当周出现周线 B1 且周白线高于周黄线"
            empty = "本周没有符合条件的红利组周线 B1。"
        else:
            title_div = "红利组 · 今日B1"
            criteria = "当天出现 B1 且白线高于黄线" if filtered else "当天出现 B1"
            empty = "当日没有符合条件的红利组 B1。" if filtered else "今天电力、银行、保险里没有 B1。"
        body = (
            f'<div class="grid">{"".join(_dividend_card(v, weekly=is_weekly) for v in b1)}</div>'
            if b1 else f'<div class="card empty">{empty}</div>'
        )
        failed = f"，{dividend['failed']} 只无法分析" if dividend.get("failed") else ""
        dividend_html = _section(
            title_div, f"{len(b1)} / {dividend['total']}",
            f"电力、银行、保险共 {dividend['total']} 只，只列{criteria}的个股{failed}。", body, "dividend",
        )

    rules = report.get("rules", {})
    overlay_date = report.get("overlay", {}).get("trade_date")
    source = "通达信本地" + (" + 实时行情补齐" if overlay_date else "")
    title = f"每日选股 {date_text}"
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(title)}</title><style>{CSS}</style></head>
<body><div class="wrap">
<header><div><h1>每日选股 · {_e(_date_cn(date_text))}</h1>
<div class="sub">行情 {_e(_ymd(report.get("data_date", "")))}（{_e(source)}）· {"补算于" if report.get("backfilled") else "生成于"} {_e(report.get("generated_at", ""))}</div></div>
{_nav(date_text, days)}</header>
{_notes(report)}
{_amv_card(report.get("amv"), report.get("amv_behind", False))}
{_thermometer_card(report.get("csi300_thermometer"), report.get("etf_penetration"))}
{_section("持仓", f"{len(holdings)} 只", "加仓只看 B1；放飞和卖出信号按技能规则。", holding_body, "holdings")}
{_section("今日选股", f"{len(picks)} 只", "用通达信选股公式扫描、再经技能过滤后剩下的；每只只写买入理由。" + _sync_text(report.get("dsh_sync")), picks_body, "picks")}
{dividend_html}
{_section("入选后表现", "", "之前每天入选的票，从入选日收盘算起的涨跌（等比复权），对比同期上证指数。", _follow_up(report.get("follow_up", {})), "follow")}
<footer>
过滤规则：{_e(rules.get("exclude", ""))}。<br>
加仓：{_e(rules.get("add", ""))}。活跃市值：{_e(rules.get("amv", ""))}。<br>
以上是 zettaranc 技能规则的机械判断，不是投资建议。
</footer>
</div></body></html>
"""


def render_index(days: list[str]) -> str:
    """index.html：自动跳到最新一天，同时列出所有日期。"""
    latest = days[-1] if days else ""
    links = "".join(f'<li><a href="{_e(d)}.html">{_e(d)} {_e(_date_cn(d).split(" ")[1])}</a></li>' for d in reversed(days))
    redirect = f'<meta http-equiv="refresh" content="0; url={_e(latest)}.html">' if latest else ""
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>每日选股</title>{redirect}<style>{CSS} li{{margin:6px 0}} a{{color:var(--accent)}}</style></head>
<body><div class="wrap"><h1>每日选股</h1><ul>{links}</ul></div></body></html>
"""
