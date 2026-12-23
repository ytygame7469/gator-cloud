# -*- coding: utf-8 -*-
"""指标计算层：指数共振 / 风格 / 均线位置 / 连板梯队 / 行业集中度 / 打板收益率 / 晋级率"""
from typing import Dict, List, Optional

from .models import KlinePoint, LimitUpItem, PrevLimitUpItem


# ---------------------------------------------------------------- 指数共振
def index_resonance(indices: List) -> Dict:
    """鳄鱼派流派四步信号第一步：沪深300 / 中证1000 / 创业板指 三指共振判定。"""
    by_code = {i.code: i for i in indices}
    trio = [by_code.get(c) for c in ("sh000300", "sh000852", "sz399006")]
    if not all(trio):
        return {"verdict": "无数据", "detail": "指数快照缺失"}
    pcts = [t.pct for t in trio]
    up = sum(1 for p in pcts if p > 0)
    down = sum(1 for p in pcts if p < 0)
    mx = max(pcts)
    if up == 3 and mx > 2:
        v = "多头共振"
    elif down == 3:
        v = "空头共振"
    elif up == 3:
        v = "弱共振"
    elif down >= 2:
        v = "偏空"
    else:
        v = "分歧"
    names = "沪深300/中证1000/创业板指"
    d = f"{names}: {'/'.join(f'{p:+.2f}%' for p in pcts)}"
    return {"verdict": v, "detail": d}


# ---------------------------------------------------------------- 风格判定
def style_verdict(indices: List) -> Dict:
    by_code = {i.code: i for i in indices}
    big, small = by_code.get("sh000300"), by_code.get("sh000852")
    if not big or not small:
        return {"verdict": "无数据", "detail": ""}
    diff = big.pct - small.pct
    if diff > 0.5:
        v = "机构市"
    elif diff < -0.5:
        v = "游资市"
    else:
        v = "均衡"
    return {"verdict": v, "detail": f"300 {big.pct:+.2f}% vs 1000 {small.pct:+.2f}%"}


# ---------------------------------------------------------------- 均线位置
def ma_position(klines: Optional[List[KlinePoint]], period: int = 20) -> Optional[Dict]:
    """指数收盘价相对 MA20 的位置 + MA20 斜率。K线不足返回 None。"""
    if not klines or len(klines) < period + 1:
        return None
    closes = [k.close for k in klines]
    ma_now = sum(closes[-period:]) / period
    ma_prev = sum(closes[-period - 1:-1]) / period
    last = closes[-1]
    dist = (last - ma_now) / ma_now * 100
    slope = (ma_now - ma_prev) / ma_prev * 100
    if dist > 1 and slope > 0:
        pos = "上方（多头）"
    elif dist < -1 and slope < 0:
        pos = "下方（空头）"
    else:
        pos = "缠绕"
    return {"pos": pos, "dist_pct": dist, "ma_slope_pct": slope, "ma": ma_now}


# ---------------------------------------------------------------- 连板梯队
def ladder_stats(limit_ups: List[LimitUpItem]) -> Dict:
    ladder: Dict[int, int] = {}
    for z in limit_ups:
        ladder[z.boards] = ladder.get(z.boards, 0) + 1
    max_boards = max(ladder) if ladder else 0
    first = ladder.get(1, 0)
    first_ratio = first / len(limit_ups) if limit_ups else None
    # 炸板率（近似口径：涨停池中炸板次数>0 的家数 / 涨停家数）
    zhaban_count = sum(1 for z in limit_ups if z.zhaban_times > 0)
    zhaban_ratio = zhaban_count / len(limit_ups) * 100 if limit_ups else None
    return {"ladder": ladder, "max_boards": max_boards,
            "first_ratio": first_ratio, "zhaban_ratio": zhaban_ratio,
            "total": len(limit_ups)}


# ---------------------------------------------------------------- 行业集中度
def industry_concentration(limit_ups: List[LimitUpItem]) -> Dict:
    counter: Dict[str, int] = {}
    for z in limit_ups:
        if z.industry:
            counter[z.industry] = counter.get(z.industry, 0) + 1
    top = sorted(counter.items(), key=lambda kv: -kv[1])[:3]
    total = len(limit_ups)
    ratio = sum(n for _, n in top) / total if total else None
    return {"top": [f"{k}（{v}家）" for k, v in top],
            "ratio": ratio, "total": total}


# ---------------------------------------------------------------- 打板收益率
def prev_pool_avg(prev_pool: List[PrevLimitUpItem]) -> Optional[float]:
    if not prev_pool:
        return None
    return sum(p.today_pct for p in prev_pool) / len(prev_pool)


# ---------------------------------------------------------------- 晋级率（一进二）
def promotion_rate(limit_ups: List[LimitUpItem],
                   prev_pool: List[PrevLimitUpItem]) -> Optional[float]:
    """今日2板以上家数 / 昨日涨停家数（昨日首板口径的简化近似）"""
    if not prev_pool:
        return None
    promoted = sum(1 for z in limit_ups if z.boards >= 2)
    return promoted / len(prev_pool) * 100
