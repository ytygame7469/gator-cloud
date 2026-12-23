# -*- coding: utf-8 -*-
"""通达信TQ数据后端：以子进程调用 tq_worker.py（必须用 TQ_PYTHON 运行）。
TQ 客户端（tdxw.exe）需已启动并登录；失败返回 None，由上层降级。"""
import json
import os
import subprocess
from typing import Optional

from . import config

_WORKER = os.path.join(os.path.dirname(__file__), "tq_worker.py")


def _call(req: dict, timeout: int = 180) -> Optional[dict]:
    """调 TQ 工作进程，返回结果 dict 或 None。"""
    if not os.path.exists(config.TQ_PYTHON):
        return None
    try:
        env = dict(os.environ, TQ_PLUGIN_DIR=config.TQ_PLUGIN_DIR, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [config.TQ_PYTHON, "-X", "utf8", _WORKER],
            input=json.dumps(req, ensure_ascii=False).encode("utf-8"),
            capture_output=True, timeout=timeout, env=env, cwd=os.path.dirname(_WORKER))
        out = proc.stdout.decode("utf-8", errors="replace")
        # 输出混有 tqcenter 的提示行和尾部关闭信息，提取首个 {...} JSON 块
        start = out.find("{")
        while start != -1:
            end = out.rfind("}", start)
            if end == -1:
                break
            try:
                r = json.loads(out[start:end + 1])
                if r.get("ok"):
                    return r
                return None
            except json.JSONDecodeError:
                start = out.find("{", start + 1)
        return None
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
        return None


def index_kline(tq_codes: list, count: int = 60) -> Optional[dict]:
    """指数日K。返回 {field: {code: {date: value}}} 或 None。"""
    r = _call({"cmd": "index_kline", "codes": tq_codes, "count": count})
    return r.get("data") if r else None


def sector_kline(count: int = 2):
    """全部TQ板块指数日K。返回 (codes, data, names) 或 (None, None, None)。"""
    r = _call({"cmd": "sector_kline", "count": count}, timeout=300)
    if r:
        return r.get("codes"), r.get("data"), r.get("names")
    return None, None, None


def stock_kline(codes: list, count: int = 10, dividend: str = "front") -> Optional[dict]:
    r = _call({"cmd": "stock_kline", "codes": codes, "count": count, "dividend": dividend})
    return r.get("data") if r else None
