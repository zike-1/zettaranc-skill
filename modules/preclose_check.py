"""14:35 尾盘巡检模块：盘中尾盘用实时快照补当天 K 线，对持仓与自选给出可执行指令。

严格只读：不写入通达信目录、不调用任何下单/撤单交易接口。
输出四类分级动作：
1. 紧急止损/卖出（S1/S2/S3、红砖翻绿、跌破黄线、触及双硬止损线）
2. 尾盘放飞（第4块红砖、BBI上中阳/大阳）
3. 尾盘 B1 低吸/加仓机会（结合 0AMV 闸门 + 瑕疵扣分 + 凯利/台费仓位上限）
4. 正常观察
"""

from __future__ import annotations

import logging
import os
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import requests

logger = logging.getLogger(__name__)


def _read_pushplus_token() -> str:
    """从环境变量 PUSHPLUS_TOKEN、技能根目录或 DSH_HOME 下的 .pushplus_token 读取推送令牌（只读，不落日志）。"""
    env = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if env:
        return env
    candidates = [Path(__file__).resolve().parent.parent / ".pushplus_token"]
    for env_key in ("ZT_DSH_HOME", "DSH_HOME"):
        home = os.environ.get(env_key, "").strip()
        if home:
            p = Path(home) / ".pushplus_token"
            candidates.append(p)
            candidates.append(Path(home).parent / ".pushplus_token")
    for token_file in candidates:
        try:
            if token_file.is_file():
                val = token_file.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except OSError:
            pass
    return ""


def notify_pushplus(title: str, content_md: str, token: str = "") -> bool:
    """通过 PushPlus 发送手机端 Markdown 提醒（失败仅记录日志，不阻断主流程）。"""
    tok = token or _read_pushplus_token()
    if not tok:
        return False
    try:
        resp = requests.post(
            "https://www.pushplus.plus/send",
            json={"token": tok, "title": title, "content": content_md, "template": "markdown"},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        return int(data.get("code", 0)) == 200
    except (requests.RequestException, ValueError) as e:
        logger.warning("PushPlus 推送失败：%s", e)
        return False


def classify_preclose_action(view: dict, *, is_holding: bool, amv_gate_level: str) -> tuple[str, list[str]]:
    """按尾盘紧急程度把单只股票分为 SELL / FLY / BUY / WATCH，并给出触发理由列表。"""
    if view.get("error"):
        return "WATCH", [f"无法分析：{view['error']}"]

    sells_today = list(view.get("sells_today") or [])
    sells_recent = [s for s in (view.get("sells") or []) if s != "四块砖翻绿"]
    dual_stop = view.get("dual_stop") or {}
    breached = list(dual_stop.get("breached") or [])
    close = float(view.get("close") or 0.0)
    yellow = float(view.get("yellow") or 0.0)

    # 1) 持仓紧急卖出 / 止损（最高优先级）
    if is_holding:
        sell_reasons: list[str] = []
        if sells_today:
            sell_reasons.append(f"今日触发卖出信号：{','.join(sells_today)}")
        if view.get("brick_action") == "止损":
            sell_reasons.append("今日红砖翻绿（四块砖止损）")
        if yellow > 0 and close < yellow:
            sell_reasons.append(f"尾盘跌破黄线（现价 {close:.2f} < 黄线 {yellow:.2f}）")
        if breached:
            sell_reasons.extend(breached)
        if sell_reasons:
            return "SELL", sell_reasons

        # 2) 持仓放飞
        if view.get("flyaway"):
            return "FLY", [str(view["flyaway"])]

    # 3) 尾盘 B1 加仓 / 低吸机会
    if view.get("b1_today") and not sells_recent and not view.get("macd_veto"):
        buy_reasons: list[str] = [str(view.get("b1_text") or view["b1_today"])]
        if int(view.get("b1_streak") or 0) > 1:
            buy_reasons.append(f"连续{view['b1_streak']}天B1")
        if view.get("b1_flaws"):
            buy_reasons.append("⚠" + "/".join(view["b1_flaws"]))
        if amv_gate_level == "CLOSED":
            buy_reasons.append("0AMV空头闸门关闭，建议仅观察不新开仓")
            return ("BUY" if is_holding else "WATCH"), buy_reasons
        kelly = view.get("kelly_sizing") or {}
        if kelly.get("suggested_cap_pct") is not None:
            buy_reasons.append(f"单股仓位上限 {kelly['suggested_cap_pct']:.1f}%")
        return "BUY", buy_reasons

    # 4) 常规观察
    notes: list[str] = []
    if view.get("line"):
        notes.append(str(view["line"]))
    if view.get("brick"):
        notes.append(str(view["brick"]))
    if dual_stop.get("primary_stop"):
        notes.append(f"防守止损 {dual_stop['primary_stop']:.2f}({dual_stop['primary_stop_pct']:+.1f}%)")
    return "WATCH", notes


def run_preclose_check(
    codes: list[str] | None = None,
    *,
    now: datetime | None = None,
    force: bool = False,
    push: bool = False,
    watch_file: Path | None = None,
    groups_file: Path | None = None,
    tdx_dir: Path | None = None,
) -> dict:
    """执行 14:35 尾盘盘中巡检：用盘中实时行情补齐当天 K 线，对持仓和自选分级告警。"""
    from modules import daily_selection_report as dsr
    from modules.sector_breadth import compute_csi300_etf_thermometer
    from modules.tdx_local_client import clear_today_overlay

    current = now or datetime.now()
    if not force and current.weekday() >= 5:
        return {"ok": True, "skipped": True, "reason": "周末休市", "generated_at": f"{current:%Y-%m-%d %H:%M}"}
    if not force and (current.hour, current.minute) < (9, 30):
        return {"ok": True, "skipped": True, "reason": "尚未开盘", "generated_at": f"{current:%Y-%m-%d %H:%M}"}

    if watch_file is None and groups_file is None:
        watch_file, groups_file = dsr.default_watch_files()
    holdings, others = dsr.read_dsh_watchlist(watch_file, groups_file)
    holding_set = set(holdings)
    if codes:
        clean = [c.strip().split(".")[0] for c in codes if c.strip()]
        targets = list(dict.fromkeys(clean))
    else:
        targets = list(dict.fromkeys(holdings + others))

    amv = dsr.amv_summary()
    amv_gate_level = (amv or {}).get("gate_level", "WAIT")

    root = tdx_dir or dsr.default_tdx_dir()
    thermo = None
    overlay = dsr.OverlayResult()
    alerts_sell: list[dict] = []
    alerts_fly: list[dict] = []
    alerts_buy: list[dict] = []
    watches: list[dict] = []

    try:
        if targets:
            overlay = dsr.prepare_today_overlay(targets, current, min_time=(9, 30))
        if root is not None:
            thermo = compute_csi300_etf_thermometer(root)
        for code in targets:
            view_obj = dsr.analyze_view(code, amv_gate_level=amv_gate_level)
            v = asdict(view_obj)
            is_h = code in holding_set
            action, reasons = classify_preclose_action(v, is_holding=is_h, amv_gate_level=amv_gate_level)
            entry = {
                "code": code,
                "name": v.get("name") or code,
                "role": "持仓" if is_h else "自选",
                "close": v.get("close", 0.0),
                "pct_chg": v.get("pct_chg", 0.0),
                "action": action,
                "reasons": reasons,
                "dual_stop": v.get("dual_stop") or {},
                "kelly_sizing": v.get("kelly_sizing") or {},
                "b1_flaws": v.get("b1_flaws") or [],
            }
            if action == "SELL":
                alerts_sell.append(entry)
            elif action == "FLY":
                alerts_fly.append(entry)
            elif action == "BUY":
                alerts_buy.append(entry)
            else:
                watches.append(entry)
    finally:
        clear_today_overlay()

    result = {
        "ok": True,
        "skipped": False,
        "generated_at": f"{current:%Y-%m-%d %H:%M}",
        "overlay_date": overlay.trade_date,
        "overlay_applied": overlay.applied,
        "checked_count": len(targets),
        "amv": {k: v for k, v in amv.items() if k != "series"} if amv else None,
        "csi300_thermometer": thermo,
        "sell_alerts": alerts_sell,
        "fly_alerts": alerts_fly,
        "buy_opportunities": alerts_buy,
        "watch_list": watches,
        "pushed": {},
    }

    if push and (alerts_sell or alerts_fly or alerts_buy):
        md = format_preclose_markdown(result)
        title = (
            f"尾盘巡检 {current:%m-%d %H:%M}："
            f"卖{len(alerts_sell)} / 飞{len(alerts_fly)} / 买{len(alerts_buy)}"
        )
        from modules.notifier import notify_all

        pushed = notify_all(title, md)
        pushed["pushplus"] = notify_pushplus(title, md)
        result["pushed"] = pushed

    return result


def format_preclose_markdown(res: dict) -> str:
    """将尾盘巡检结果渲染为简洁可读的终端 / Markdown 简报。"""
    if res.get("skipped"):
        return f"尾盘巡检跳过：{res.get('reason', '')}（{res.get('generated_at', '')}）"
    lines = [f"### 尾盘巡检 · {res.get('generated_at', '')}（共检 {res.get('checked_count', 0)} 只，补齐实时 {res.get('overlay_applied', 0)} 只）"]
    amv = res.get("amv") or {}
    if amv:
        lines.append(
            f"- **0AMV 闸门**：`{amv.get('state', 'UNKNOWN')}`（第 {amv.get('days_in_state', 0)} 天 · {amv.get('gate_level', 'WAIT')}）· {amv.get('gate_hint', '')}"
        )
        for w in (amv.get("warnings") or []):
            lines.append(f"  - ⚠ {w}")
    thermo = res.get("csi300_thermometer")
    if thermo:
        lines.append(f"- **汪汪队温度计**：{thermo['status']}（300ETF {thermo['today_amount_yi']:.1f}亿 / {thermo['vol_ratio']:.2f}x）")

    def _fmt_group(title: str, items: list[dict]) -> None:
        if not items:
            return
        lines.append(f"\n**{title}（{len(items)} 只）**")
        for it in items:
            stop = it.get("dual_stop") or {}
            stop_txt = (
                f" | 止损 {stop['structure_stop']:.2f}(结构) / {stop['hard_stop_half']:.2f}(-7%) / {stop['hard_stop_clear']:.2f}(-9.5%)"
                if stop.get("structure_stop")
                else ""
            )
            lines.append(
                f"- [{it['role']}] **{it['name']}** `{it['code']}` {it['close']:.2f} ({it['pct_chg']:+.2f}%)："
                + "；".join(it["reasons"])
                + stop_txt
            )

    _fmt_group("🔴 尾盘止损 / 卖出警报", res.get("sell_alerts") or [])
    _fmt_group("🟠 尾盘放飞提醒", res.get("fly_alerts") or [])
    _fmt_group("🟢 尾盘 B1 加仓 / 低吸机会", res.get("buy_opportunities") or [])
    if not (res.get("sell_alerts") or res.get("fly_alerts") or res.get("buy_opportunities")):
        lines.append("\n✅ 持仓与自选均无尾盘紧急信号，按原计划持有观察即可。")
    lines.append("\n> 以上为 zettaranc 规则机械巡检结果，仅供复盘研究参考，不构成投资建议。")
    return "\n".join(lines)
