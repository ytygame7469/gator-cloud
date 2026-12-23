# -*- coding: utf-8 -*-
"""免费源兜底后端：腾讯行情（指数快照）+ 新浪翻页（全市场宽度）+ akshare（涨停池/板块榜）。
单项失败不抛异常，返回 None 由上层标注缺失。"""
import re
from typing import List, Optional

import requests

from .config import INDEX_CODES, PCT_TOLERANCE, NEW_STOCK_PREFIX
from .models import (Breadth, LimitUpItem, PrevLimitUpItem, SectorItem)

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


# ---------------------------------------------------------------- 腾讯：指数快照
def fetch_indices_free() -> Optional[List]:
    from .models import IndexQuote
    from datetime import datetime
    codes = [c for c, _, _ in INDEX_CODES]
    try:
        r = requests.get("https://qt.gtimg.cn/q=" + ",".join(codes), headers=UA, timeout=10)
        r.encoding = "gbk"
        out = []
        for line in r.text.strip().split(";"):
            m = re.search(r"v_(\w+)=\"([^\"]+)\"", line)
            if not m:
                continue
            f = m.group(2).split("~")
            if len(f) < 38:
                continue
            name, price, pct = f[1], float(f[3]), float(f[32])
            amount_yi = float(f[37]) / 1e4 if f[37] else 0.0
            out.append(IndexQuote(code=m.group(1).replace("v_", "").replace("s_", ""),
                                  name=name, price=price, pct=pct,
                                  amount_yi=amount_yi,
                                  ts=datetime.now().strftime("%H:%M:%S")))
        return out or None
    except requests.RequestException:
        return None


# ---------------------------------------------------------------- 新浪：全市场宽度
def _limit_pct(symbol: str, name: str) -> float:
    """按板块/ST 判定涨跌停幅度：北交所30% / 创业板科创板20% / ST 5% / 主板10%。"""
    s = symbol.lower()
    if s.startswith("bj"):
        return 30.0
    if "st" in name.lower():
        return 5.0
    if s.startswith("sz30") or s.startswith("sh68"):
        return 20.0
    return 10.0


def fetch_breadth_sina(max_pages: int = 60) -> Optional[Breadth]:
    b = Breadth()
    seen = 0
    try:
        for page in range(1, max_pages + 1):
            url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   "Market_Center.getHQNodeData?page=%d&num=100&sort=changepercent"
                   "&asc=0&node=hs_a&symbol=&_s_r_a=init" % page)
            r = requests.get(url, headers=UA, timeout=15)
            items = r.json()
            if not items:
                break
            for it in items:
                name = it.get("name", "")
                if name.startswith(NEW_STOCK_PREFIX):
                    continue
                pct = float(it.get("changepercent", 0) or 0)
                amount = float(it.get("amount", 0) or 0)     # 元
                limit = _limit_pct(it.get("symbol", ""), name)
                b.total += 1
                b.amount_yi += amount / 1e8                  # → 亿
                if pct >= limit - 0.1:
                    b.limit_up += 1
                elif pct <= -(limit - 0.1):
                    b.limit_down += 1
                if pct > 0:
                    b.up += 1
                elif pct < 0:
                    b.down += 1
                else:
                    b.flat += 1
                if pct > 5:
                    b.up5 += 1
                elif pct < -5:
                    b.down5 += 1
                seen += 1
            if seen >= 5500:
                break
        return b if b.total else None
    except (requests.RequestException, ValueError):
        return None


# ---------------------------------------------------------------- akshare：涨停池
def fetch_limit_ups_ak(date_compact: str) -> Optional[List[LimitUpItem]]:
    try:
        import akshare as ak
        df = ak.stock_zt_pool_em(date=date_compact)
        if df is None or df.empty:
            return None
        out = []
        for _, r in df.iterrows():
            try:
                out.append(LimitUpItem(
                    code=str(r["代码"]).zfill(6),
                    name=str(r["名称"]),
                    pct=float(r["涨跌幅"]),
                    boards=int(r["连板数"]),
                    industry=str(r.get("所属行业", "") or ""),
                    first_seal_time=str(r.get("首次封板时间", "") or ""),
                    zhaban_times=int(r.get("炸板次数", 0) or 0),
                    seal_funds_yi=float(r.get("封板资金", 0) or 0) / 1e8,
                ))
            except (KeyError, ValueError, TypeError):
                continue
        return out or None
    except Exception:
        return None


def fetch_prev_pool_ak(date_compact: str) -> Optional[List[PrevLimitUpItem]]:
    try:
        import akshare as ak
        df = ak.stock_zt_pool_previous_em(date=date_compact)
        if df is None or df.empty:
            return None
        out = []
        for _, r in df.iterrows():
            try:
                out.append(PrevLimitUpItem(
                    code=str(r["代码"]).zfill(6),
                    name=str(r["名称"]),
                    today_pct=float(r["涨跌幅"]),
                    boards_yesterday=int(r.get("连板数", 0) or 0),
                ))
            except (KeyError, ValueError, TypeError):
                continue
        return out or None
    except Exception:
        return None


# ---------------------------------------------------------------- akshare：板块榜（TQ不可用时兜底）
def fetch_sectors_ak() -> Optional[List[SectorItem]]:
    try:
        import akshare as ak
        df = ak.stock_board_industry_name_em()
        if df is None or df.empty:
            return None
        out = []
        for _, r in df.iterrows():
            try:
                out.append(SectorItem(name=str(r["板块名称"]),
                                      pct=float(r["涨跌幅"]),
                                      net_inflow_yi=float(r.get("主力净流入-净额", 0) or 0) / 1e8))
            except (KeyError, ValueError, TypeError):
                continue
        out.sort(key=lambda s: -s.pct)
        return out or None
    except Exception:
        return None
