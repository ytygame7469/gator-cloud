# -*- coding: utf-8 -*-
"""取数编排（ItemHub）：本地通达信TQ优先，TQ解决不了的用外部数据补，逐项降级不中断。
数据源优先级：
  指数快照/日K : TQ(get_market_data) → 腾讯qt.gtimg.cn
  板块榜      : TQ(880板块指数) → akshare东财 → 缺失标注
  全市场宽度  : 新浪翻页（TQ无全市场批量接口）
  涨停池/昨日池: akshare东财 → 缺失标注
"""
from datetime import datetime

from . import config, feeds_free, feeds_tq
from .models import (IndexQuote, KlinePoint, SectorItem)


class ItemHub:
    """对 pipeline 暴露 collect() -> dict"""

    def __init__(self, date_compact: str):
        self.date_compact = date_compact            # YYYYMMDD
        self.sources: dict = {}
        self.degraded: list = []

    # ---- 指数快照 + 日K（TQ优先） ----
    def _indices_and_klines(self):
        data = feeds_tq.index_kline([tq for _, tq, _ in config.INDEX_CODES], count=60)
        if data and "Close" in data:
            indices, klines = [], {}
            close, amount = data["Close"], data.get("Amount", {})
            for tw, tq, name in config.INDEX_CODES:
                series = close.get(tq) or {}
                dates = sorted(d for d in series if series[d])
                if not dates:
                    continue
                last_d = dates[-1]
                last = series[last_d]
                prev = series[dates[-2]] if len(dates) >= 2 else None
                pct = round((last / prev - 1) * 100, 2) if prev else 0.0
                amt_yi = (amount.get(tq, {}).get(last_d) or 0) / 1e4
                indices.append(IndexQuote(code=tw, name=name, price=round(last, 2),
                                          pct=pct, amount_yi=round(amt_yi, 0),
                                          ts=datetime.now().strftime("%H:%M:%S")))
                klines[tw] = [KlinePoint(day=d, close=series[d]) for d in dates]
            if indices:
                self.sources["indices"] = "tq"
                self.sources["klines"] = "tq"
                return indices, klines
        self.degraded.append("TQ指数数据不可用，降级腾讯快照（无MA20）")
        free = feeds_free.fetch_indices_free()
        self.sources["indices"] = "tencent" if free else "缺失"
        return (free or []), {}

    # ---- 板块榜（TQ优先） ----
    def _sectors(self, tq_result):
        codes, data, names = tq_result
        if codes and data and "Close" in data:
            names = names or {}
            close = data["Close"]
            out = []
            for c in codes:
                series = close.get(c) or {}
                dates = sorted(d for d in series if series[d])
                if len(dates) < 2:
                    continue
                last, prev = series[dates[-1]], series[dates[-2]]
                pct = round((last / prev - 1) * 100, 2) if prev else 0.0
                out.append(SectorItem(name=names.get(c, c), pct=pct))
            if out:
                out.sort(key=lambda s: -s.pct)
                self.sources["sectors"] = "tq"
                return out
        ak = feeds_free.fetch_sectors_ak()
        if ak:
            self.degraded.append("TQ板块榜不可用，降级akshare东财")
            self.sources["sectors"] = "akshare"
            return ak
        self.degraded.append("行业板块榜缺失（TQ与akshare均不可用）")
        self.sources["sectors"] = "缺失"
        return []

    def collect(self) -> dict:
        tq_sectors = feeds_tq.sector_kline(count=2)   # 只调一次子进程
        indices, klines = self._indices_and_klines()
        sectors = self._sectors(tq_sectors)

        breadth = feeds_free.fetch_breadth_sina()
        self.sources["breadth"] = "sina" if breadth else "缺失"
        if not breadth:
            self.degraded.append("全市场宽度缺失（新浪接口失败）")

        lu = feeds_free.fetch_limit_ups_ak(self.date_compact)
        self.sources["limit_ups"] = "akshare" if lu else "缺失"
        if not lu:
            self.degraded.append("涨停池缺失（akshare接口失败）")

        pp = feeds_free.fetch_prev_pool_ak(self.date_compact)
        self.sources["prev_pool"] = "akshare" if pp else "缺失"
        if not pp:
            self.degraded.append("昨日涨停池缺失（打板收益率不可算）")

        return {"indices": indices, "klines": klines, "sectors": sectors,
                "breadth": breadth, "limit_ups": lu or [], "prev_pool": pp or [],
                "sources": dict(self.sources), "degraded": list(self.degraded)}
