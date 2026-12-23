# -*- coding: utf-8 -*-
"""实盘持仓私有台账（三轮复验 R7）。

· 真实持仓明细（代码/名称/股数）只落本地私有文件：
    `%USERPROFILE%\\.gator_private\\positions_private.json`（可用环境变量 GATOR_PRIVATE_POS 覆盖）
  该路径在仓库外，不进 Git、不进 `8643 /api/data`、不进任何 WEB 页面。
· 公开侧只允许拿到「代码 + 名称」且 `shares=None`（股数隐藏标记），
  需要实盘数量时调用 `load()` 的调用方必须是本机脚本（对账/同步），不得序列化到接口。
· 与模拟账户（`sim_account/sim_position`，本金 10 万影子盘）是两套账：
  实盘私有仓 ≠ 模拟仓，页面/接口按不同标题区分，禁止混算。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

DEFAULT_DIR = Path.home() / ".gator_private"
DEFAULT_PATH = DEFAULT_DIR / "positions_private.json"
SCHEMA = "gator.private_positions.v1"


def private_path() -> Path:
    p = os.environ.get("GATOR_PRIVATE_POS")
    return Path(p) if p else DEFAULT_PATH


def load(path=None):
    p = Path(path) if path else private_path()
    if not p.exists():
        return {"schema": SCHEMA, "updated_at": None, "holdings": []}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("holdings"), list):
            return d
    except Exception:
        pass
    return {"schema": SCHEMA, "updated_at": None, "holdings": []}


def save(holdings, path=None, note=None):
    """写私有文件（原子替换 + 尽量收紧权限）。holdings 每项至少 code/name/shares。"""
    p = Path(path) if path else private_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema": SCHEMA,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "note": note or "实盘持仓私有台账：股数明细仅本地保存，禁止进公开页/接口/Git",
        "holdings": [
            {"code": str(h.get("code")), "name": h.get("name"),
             "shares": int(h.get("shares")), "market": h.get("market"),
             "cost": h.get("cost"), "note": h.get("note")}
            for h in holdings
        ],
    }
    raw = json.dumps(doc, ensure_ascii=False, indent=1)
    fd, tmp = tempfile.mkstemp(prefix=".pos_", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(raw)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, p)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
    return doc


def public_view(path=None):
    """公开投影：只有代码/名称，**不含股数**（shares 恒 None，附 shares_hidden=True）。"""
    d = load(path)
    return {
        "schema": d.get("schema"), "updated_at": d.get("updated_at"),
        "holdings": [{"code": str(h.get("code")), "name": h.get("name"),
                      "shares": None, "shares_hidden": True}
                     for h in (d.get("holdings") or [])],
    }


if __name__ == "__main__":
    d = load()
    print(json.dumps({"path": str(private_path()), "n": len(d.get("holdings") or []),
                      "public": public_view()}, ensure_ascii=False, indent=1))
