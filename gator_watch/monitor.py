# -*- coding: utf-8 -*-
"""盯盘主循环：拉数 → 算盘中指标 → 规则预警 → AI解读（定时+事件触发）。
数据链：腾讯快照(轻量轮询) + 东财涨停/跌停池 + 通达信TQ(可选增强)。"""
import json
import os
import time
from datetime import datetime, date
from pathlib import Path

from . import free_backend
from .ai_client import AgnesClient, load_config
from .rules import RuleEngine

ROOT = Path(__file__).resolve().parents[1]

# 鳄鱼派流指数共振三代表（腾讯码）
RESONANCE = ["sh000300", "sh000852", "sz399006"]
WATCH_INDEX = ["sh000001", "sz399001", "sz399006", "sh000300", "sh000852"]


def in_trading_hours(now: datetime = None) -> bool:
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 100 + now.minute
    return (930 <= hm <= 1130) or (1300 <= hm <= 1500)


def compute_metrics(quotes: dict, zt_pool, dt_pool) -> dict:
    """盘中核心指标（鳄鱼派环境层盘中近似口径）。"""
    m = {}
    trio = [quotes.get(c, {}).get("pct") for c in RESONANCE]
    if all(p is not None for p in trio):
        up, down = sum(1 for p in trio if p > 0), sum(1 for p in trio if p < 0)
        m["共振"] = ("多头共振" if up == 3 and max(trio) > 2 else
                     "空头共振" if down == 3 else
                     "偏空" if down >= 2 else "弱多" if up == 3 else "分歧")
        m["三指"] = "/".join(f"{p:+.2f}%" for p in trio)
    sh, sz = quotes.get("sh000001", {}), quotes.get("sz399001", {})
    if sh and sz:
        m["两市成交额"] = round(sh.get("amount_yi", 0) + sz.get("amount_yi", 0), 0)  # 亿
    if zt_pool is not None:
        m["涨停数"] = len(zt_pool)
        m["最高板"] = max((z["boards"] for z in zt_pool), default=0)
        m["连板家数"] = sum(1 for z in zt_pool if z["boards"] >= 2)
        zhaban = sum(1 for z in zt_pool if z["zhaban"] > 0)
        m["炸板率"] = round(zhaban / len(zt_pool) * 100) if zt_pool else 0
        ind = {}
        for z in zt_pool:
            if z["industry"]:
                ind[z["industry"]] = ind.get(z["industry"], 0) + 1
        top = sorted(ind.items(), key=lambda kv: -kv[1])[:3]
        m["涨停TOP3"] = "、".join(f"{k}{v}家" for k, v in top)
    if dt_pool is not None:
        m["跌停数"] = len(dt_pool)
    return m


def status_line(quotes: dict, metrics: dict) -> str:
    parts = [f"{quotes[c]['name']} {quotes[c]['pct']:+.2f}%"
             for c in WATCH_INDEX if c in quotes]
    core = [f"{k}:{v}" for k, v in metrics.items() if k not in ("三指", "涨停TOP3")]
    return " | ".join(parts) + " || " + " ".join(core)


class Monitor:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.poll_sec = cfg.get("poll_sec", 30)
        self.pool_sec = cfg.get("pool_sec", 120)
        self.ai_interval = cfg.get("ai_interval_min", 45) * 60
        self.watchlist = cfg.get("watchlist", [])
        self.engine = RuleEngine(cfg.get("rules", []))
        self.ai = AgnesClient(cfg)
        self.log_dir = ROOT / "logs"
        self.log_dir.mkdir(exist_ok=True)
        self._zt_pool = None
        self._last_pool_ts = 0
        self._last_ai_ts = 0
        self._last_metrics = {}

    def log(self, msg: str, echo: bool = True):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        with open(self.log_dir / f"watch_{date.today():%Y%m%d}.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if echo:
            print(line, flush=True)

    def _refresh_pool(self, force=False):
        if force or time.time() - self._last_pool_ts > self.pool_sec:
            self._zt_pool = free_backend.limit_up_pool()
            self._last_pool_ts = time.time()

    def poll_once(self) -> dict:
        codes = list(dict.fromkeys(WATCH_INDEX + self.watchlist))
        quotes = free_backend.tencent_quotes(codes)
        self._refresh_pool()
        metrics = compute_metrics(quotes, self._zt_pool, None)
        return {"quotes": quotes, "metrics": metrics}

    def run_forever(self):
        self.log("=== 鳄鱼派盯盘启动 ===")
        while True:
            if not in_trading_hours():
                self.log("非交易时段，休眠60s", echo=False)
                time.sleep(60)
                continue
            try:
                snap = self.poll_once()
                self.log(status_line(snap["quotes"], snap["metrics"]))
                # 规则预警
                for a in self.engine.check(snap["quotes"], snap["metrics"]):
                    self.log(f"⚠️ [{a['level'].upper()}] {a['rule']}: {a['message']}")
                    if a["level"] == "critical" and self.ai.key:
                        self._ai_snapshot(f"触发预警[{a['rule']}]：{a['message']}。"
                                          f"当前盘面：{snap['metrics']}，请给应对建议（3行内）。")
                # 定时AI解读
                if (self.ai.key and snap["metrics"]
                        and time.time() - self._last_ai_ts > self.ai_interval
                        and self._last_metrics != snap["metrics"]):
                    self._ai_snapshot(
                        f"当前是盘中快照（{datetime.now():%H:%M}）。盘面指标：{snap['metrics']}。"
                        "请按鳄鱼派三层过滤法给一段盘中快评：环境层定调、板块主线、操作建议（预案式，"
                        "各1-2行），最后风险提示。")
                    self._last_ai_ts = time.time()
                self._last_metrics = snap["metrics"]
            except Exception as e:
                self.log(f"轮询异常: {type(e).__name__} {e}")
            time.sleep(self.poll_sec)

    def _ai_snapshot(self, prompt: str):
        self.log("🤖 请求AI盘中解读 ...")
        text = self.ai.chat(prompt)
        self.log("── AI解读 ──\n" + text + "\n── 解读完 ──")
        try:
            AgnesClient.save_ai_report(text, str(ROOT / "ai_reports"))
        except OSError:
            pass


def run_once(cfg: dict) -> dict:
    """单次快照（供测试/定时任务/Automation调用），返回快照dict。"""
    mon = Monitor(cfg)
    snap = mon.poll_once()
    line = status_line(snap["quotes"], snap["metrics"])
    mon.log("[单次快照] " + line)
    alerts = mon.engine.check(snap["quotes"], snap["metrics"])
    for a in alerts:
        mon.log(f"⚠️ [{a['level'].upper()}] {a['rule']}: {a['message']}")
    snap["alerts"] = alerts
    return snap
