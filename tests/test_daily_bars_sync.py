"""本地固定路径每日日线增量同步模块单元测试。"""

from __future__ import annotations

import io
import json
import struct
import zipfile
from pathlib import Path

from modules.daily_bars_sync import (
    COD_RECORD_SIZE,
    MDT_RECORD_SIZE,
    is_tracked_symbol,
    parse_tdx_g4_zip,
    sync_daily_bars,
)


def _make_fake_g4_zip(ymd: str = "20261208") -> bytes:
    yy = ymd[2:]
    sh_cod = bytearray()
    sh_mdt = bytearray()

    def add_row(cod_buf: bytearray, mdt_buf: bytearray, code: str, o: float, h: float, l: float, c: float, vol: int, amt: float):
        crec = bytearray(COD_RECORD_SIZE)
        crec[:6] = code.encode("ascii")
        cod_buf.extend(crec)
        mrec = bytearray(MDT_RECORD_SIZE)
        struct.pack_into("<5f", mrec, 4, o, o, h, l, c)
        struct.pack_into("<I", mrec, 32, vol)
        struct.pack_into("<f", mrec, 40, amt)
        mdt_buf.extend(mrec)

    add_row(sh_cod, sh_mdt, "600519", 1535.0, 1535.0, 1502.0, 1502.0, 40334, 6113999360.0)
    add_row(sh_cod, sh_mdt, "510300", 4.06, 4.10, 4.045, 4.088, 8590663, 3503951872.0)
    add_row(sh_cod, sh_mdt, "999999", 3600.0, 3644.0, 3583.0, 3639.5, 463646977, 7.4e11)  # 指数不追踪

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"sh{yy}.cod", bytes(sh_cod))
        zf.writestr(f"sh{yy}.mdt", bytes(sh_mdt))
    return buf.getvalue()


def test_is_tracked_symbol():
    assert is_tracked_symbol("sh600519")
    assert is_tracked_symbol("sh510300")
    assert is_tracked_symbol("sz000001")
    assert is_tracked_symbol("sz300750")
    assert is_tracked_symbol("sz159919")
    assert not is_tracked_symbol("sh999999")
    assert not is_tracked_symbol("sh000001")


def test_parse_and_sync_from_local_zip(tmp_path: Path):
    raw_zip = _make_fake_g4_zip("20261208")
    zip_path = tmp_path / "20261208.zip"
    zip_path.write_bytes(raw_zip)

    ymd, bars = parse_tdx_g4_zip(raw_zip)
    assert ymd == "20261208"
    assert "sh600519" in bars
    assert "sh510300" in bars
    assert "sh999999" not in bars
    assert bars["sh600519"][:5] == [1535.0, 1535.0, 1502.0, 1502.0, 40334]
    assert bars["sh510300"][:4] == [4.06, 4.1, 4.045, 4.088]

    out_dir = tmp_path / "daily-bars"
    res = sync_daily_bars(out_dir=out_dir, from_zip=zip_path)
    assert len(res["synced"]) == 1
    saved = json.loads((out_dir / "20261208.json").read_text(encoding="utf-8"))
    assert saved["date"] == "20261208"
    assert saved["count"] == 2
    assert saved["bars"]["sh600519"][3] == 1502.0
