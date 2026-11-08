"""日报选股：通达信里没有同名公式的选股名（如「金砖修正」）单独走本地移植，其余照旧走通达信。"""

from dataclasses import dataclass, field
from datetime import datetime

from modules import daily_selection_report as dsr
from modules import tdx_selection, tdx_tq


@dataclass
class _Sel:
    picks: list[str]
    scanned: int = 3000


@dataclass
class _Run:
    picks: dict = field(default_factory=dict)
    scanned: int = 3100
    errors: list = field(default_factory=list)


def _setup(monkeypatch, tdx_names):
    calls = {"tq": [], "local": []}
    monkeypatch.setattr(dsr, "tq_usable_for", lambda *_: True)
    monkeypatch.setattr(dsr, "tdx_formula_names", lambda: {"B1选股": "知行超级B1", "金砖共振": "金砖共振小4"})
    monkeypatch.setattr(tdx_tq, "list_formulas", lambda: [{"code": n, "name": n, "system": False} for n in tdx_names])

    def select(formula, trade_date):
        calls["tq"].append(formula)
        return _Sel(picks=["600001.SH"])

    def run_selection(names, trade_date):
        calls["local"].append(tuple(names))
        return _Run(picks={n: ["600002"] for n in names})

    monkeypatch.setattr(tdx_tq, "select", select)
    monkeypatch.setattr(tdx_tq, "filter_universe", lambda picks, boards: picks)
    monkeypatch.setattr(tdx_tq, "close", lambda: None)
    monkeypatch.setattr(tdx_selection, "run_selection", run_selection)
    monkeypatch.setattr("modules.tdx_formulas.load_formulas", lambda: {"B1选股": 0, "金砖共振": 0, "金砖修正": 0})
    return calls


def test_local_only_block_runs_locally_others_on_tdx(monkeypatch):
    calls = _setup(monkeypatch, ["知行超级B1", "金砖共振小4"])
    picks, engine, note, scanned, errors = dsr.run_block_selection(("B1选股", "金砖共振", "金砖修正"), "2026-11-06", True, datetime(2026, 11, 6, 17))
    assert calls["tq"] == ["知行超级B1", "金砖共振小4"]
    assert calls["local"] == [("金砖修正",)]
    assert picks == {"B1选股": ["600001"], "金砖共振": ["600001"], "金砖修正": ["600002"]}
    assert engine == "通达信" and "金砖修正" in note and scanned == 3100


def test_all_blocks_in_tdx_unchanged(monkeypatch):
    calls = _setup(monkeypatch, ["知行超级B1", "金砖共振小4"])
    picks, engine, note, _, _ = dsr.run_block_selection(("B1选股", "金砖共振"), "2026-11-06", True, datetime(2026, 11, 6, 17))
    assert calls["local"] == [] and engine == "通达信" and note == ""
