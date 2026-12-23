# -*- coding: utf-8 -*-
"""纯计算指标库（**不依赖 TQ / 网络 / 数据库**）。

为什么单独拆出来：
  `ind90` 原来定义在 prod_worker.py 里，主服务 `_pos_ind()` 用
  `from gator_v2.prod_worker import _ind90` 借用。但 prod_worker 模块顶层有
  `tq = _tqchan.load(prefer="prod")` + `tq.initialize(...)` —— 主服务一旦 import 它，
  就会在**主服务进程内**再初始化一次 TQ，把通道从「测试版」污染成「正式版」，
  导致主服务丢掉 get_pricevol（2026-10-26 实测日志里出现
  `[tqchan] 通道 = 正式版` 混进 server.log，就是这个原因）。

  指标计算本来就跟数据源无关，抽到这里后两侧都能用，且没有副作用。
"""


def ind90(cl, hi, lo, am):
    """60~90 日形态 + 量价关系原始指标（打分在各调用方）。

    参数均为**升序**列表（最后一个元素 = 今日），长度需 >= 62 才计算。
    返回 None 表示样本不足。
    """
    n = len(cl)
    if n < 62:
        return None
    last = cl[-1]

    def ma(k):
        return sum(cl[-k:]) / k if n >= k else None

    ma5, ma10, ma20, ma60 = ma(5), ma(10), ma(20), ma(60)
    if not (ma5 and ma10 and ma20 and ma60):
        return None
    hi60, lo60 = max(hi[-60:]), min(lo[-60:])
    am20 = sum(am[-20:]) / 20 if len(am) >= 20 and sum(am[-20:]) else 0
    am5 = sum(am[-5:]) / 5 if len(am) >= 5 and sum(am[-5:]) else 0
    # 量价结构：近20日涨日均额 vs 跌日均额
    up_am, dn_am = [], []
    for i in range(n - 20, n):
        if i < 1:
            continue
        d = cl[i] - cl[i - 1]
        if i < len(am):
            (up_am if d > 0 else dn_am if d < 0 else up_am).append(am[i])
    up_avg = sum(up_am) / len(up_am) if up_am else 0
    dn_avg = sum(dn_am) / len(dn_am) if dn_am else 0
    # 回调缩量：近5日累计跌幅<0 且 近5日均量 < 近20日均量
    chg5 = (cl[-1] / cl[-6] - 1) * 100 if n >= 6 and cl[-6] else 0
    # 平台突破：前20日（不含今日）振幅<10% 且 今日收盘创该平台新高
    ph, pl = max(hi[-21:-1]), min(lo[-21:-1]) if n >= 21 else (hi[-1], lo[-1])
    plat_amp = (ph - pl) / pl * 100 if pl else 99
    return {
        "name": None,   # 由调用方补（东财池/名称缓存）
        "close": round(last, 2),
        "ma5": round(ma5, 2), "ma10": round(ma10, 2),
        "ma20": round(ma20, 2), "ma60": round(ma60, 2),
        "vs_ma5": round((last / ma5 - 1) * 100, 2),
        "vs_ma10": round((last / ma10 - 1) * 100, 2),
        "vs_ma20": round((last / ma20 - 1) * 100, 2),
        "vs_ma60": round((last / ma60 - 1) * 100, 2),
        "ma_multi": bool(ma5 > ma10 > ma20 > ma60),
        "pct_pos60": round((last - lo60) / (hi60 - lo60) * 100, 1) if hi60 > lo60 else 50.0,
        "to_high60": round((hi60 / last - 1) * 100, 1) if last else 0,
        "to_low60": round((last / lo60 - 1) * 100, 1) if lo60 else 0,
        "chg5": round(chg5, 1),
        "chg20": round((last / cl[-21] - 1) * 100, 1) if n >= 21 and cl[-21] else None,
        "chg60": round((last / cl[-61] - 1) * 100, 1) if n >= 61 and cl[-61] else None,
        "vol_ratio20": round(am[-1] / am20, 2) if am20 and am else None,
        "vol_trend5_20": round(am5 / am20, 2) if am20 and am5 else None,
        "up_dn_vol": round(up_avg / dn_avg, 2) if dn_avg else None,
        "shrink_pull": bool(chg5 < 0 and am5 and am20 and am5 < am20 * 0.9),
        "plat_amp": round(plat_amp, 1),
        "plat_break": bool(plat_amp < 10 and last > ph),
        "amt_yi": round(am[-1] / 1e4, 2) if am else None,   # TQ Amount 单位是【万元】
    }
