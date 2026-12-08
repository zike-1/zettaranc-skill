"""Prospective comparison of the existing report with its yellow-line veto disabled."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from statistics import fmean
from tempfile import NamedTemporaryFile

import numpy as np

from modules.daily_selection_report import picks_publish_error
from modules.indicators.price_patterns.base import yellow_line_series
from modules.tdx_local_client import (
    TdxLocalClient, _round_half_up, configured_root, ratio_qfq_factors, tdx_qfq_coefficients, to_symbol,
)

START = "2026-11-17"
HORIZONS = (5, 10)


def save_json(path: Path, data: dict, *, first_only: bool = False) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False)
    try:
        if first_only:
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
        else:
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def capture(reports: Path, snapshots: Path) -> tuple[list[dict], dict[str, str]]:
    """Freeze each first valid production report and keep later recalculations in the source directory."""
    rejected: dict[str, str] = {}
    for path in sorted((reports / "data").glob("????-??-??.json")):
        if path.stem < START:
            continue
        dest = snapshots / path.name
        if dest.exists():
            continue
        try:
            raw = path.read_bytes()
            report = json.loads(raw)
            if report["date"] != path.stem:
                raise ValueError("报告日期与文件名不符")
            reason = picks_publish_error(report)
            if reason:
                raise ValueError(reason)
            # 黄线在生产剔除顺序的最后。命中它的记录已经通过前面的条件。
            accepted = report["picks"]
            added = [row for row in report["dropped"] if row["reason"] == "跌破黄线"]
            rows = accepted + added
            if any(row.get("as_of", "").replace("-", "") != report["data_date"] for row in rows):
                raise ValueError("实验候选缺少信号日行情")
            if len({row["code"] for row in rows}) != len(rows):
                raise ValueError("候选代码重复")
            save_json(dest, {
                "date": report["date"], "session": int(report["data_date"]),
                "source_hash": hashlib.sha256(raw).hexdigest(),
                "engine": report["selection"]["engine"],
                "baseline": [row["code"] for row in accepted],
                "yellow_only": [row["code"] for row in added],
            }, first_only=True)
        except (OSError, TypeError, ValueError, KeyError) as exc:
            rejected[path.stem] = str(exc)
    return [json.loads(p.read_bytes()) for p in sorted(snapshots.glob("????-??-??.json"))], rejected


class Prices:
    def __init__(self, raw: dict, events: np.ndarray | None):
        self.raw = raw
        self.events = events
        self.index = {int(day): index for index, day in enumerate(raw["date"])}
        self.factors = ratio_qfq_factors(raw["date"], raw["close"], events)

    def above_yellow(self, day: int) -> bool | None:
        index = self.index.get(day)
        if index is None or index < 113:
            return None
        window = slice(index - 113, index + 1)
        a, b = tdx_qfq_coefficients(self.raw["date"][window], self.events)
        closes = _round_half_up(a * self.raw["close"][window] + b).tolist()
        return closes[-1] >= round(yellow_line_series(closes)[-1], 2)

    def return_pct(self, begin: int, end: int) -> float | None:
        i, j = self.index.get(begin), self.index.get(end)
        if i is None or j is None:
            return None
        entry = float(self.raw["open"][i] * self.factors[i])
        return round((float(self.raw["close"][j] * self.factors[j]) / entry - 1) * 100, 6) if entry > 0 else None


def reclaim_label(prices: Prices | None, calendar: list[int], pos: int | None) -> str:
    if prices is None or pos is None or not pos or prices.above_yellow(calendar[pos]) is not False:
        return "待核对线位"
    first = pos
    while first > 0 and prices.above_yellow(calendar[first - 1]) is False:
        first -= 1
    if first == 0 or prices.above_yellow(calendar[first - 1]) is not True:
        return "待核对首次跌破"
    for i in range(pos + 1, len(calendar)):
        above = prices.above_yellow(calendar[i])
        if above is None:
            return "站回状态待补行情"
        if above:
            return "2日内站回" if i - first <= 2 else "更晚站回"
    return "尚未站回"


def evaluate(records: list[dict], client: TdxLocalClient) -> tuple[list[dict], int]:
    index = client.raw_series("000001.SH")
    if index is None:
        raise ValueError("缺少本地上证指数日线，无法判断交易日")
    calendar = [int(date) for date in index["date"]]
    positions = {date: i for i, date in enumerate(calendar)}
    events = client._events() if records else {}
    by_code: dict[str, Prices | None] = {}
    rows = []
    for record in records:
        pos = positions.get(record["session"])
        for key in ("baseline", "yellow_only"):
            for code in record[key]:
                if code not in by_code:
                    raw = client.raw_series(code)
                    by_code[code] = Prices(raw, events.get(to_symbol(code))) if raw is not None else None
                prices = by_code[code]
                results = {}
                for horizon in HORIZONS:
                    matured = pos is not None and pos + horizon < len(calendar)
                    value = prices.return_pct(calendar[pos + 1], calendar[pos + horizon]) if matured and prices else None
                    status = "ok" if value is not None else ("行情缺失" if matured else "观察期未满")
                    results[str(horizon)] = {"status": status, "return_pct": value}
                rows.append({
                    "date": record["date"], "code": code, "yellow_only": key == "yellow_only",
                    "reclaim": reclaim_label(prices, calendar, pos) if key == "yellow_only" else None,
                    "returns": results,
                })
    return rows, calendar[-1]


def summarize(rows: list[dict], horizon: int) -> dict:
    key = str(horizon)
    mature = [row for row in rows if row["returns"][key]["status"] == "ok"]
    added = [row for row in mature if row["yellow_only"]]
    top = max(added, key=lambda row: row["returns"][key]["return_pct"], default=None)

    def day_means(group: list[dict]) -> dict:
        days: dict[str, list[float]] = {}
        for row in group:
            days.setdefault(row["date"], []).append(row["returns"][key]["return_pct"])
        return {day: fmean(returns) for day, returns in days.items()}

    def stats(group: list[dict], means: dict) -> dict:
        losses = sum(row["returns"][key]["return_pct"] <= -5 for row in group)
        return {
            "days": len(means), "count": len(group), "avg_pct": fmean(means.values()) if means else None,
            "loss_at_least_5_pct": losses / len(group) * 100 if group else None,
        }

    base = [row for row in mature if not row["yellow_only"]]
    a, b = day_means(base), day_means(mature)
    b_without = day_means([row for row in mature if row is not top])
    affected = sorted({row["date"] for row in added} & a.keys())
    paired = sorted(a.keys() & b.keys())

    def delta(other: dict, dates: list[str]) -> float | None:
        return fmean(other[day] - a[day] for day in dates) if dates else None

    return {
        "baseline": stats(base, a), "relaxed": stats(mature, b),
        "added_mature": len(added), "affected_days": len(affected),
        "relaxed_only_days": sorted(b.keys() - a.keys()),
        "paired_delta_pp": delta(b, paired), "affected_delta_pp": delta(b, affected),
        "affected_delta_without_best_added_pp": delta(b_without, affected),
        "best_added": {key: top[key] for key in ("date", "code")} if top else None,
        "pending": sum(row["returns"][key]["status"] == "观察期未满" for row in rows),
        "missing": sum(row["returns"][key]["status"] == "行情缺失" for row in rows),
    }


def run(reports: Path, output: Path, client: TdxLocalClient) -> dict:
    snapshots = output / "signals"
    snapshots.mkdir(parents=True, exist_ok=True)
    records, rejected = capture(reports, snapshots)
    rows, through = evaluate(records, client)
    summary = {
        "start": START, "through": through, "accepted_days": len(records), "rejected": rejected,
        "baseline_count": sum(len(x["baseline"]) for x in records),
        "yellow_only_count": sum(len(x["yellow_only"]) for x in records),
        "horizons": {str(n): summarize(rows, n) for n in HORIZONS}, "candidates": rows,
    }
    save_json(output / "summary.json", summary)
    print(f"黄线对照：封存 {len(records)} 个信号日，日期校验或数据未通过 {len(rejected)} 份")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reports", type=Path, default=Path(os.getenv("REPORT_OUT_DIR") or "reports"))
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    root = configured_root()
    if root is None:
        raise SystemExit("未配置通达信目录")
    run(args.reports, args.out or args.reports / "yellow-line-study", TdxLocalClient(root))


if __name__ == "__main__":
    main()
