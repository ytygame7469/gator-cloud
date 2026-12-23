# -*- coding: utf-8 -*-
"""预警规则引擎：阈值触发 + 冷却期去重。
kind 支持：pct_gte / pct_lte / price_gte / price_lte / metric_gte / metric_lte
code 为 "*" 时对自选股组全部生效；metric_* 对盘面指标（涨停数/跌停数/涨停跌停比等）生效。"""
import time
from typing import Dict, List, Optional


class RuleEngine:
    def __init__(self, rules: List[dict]):
        self.rules = rules
        self._last_fired: Dict[str, float] = {}

    def check(self, quotes: Dict[str, dict], metrics: Dict) -> List[dict]:
        """quotes: {code: {name,price,pct,...}}；metrics: 盘面指标 dict。
        返回触发的预警列表 [{rule, level, message}]。"""
        fired = []
        now = time.time()
        for rule in self.rules:
            key = rule["name"]
            cooldown = rule.get("cooldown_min", 30) * 60
            if now - self._last_fired.get(key, 0) < cooldown:
                continue
            msg = self._match(rule, quotes, metrics)
            if msg:
                self._last_fired[key] = now
                fired.append({"rule": key, "level": rule.get("level", "warn"),
                              "message": msg})
        return fired

    def _match(self, rule: dict, quotes: Dict[str, dict], metrics: Dict) -> Optional[str]:
        kind, code, th = rule["kind"], rule.get("code", "*"), rule.get("threshold", 0)
        tpl = rule.get("template", "{name} {pct}% 现价 {price}")

        def fmt(q: dict) -> str:
            return tpl.format(name=q.get("name", code), pct=q.get("pct", 0),
                              price=q.get("price", 0), threshold=th)

        if kind in ("metric_gte", "metric_lte"):
            val = metrics.get(rule.get("metric", ""), None)
            if val is None:
                return None
            hit = val >= th if kind == "metric_gte" else val <= th
            return tpl.format(name=rule.get("metric"), pct=val,
                              price=val, threshold=th) if hit else None

        targets = quotes if code == "*" else ({code: quotes[code]} if code in quotes else {})
        for c, q in targets.items():
            try:
                if kind == "pct_gte" and q["pct"] >= th:
                    return fmt(q)
                if kind == "pct_lte" and q["pct"] <= th:
                    return fmt(q)
                if kind == "price_gte" and q["price"] >= th:
                    return fmt(q)
                if kind == "price_lte" and q["price"] <= th:
                    return fmt(q)
            except (KeyError, TypeError):
                continue
        return None
