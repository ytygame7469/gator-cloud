# -*- coding: utf-8 -*-
"""私有配置读取（关注票/持仓路径等）。只走环境变量或 ~/.gator_private/，绝不入仓。"""
import json
import os
from pathlib import Path


def private_dir():
    return Path.home() / ".gator_private"


def watchlist_path():
    """关注票配置文件路径：GATOR_PRIVATE_WATCH 覆盖，否则 ~/.gator_private/watchlist.json。"""
    p = os.environ.get("GATOR_PRIVATE_WATCH")
    return Path(p) if p else private_dir() / "watchlist.json"


def load_watchlist(path=None):
    """返回 (codes, meta)。文件不存在/非法 → codes=[], meta.status='no_private_config'。

    支持 JSON 数组 ["<6位代码>", ...] 或 {"watchlist": [...]} / {"codes": [...]}。
    """
    p = Path(path) if path else watchlist_path()
    meta = {"path": str(p), "source": "private_config", "status": "ok"}
    if not p.exists():
        meta["status"] = "no_private_config"
        return [], meta
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        meta["status"] = "no_private_config"
        meta["error"] = f"invalid_json: {type(e).__name__}"
        return [], meta
    if isinstance(doc, dict):
        raw = doc.get("watchlist") if doc.get("watchlist") is not None else doc.get("codes")
    elif isinstance(doc, list):
        raw = doc
    else:
        raw = None
    codes = []
    for x in raw or []:
        c = str(x).strip().lower().removeprefix("sh").removeprefix("sz").removeprefix("bj")
        if len(c) == 6 and c.isdigit() and c not in codes:
            codes.append(c)
    if not codes:
        meta["status"] = "no_private_config"
    return codes, meta
