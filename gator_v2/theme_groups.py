# -*- coding: utf-8 -*-
"""主线聚合引擎：把「方向」和「主线」都合成等权指数，再走 m34 同一套判定。

为什么不能直接「取成分的平均涨幅」了事：
  涨幅是**区间统计量**，拿它算 5 日/20 日还行，但要做波次（ZigZag）、BOLL、回撤、
  承接（上下影线）就必须有**连续的价格序列**。所以这里合成的是指数，不是平均值。

指数怎么合成（三条硬约定，都为了「可解释」）：
  1. **等权**，不按市值加权。题材跟踪看的是「这条线动不动」，按市值加权会被
     银行/白酒这类巨头把指数压成一条直线，题材全被稀释掉。
  2. **以成分共同覆盖的日期区间为准**（交集）。这样每一根 K 线都是同一批成分算出来的，
     不会因为中途有成分上市/停牌导致指数跳空——跳空会被 ZigZag 当成一次真实波次。
  3. 交集不足 MIN_BARS 根时，**按历史长度从短到长剔成分**再算，被剔的名单要报出来。
     悄悄剔会让「这条方向今天没动」和「这条方向只剩一个成分」长得一样。

相关性（coherence）是这层的**对账**：语义归并说这些板块是一伙的，那就量一下它们
日收益的两两平均相关系数。低相关不等于归并错了（比如「券商」和「创投」），
但低到离谱就是归并表该改的信号，所以要看得到，不能藏。
"""
import math

MIN_BARS = 60          # 指数至少要这么多根 K 线才做判定
COH_MIN = 0.30         # 低于这个平均相关系数就标「成分不同步」
COH_WIN = 20           # 相关性取最近 20 个交易日
BASE = 1000.0


# ------------------------------------------------------------ 小工具
def _corr(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    # 方差下限：收益率几乎是常数时（连续一字板、长期停牌），方差只剩浮点噪声，
    # 相关系数会由噪声决定（实测同一条曲线能算出 0.24 这种垃圾值）。
    # 这种情况必须返回 None（「测不出来」），不能让噪声混进成分相关性的均值里。
    if sxx <= 1e-16 * n or syy <= 1e-16 * n:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / math.sqrt(sxx * syy)


def _rets(vals):
    return [vals[i] / vals[i - 1] - 1 if vals[i - 1] else 0.0
            for i in range(1, len(vals))]


def coherence(series_list, win=COH_WIN):
    """成分日收益的平均两两相关系数（只用最近 win 根）。"""
    rs = [_rets(v)[-win:] for v in series_list if v and len(v) > 2]
    rs = [r for r in rs if len(r) >= 3]
    if len(rs) < 2:
        return None
    cs = []
    for i in range(len(rs) - 1):
        for j in range(i + 1, len(rs)):
            n = min(len(rs[i]), len(rs[j]))
            c = _corr(rs[i][-n:], rs[j][-n:])
            if c is not None:
                cs.append(c)
    return round(sum(cs) / len(cs), 3) if cs else None


# ------------------------------------------------------------ 指数合成
def build_index(klines):
    """等权指数。klines: [{dates,o,h,l,c,a,name}] → (index, dropped, info)

    以**交集日历**为准，保证每根 K 线都由同一批成分构成。
    """
    ks = [k for k in klines if k and k.get("c") and len(k["c"]) >= MIN_BARS]
    dropped = [k.get("name") for k in klines
               if not (k and k.get("c") and len(k["c"]) >= MIN_BARS)]
    if not ks:
        return None, dropped, {"why": "无可用成分（历史都不足）"}

    # 交集日历：反复剔掉「交集不足」的最短历史成分
    guard = 0
    while True:
        guard += 1
        common = set(ks[0]["dates"])
        for k in ks[1:]:
            common &= set(k["dates"])
        common = sorted(common)
        if len(common) >= MIN_BARS or len(ks) <= 1 or guard > 40:
            break
        ks.sort(key=lambda k: len(k["c"]))
        dropped.append(ks[0].get("name"))
        ks = ks[1:]

    if len(common) < MIN_BARS:
        return None, dropped, {"why": f"共同交易日仅 {len(common)} 根，不足 {MIN_BARS}"}

    idx = {k["name"]: {d: i for i, d in enumerate(k["dates"])} for k in ks}
    n = len(common)
    o = [0.0] * n
    h = [0.0] * n
    lo = [0.0] * n
    c = [0.0] * n
    a = [0.0] * n
    for k in ks:
        pos = idx[k["name"]]
        base = k["c"][pos[common[0]]]
        if not base or base <= 0:
            continue
        for t, d in enumerate(common):
            i = pos[d]
            o[t] += k["o"][i] / base
            h[t] += k["h"][i] / base
            lo[t] += k["l"][i] / base
            c[t] += k["c"][i] / base
            if k.get("a"):
                a[t] += k["a"][i]
    m = float(len(ks))
    o = [x / m * BASE for x in o]
    h = [x / m * BASE for x in h]
    lo = [x / m * BASE for x in lo]
    c = [x / m * BASE for x in c]          # a 保持求和（成交额是总量，不能平均）

    # 指数自洽：h ≥ max(o,c)、l ≤ min(o,c)。等权平均在理论上就该保持这个性质，
    # 但成分里有脏数据时会破，破了宁可返回 None 也不让后续 ZigZag 吃到错数。
    bad = sum(1 for t in range(n)
              if h[t] < max(o[t], c[t]) - 1e-6 or lo[t] > min(o[t], c[t]) + 1e-6)
    if bad > n * 0.02:
        return None, dropped, {"why": f"{bad}/{n} 根 OHLC 不自洽（成分数据脏）"}

    coh = coherence([k["c"] for k in ks])
    return ({"dates": common, "o": o, "h": h, "l": lo, "c": c, "a": a},
            dropped,
            {"n_member": len(ks), "coherence": coh, "bars": n})


def leader(klines, index_dates):
    """方向里的「龙头」：最近 5 日涨幅最大的成分。只做参照，不是推荐。"""
    best = None
    for k in klines or []:
        c = k.get("c") or []
        if len(c) < 6 or not c[-6]:
            continue
        p5 = (c[-1] / c[-6] - 1) * 100
        if best is None or p5 > best["pct5"]:
            best = {"name": k.get("name"), "code": k.get("code"),
                    "pct5": round(p5, 2)}
    return best


# ------------------------------------------------------------ 组装
def build(tree, kmap, analyze, code_of, max_dirs_report=None):
    """tree: {主线: {方向: [板块名]}}；kmap: {板块名: kline}

    analyze/judge 由调用方注入（theme_track.analyze），避免本模块反向依赖。
    """
    out = []
    for main, dirs in (tree or {}).items():
        dir_rows = []
        main_klines = []
        for dname, members in dirs.items():
            ks = [dict(kmap[n], name=n, code=code_of(n)) for n in members if n in kmap]
            main_klines.extend(ks)
            ix, dropped, info = build_index(ks)
            if not ix:
                dir_rows.append({"name": dname, "n": len(ks), "ok": False,
                                 "why": info.get("why"), "dropped": dropped})
                continue
            r = analyze(dname, ix["dates"], ix["c"], ix["o"], ix["h"], ix["l"],
                        ix["a"], "D." + dname)
            dir_rows.append({
                "name": dname, "ok": True, "n": info["n_member"],
                "bars": info["bars"], "coherence": info["coherence"],
                "coh_low": (info["coherence"] is not None
                            and info["coherence"] < COH_MIN),
                "phase": r["stage"]["phase"], "why": r["stage"]["why"],
                "watch": r["stage"].get("watch"),
                "score": (r.get("quality") or {}).get("score"),
                "wave": r.get("wave_n"),
                "pct5": (r.get("metrics") or {}).get("pct5"),
                "pct20": (r.get("metrics") or {}).get("pct20"),
                "vs_ma20": (r.get("metrics") or {}).get("vs_ma20"),
                "amt_ratio": (r.get("metrics") or {}).get("amt_ratio"),
                "leader": leader(ks, ix["dates"]),
                "dropped": dropped,
            })

        ix, dropped, info = build_index(main_klines)
        row = {"name": main, "n_dir": len(dirs),
               "n_dir_ok": sum(1 for d in dir_rows if d.get("ok")),
               "n_member": len(main_klines), "dirs": dir_rows, "dropped": dropped}
        if not ix:
            row.update({"ok": False, "why": info.get("why")})
        else:
            r = analyze(main, ix["dates"], ix["c"], ix["o"], ix["h"], ix["l"],
                        ix["a"], "M." + main)
            mt = r.get("metrics") or {}
            row.update({
                "ok": True, "bars": info["bars"], "coherence": info["coherence"],
                "coh_low": (info["coherence"] is not None
                            and info["coherence"] < COH_MIN),
                "phase": r["stage"]["phase"], "why": r["stage"]["why"],
                "watch": r["stage"].get("watch"),
                "score": (r.get("quality") or {}).get("score"),
                "wave": r.get("wave_n"),
                "pct5": mt.get("pct5"), "pct20": mt.get("pct20"),
                "vs_ma20": mt.get("vs_ma20"), "amt_ratio": mt.get("amt_ratio"),
                "dd": mt.get("dd"),
            })
        out.append(row)

    out.sort(key=lambda x: (x.get("ok") is False, -(x.get("score") or -1)))
    # 方向也按质量排，页面直接照顺序画；没算出来的沉底
    for m in out:
        m["dirs"].sort(key=lambda d: (d.get("ok") is False, -(d.get("score") or -1)))
    return out
