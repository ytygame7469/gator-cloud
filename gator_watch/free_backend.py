# -*- coding: utf-8 -*-
"""免费源行情后端：腾讯快照（指数/个股批量）+ 东财涨停池（盘中可查）。"""
import re
from typing import Dict, List, Optional

import requests

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def tencent_quotes(codes: List[str]) -> Dict[str, dict]:
    """腾讯批量快照。code 格式 sh600519 / sz399001。失败返回 {}。"""
    out: Dict[str, dict] = {}
    if not codes:
        return out
    try:
        r = requests.get("https://qt.gtimg.cn/q=" + ",".join(codes), headers=UA, timeout=10)
        r.encoding = "gbk"
        for line in r.text.strip().split(";"):
            m = re.search(r"v_(\w+)=\"([^\"]+)\"", line)
            if not m:
                continue
            f = m.group(2).split("~")
            if len(f) < 38:
                continue
            try:
                out[m.group(1)] = {
                    "name": f[1], "price": float(f[3]), "prev_close": float(f[4]),
                    "pct": float(f[32]),
                    "amount_yi": float(f[37]) / 1e4 if f[37] else 0.0,
                    "high": float(f[33]) if f[33] else 0.0,
                    "low": float(f[34]) if f[34] else 0.0,
                    "open": float(f[5]) if f[5] else 0.0,
                }
            except (ValueError, IndexError):
                continue
    except requests.RequestException:
        pass
    return out


def limit_up_pool() -> Optional[List[dict]]:
    """东财实时涨停池（盘中可查）。字段：代码/名称/涨跌幅/连板数/所属行业/首次封板时间/炸板次数。"""
    try:
        import akshare as ak
        from datetime import date
        df = ak.stock_zt_pool_em(date=date.today().strftime("%Y%m%d"))
        if df is None or df.empty:
            return []
        rows = []
        for _, r in df.iterrows():
            try:
                rows.append({
                    "code": str(r["代码"]).zfill(6), "name": str(r["名称"]),
                    "pct": float(r["涨跌幅"]), "boards": int(r["连板数"]),
                    "industry": str(r.get("所属行业", "") or ""),
                    "first_seal": str(r.get("首次封板时间", "") or ""),
                    "zhaban": int(r.get("炸板次数", 0) or 0),
                })
            except (KeyError, ValueError, TypeError):
                continue
        return rows
    except Exception:
        return None


def limit_down_pool() -> Optional[List[dict]]:
    """东财实时跌停池。"""
    try:
        import akshare as ak
        from datetime import date
        df = ak.stock_zt_pool_dtgc_em(date=date.today().strftime("%Y%m%d"))
        if df is None or df.empty:
            return []
        return [{"code": str(r["代码"]).zfill(6), "name": str(r["名称"])}
                for _, r in df.iterrows()]
    except Exception:
        return None
