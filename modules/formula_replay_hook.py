"""Adapter installed beside the existing Zettaranc report CLI."""
import json
import os
from math import isfinite
from pathlib import Path
import subprocess
import sys

from .tdx_local_client import configured_root

SCRIPT = Path("D:/AI/dsh-home/A/dsh-trading-main/scripts/formula-replay/replay.py")
DEPENDENCIES = Path("D:/AI/dsh-home/A/dsh-trading-main/outputs/dividend-b1-rqalpha/deps")


def capture_gold_amounts(data_dir, client, sources, data_date, today, now):
    """Use the same closing K line as the report, including its validated in-memory overlay."""
    if data_dir is None or now.date() != today or now.hour < 15 or data_date != today.strftime("%Y%m%d"):
        return None
    replay = data_dir.parent / "replay"
    day = today.isoformat()
    try:
        config = json.loads((replay / "gold-top1-config.json").read_text(encoding="utf-8"))
        if config["version"] != 1 or day <= config["after"]:
            return None
        study = replay / "gold-top1.json"
        if study.exists():
            prior = json.loads(study.read_text(encoding="utf-8"))
            if prior["after"] == config["after"] and len(prior["days"]) >= prior["target"] and prior["days"][-1]["date"] < day:
                return None
        amounts = {}
        for code, formulas in sources.items():
            if "金砖共振" not in formulas:
                continue
            bars = client.get_kline_dicts(code, days=1, end_date=data_date, basis="raw")
            if not bars or bars[-1]["trade_date"] != data_date:
                return None
            amount = float(bars[-1]["amount"]) * 1000
            if not isfinite(amount) or amount <= 0:
                return None
            amounts[code] = amount
        return dict(date=day, capturedAt=now.isoformat(timespec="seconds"), amounts=amounts)
    except (OSError, ValueError, TypeError, IndexError, KeyError):
        return None


def refresh_formula_replay(report_dir):
    if not (report_dir / "replay" / "formula-250.json").is_file():
        return
    root = configured_root()
    if root is None:
        print("公式历史回放：通达信目录未配置", file=sys.stderr)
        return
    env = {**os.environ, "PYTHONPATH": str(DEPENDENCIES), "PYTHONIOENCODING": "utf-8"}
    try:
        run = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(SCRIPT), "--tdx", str(root),
             "--skill", str(Path(__file__).resolve().parents[1]), "daily", str(report_dir.resolve())],
            env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=120, check=False,
        )
        if run.stdout.strip():
            print(run.stdout.strip(), file=sys.stderr)
        if run.returncode:
            print(f"公式历史回放更新失败，随后重试：{run.stderr.strip()[-1600:]}", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"公式历史回放更新失败，随后重试：{exc}", file=sys.stderr)

