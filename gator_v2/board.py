# -*- coding: utf-8 -*-
"""板块/板指体检（纯计算，无 IO 无网络，可单测）。

V4.2 新增。为什么单独一个文件：
  · `_detect_kshape` / `_kline_levels` 本来就是「吃一串 OHLCV 吐标签」的纯函数，
    没有绑定指数。板指序列喂进去，出来的就是板指形态——**一套函数喂两个层级**
    （大盘指数 + 行业板指），口径天然一致，这是本轮最省力也最不容易出错的地方。
  · 板指体检要能被单测逐条验证（风险标签有 10 条阈值），塞进 server.py 就没法测。

单位约定（与 server 保持一致，别改）：
  · cl / hi / lo：指数或板指点位
  · am：成交额，**亿元**
  · 所有百分比：百分数（1.5 表示 1.5%），不是小数

设计红线（写在这里防止后人改回去）：
  1. **位置必须参与量价判断**。同一根放量阳线，60 日 20% 分位是启动，95% 分位是出货。
     不看位置的量价分析一律不可用。
  2. **炸板按票数统计，不按次数**。`zbc` 是同一只票炸了几次，把 `zbc` 加起来当强度
     是重复计数。强度用「行业炸板率 = 炸板票数 / (涨停+炸板) 票数」。
  3. **板指是市值加权，会被少数大票拉动**。板指涨但内部广度差要单独出 `假上涨` 标，
     否则会把「一只大票拉指数」当成板块性行情。
"""

import math  # noqa: F401  （保留：后续分位/回归类指标会用）

# ---------------------------------------------------------------- 行业归一

def norm_hybk(hy):
    """行业名归一：去 Ⅱ/Ⅲ 后缀与空格（东财口径如 白酒Ⅱ / IT服务Ⅱ / 燃气Ⅱ）。

    东财 hybk 只给 **4 个字**（"汽车零部""农产品加""家电零部"），不归一的话
    「半导体」和「半导体及元件」会被拆成两个行业，集中炸板永远判不出来。
    """
    s = (hy or "").strip()
    for suf in ("Ⅲ", "Ⅱ", "II", "III"):
        if s.endswith(suf):
            s = s[: -len(suf)].strip()
    return s or "未分类"


# ---------------------------------------------------------------- K 线形态

def detect_kshape(cl, hi, lo, am, dates=None):
    """多日连续K线形态（模块B，鳄鱼派口径）。
    cl/hi/lo/am: 升序收盘/高/低/量(亿)。dates: 可选日期序列(%Y-%m-%d)。"""
    out = []
    n = len(cl)
    if n < 25:
        return out

    def _d(i):
        try:
            return dates[i] if dates else f"T-{n-1-i}"
        except Exception:
            return f"T-{n-1-i}"

    c0, c1 = cl[-1], cl[-2]
    ret = (c0 - c1) / c1 * 100
    v20 = sum(am[-21:-1]) / 20
    vr = am[-1] / v20 if v20 else 1                     # 今日量比(20日均量)
    body = abs(c0 - c1)
    lower = min(c0, c1) - lo[-1]
    pos60 = (lambda x, s, e: (x - s) / (e - s) if e > s else 0.5)(c0, min(cl[-60:]), max(cl[-60:]))
    amp5 = (max(cl[-5:]) - min(cl[-5:])) / c1 * 100
    v5_prev = sum(am[-6:-1]) / 5
    v5_earlier = sum(am[-11:-6]) / 5
    # 0 平台破位 / 破位后回抽 / 收复确认（横盘平台被跌破的三态）
    brk_hit = None
    for brk in range(max(n - 30, 12), n):
        ph, pl = max(hi[brk - 10:brk]), min(lo[brk - 10:brk])
        if (ph - pl) / pl * 100 < 2.5 and cl[brk - 1] >= pl > cl[brk]:
            brk_hit = brk
    if brk_hit is not None:
        ph, pl = max(hi[brk_hit - 10:brk_hit]), min(lo[brk_hit - 10:brk_hit])
        bd = _d(brk_hit)
        if c0 < pl:
            out.append(("平台破位下跌",
                        f"{bd}跌破{pl:.0f}平台(前高{ph:.0f})，现{c0:.0f}在平台下方{100*(1-c0/pl):.1f}% → 空头趋势"))
        elif c0 < ph:
            out.append(("破位后回抽", f"{bd}破位{pl:.0f}后反抽至{c0:.0f}，未收复平台 → 反弹乏力观察"))
        else:
            out.append(("破位后收复确认",
                        f"{bd}破位{pl:.0f}后已收复平台(现{c0:.0f}≥前高{ph:.0f}) → 假破位/修复"))
    # 1 缩量阴跌后放量阳线（转势观察）
    if c1 < cl[-6] * 0.99 and v5_prev < v5_earlier * 0.85 and ret > 0.8 and vr > 1.15:
        out.append(("缩量阴跌后放量阳线", f"前5日缩量回落，今日+{ret:.1f}%量比{vr:.1f} → 转势观察"))
    # 2 放量长阳突破
    if ret > 1.5 and vr > 1.5 and c0 >= max(cl[-21:-1]):
        out.append(("放量长阳突破", f"+{ret:.1f}%量比{vr:.1f}创20日新高"))
    # 3 连续缩量横盘（变盘前夜）：今日缩量 + 近5日均量较20日均也收缩（真"连续"）
    if amp5 < 2.0 and vr < 0.78 and v5_prev < v20 * 0.85:
        out.append(("连续缩量横盘", f"5日振幅{amp5:.1f}%量比{vr:.2f}且5日均量持续收缩 → 变盘前夜"))
    # 4 高位放量下跌（比滞涨更凶的顶部信号）
    if pos60 >= 0.8 and vr > 1.2 and ret <= -1.5:
        out.append(("高位放量下跌", f"60日{pos60:.0%}分位放量杀跌{ret:.1f}% → 强烈预警"))
    # 5 高位放量滞涨（顶部预警）
    if pos60 >= 0.88 and vr > 1.35 and 0 <= ret < 0.5:
        out.append(("高位放量滞涨", f"60日{pos60:.0%}分位放量但不涨 → 顶部预警"))
    # 5 低位放量长下影（承接信号）
    if pos60 <= 0.3 and lower > body * 2 and lower / c1 * 100 > 0.8 and vr > 1.25:
        out.append(("低位放量长下影", f"60日{pos60:.0%}分位长下影量比{vr:.1f} → 承接信号"))
    return out


def kline_levels(cl, hi, lo):
    """指数/板指支撑压力位：局部极值(±5日) + 平台边界(10日振幅<2.5%) + 近10日缺口 + 今日低点。
    返回 {'res': [(价, 标签)...]上方最多2个, 'sup': [...]下方最多2个, 'cur': 现价}。"""
    n = len(cl)
    if n < 25:
        return {"res": [], "sup": [], "cur": cl[-1]}
    cur = cl[-1]
    lv = []
    for i in range(5, n - 1):
        win = cl[max(0, i - 5):i + 6]
        if cl[i] == max(win):
            lv.append((cl[i], "前高"))
        if cl[i] == min(win):
            lv.append((cl[i], "前低"))
    for e in range(n - 1, max(n - 60, 10), -1):
        s = e - 10
        ph, pl = max(hi[s:e]), min(lo[s:e])
        if pl > 0 and (ph - pl) / pl * 100 < 2.5:
            lv.append((ph, "平台顶"))
            lv.append((pl, "平台底"))
            break
    for i in range(max(n - 10, 1), n):
        if lo[i - 1] > hi[i]:
            mid = (lo[i - 1] + hi[i]) / 2
            lv.append((mid, "缺口"))
    lv.append((lo[-1], "今日低点"))
    lv.sort(key=lambda x: -x[0])
    groups = []
    for p, t in lv:
        if groups and abs(p - groups[-1][0]) / cur * 100 < 0.25:
            g0, ts, pmin, pmax = groups[-1]
            tl = ts.split("/")
            if t not in tl:
                tl.append(t)
            groups[-1] = (g0, "/".join(tl), min(pmin, p), max(pmax, p))
        else:
            groups.append((p, t, p, p))
    res = [(pmax, t) for _, t, _, pmax in groups if pmax > cur * 1.001][:2]
    sup = [(pmin, t) for _, t, pmin, _ in groups if pmin < cur * 0.999][-2:]
    res.reverse()
    return {"res": res, "sup": sup, "cur": cur}


# ---------------------------------------------------------------- 位置

def pos_profile(cl, win=60):
    """位置档案：60 日分位 / 距 60 日高 / 60 日累计涨幅 / 距 60 日低。

    为什么位置是必填项：用户原话「要根据量价及K线位置形态以及多项指标判断主线行情
    所处的位置和风险」。没有位置，量价就是无锚的——放量在低位是承接、在高位是派发。
    """
    if not cl:
        return {}
    n = len(cl)
    w = min(win, n)
    seg = cl[-w:]
    hi, lo, cur = max(seg), min(seg), cl[-1]
    p = (cur - lo) / (hi - lo) if hi > lo else 0.5
    return {
        "win": w,
        "p60": round(p, 3),                                   # 0~1 分位
        "p60_pct": round(p * 100, 1),
        "hi": hi, "lo": lo, "cur": cur,
        "from_hi": round((cur / hi - 1) * 100, 2) if hi else None,   # 距高（负数）
        "from_lo": round((cur / lo - 1) * 100, 2) if lo else None,   # 距低
        "ret_w": round((cur / seg[0] - 1) * 100, 2) if seg and seg[0] else None,
        "zone": ("高位" if p >= 0.8 else "中位" if p >= 0.4 else "低位"),
    }


# ---------------------------------------------------------------- 量价

def vol_price_tag(pct, amt_chg, amt_ratio5, pos60):
    """量价关系标签（四象限 + 位置修饰）。

    pct        : 板指当日涨幅 %
    amt_chg    : 当日额 / 昨日额
    amt_ratio5 : 当日额 / 近5日均额
    pos60      : 60 日分位 0~1
    """
    if pct is None:
        return None, None
    r = amt_ratio5 if amt_ratio5 is not None else amt_chg
    if r is None:
        return "量能未知", "缺少成交额对比，量价关系无法判定"
    up = pct >= 0.3
    dn = pct <= -0.3
    heavy = r >= 1.20
    light = r <= 0.75
    zone = ("高位" if (pos60 or 0) >= 0.8 else "中位" if (pos60 or 0) >= 0.4 else "低位")
    if up and heavy:
        return ("量价齐升" if zone != "高位" else "高位放量上攻",
                f"{zone}放量{r:.2f}倍上行{pct:+.2f}%（{'趋势健康' if zone != '高位' else '高位加速，注意兑现'}）")
    if up and light:
        return "缩量上涨", f"{zone}缩量{r:.2f}倍上行{pct:+.2f}%（无量反弹/惜售，持续性存疑）"
    if up and not heavy and not light:
        return "温和上行", f"{zone}平量{r:.2f}倍上行{pct:+.2f}%"
    if dn and heavy:
        return ("放量下跌" if zone != "低位" else "低位放量杀跌",
                f"{zone}放量{r:.2f}倍下跌{pct:+.2f}%（{'派发' if zone != '低位' else '恐慌/承接'}）")
    if dn and light:
        return "缩量回调", f"{zone}缩量{r:.2f}倍回调{pct:+.2f}%（健康回调，未破量为好）"
    if dn:
        return "平量下跌", f"{zone}平量{r:.2f}倍下跌{pct:+.2f}%"
    # 涨跌都不显著但放量 → 滞涨/滞跌
    if heavy:
        # 注意：这两个字符串必须包在同一对括号里。写成
        #     return (expr),
        #     f"..."
        # 时，`return (expr),` 会在换行处结束语句、返回**单元素元组**，
        # 下一行 f-string 变成死代码 —— 调用方 vp[1] 直接 IndexError（本轮实测踩过）。
        return ("放量滞涨" if pct >= 0 else "放量滞跌",
                f"{zone}放量{r:.2f}倍但涨幅仅{pct:+.2f}%（多空胶着，方向待定）")
    if light:
        return "缩量整理", f"{zone}缩量{r:.2f}倍横盘{pct:+.2f}%"
    return "平量整理", f"{zone}平量{r:.2f}倍横盘{pct:+.2f}%"


# ---------------------------------------------------------------- 炸板结构

def zb_profile(zb_rows, zt_n, hm_min=None, cats_of=None, top_n=10, ind_n=8):
    """炸板结构档案。

    zb_rows: [{code, name, hybk, zbc, fbt, ts, zdp, amt_wan?, vol_x?}]
             fbt/ts 是东财的 HHMMSS 整数（如 93109 = 9:31:09）
    zt_n   : 当日涨停家数（算行业炸板率的分母用）
    hm_min : 当前时刻的分钟数（14:00 = 840），用于「尾盘炸板」判据

    **按票数统计不按次数**：一只票一天炸 5 次算 1 家。`zbc` 只是单票强度参考。
    """
    rows = [r for r in (zb_rows or []) if r]
    n = len(rows)
    zt_n = int(zt_n or 0)
    rate = round(100.0 * n / (zt_n + n), 1) if (zt_n + n) else None

    def _hm6(v):
        """东财 fbt/ts: 93109 → '09:31'。兼容 '093109' 字符串与 93109 整数。"""
        try:
            s = str(int(v)).zfill(6)
            return f"{s[0:2]}:{s[2:4]}"
        except Exception:
            return None

    by_ind, late = {}, 0
    top = []
    for r in rows:
        ind = norm_hybk(r.get("hybk"))
        d = by_ind.setdefault(ind, {"n": 0, "codes": [], "names": []})
        d["n"] += 1
        if r.get("code"):
            d["codes"].append(str(r["code"]))
        if r.get("name"):
            d["names"].append(r["name"])
        # 时间字段的真实情况（实测东财炸板池）：
        #   fbt = 首次封板时间（有）    ts = 炸板时间（**没有**，涨停池才有 lbt=最后封板）
        # 所以「尾盘炸板」只能用「尾盘才首封、随后又炸」来近似——语义是
        # 「抢尾盘失败」，比真正的炸板时刻弱，字段名必须说清是哪一种。
        t_raw = r.get("ts") or r.get("fbt")
        t = _hm6(t_raw)
        late_flag = False
        if t:
            mm = int(t[:2]) * 60 + int(t[3:5])
            if mm >= 840:              # 14:00 后
                late += 1
                late_flag = True
        top.append({
            "code": str(r.get("code") or ""), "name": r.get("name") or "",
            "hy": ind, "zbc": r.get("zbc"), "fbt": _hm6(r.get("fbt")),
            "ts": _hm6(r.get("ts")), "t": t,
            "t_src": ("炸板时间" if r.get("ts") else "首封时间"),
            "late": late_flag,
            "zdp": r.get("zdp"), "amt_wan": r.get("amt_wan"), "vol_x": r.get("vol_x"),
        })

    # 行业级聚合：只按**炸板票数**降序。
    # 行业炸板率的分母（该行业涨停数）需要调用方另传；拿不到就不算率、不下结论——
    # 这里不臆造数字，宁可少一个字段。
    inds = []
    for ind, d in by_ind.items():
        inds.append({"hy": ind, "n": d["n"], "codes": d["codes"][:8],
                     "names": d["names"][:8]})
    inds.sort(key=lambda x: (-x["n"], x["hy"]))

    focus = []
    # 集中炸板：同行业 ≥2 家（全市场炸板率另判）
    for x in inds:
        if x["n"] >= 2:
            focus.append({"type": "ind", "hy": x["hy"], "n": x["n"],
                          "why": f"{x['hy']} 炸板 {x['n']} 家（{('/'.join(x['names'][:3]))}）"})

    # 大类聚合（可选）：细分行业太碎（东财 4 字行业 200+），集中炸板按大类看更有意义。
    # 「半导体 2 家 + 光学光电 1 家 + 消费电子 1 家」= 电子大类炸 4 家，这是板块级信号；
    # 只看细分行业会得出「每个行业都只有 1~2 家，不算集中」的错误结论。
    by_cat = {}
    if cats_of:
        for ind, d in by_ind.items():
            try:
                cs = cats_of(ind) or []
            except Exception:
                cs = []
            for c in cs:
                e = by_cat.setdefault(c, {"n": 0, "hy": []})
                e["n"] += d["n"]
                if ind not in e["hy"]:
                    e["hy"].append(ind)
    cats = sorted(({"cat": k, "n": v["n"], "hy": v["hy"][:6]}
                   for k, v in by_cat.items()), key=lambda x: -x["n"])
    for x in cats[:3]:
        if x["n"] >= 3:
            focus.append({"type": "cat", "cat": x["cat"], "n": x["n"],
                          "why": f"{x['cat']}大类炸板 {x['n']} 家（{'/'.join(x['hy'][:3])}）"})

    if rate is not None and rate >= 45:
        focus.append({"type": "market", "n": n,
                      "why": f"全市场炸板率 {rate}%（{n}/{zt_n + n}）封板质量恶化"})
    if late >= 3:
        focus.append({"type": "late", "n": late,
                      "why": f"14:00 后炸板 {late} 家（尾盘松动，比早盘炸板更危险）"})

    if rate is None:
        verdict = "炸板数据不足"
    elif focus:
        parts = [f["why"] for f in focus[:2]]
        verdict = "；".join(parts)
    elif n == 0:
        verdict = "无炸板"
    elif rate <= 20:
        verdict = f"炸板{n}家/炸板率{rate}%，换手正常"
    else:
        verdict = f"炸板{n}家/炸板率{rate}%，局部松动"

    return {
        "n": n, "rate": rate, "zt_n": zt_n,
        "by_ind": inds[:ind_n],
        "by_cat": cats[:ind_n] if cats_of else [],
        "top": top[:top_n],
        "late_n": late,
        "focus": focus,
        "verdict": verdict,
        # 分类计数（前端画小标签用）
        "by_zbc": {
            "once": sum(1 for r in rows if (r.get("zbc") or 0) <= 1),
            "twice": sum(1 for r in rows if (r.get("zbc") or 0) == 2),
            "many": sum(1 for r in rows if (r.get("zbc") or 0) >= 3),
        },
    }


# ---------------------------------------------------------------- 风险标签

# 标签 → 级别。high 必须收敛：同屏 high 超过 3 个，用户就全部忽略了。
RISK_LV = {
    "集中炸板": "high", "龙头炸板": "high", "高位放量滞涨": "high",
    "高位放量下跌": "high", "破位": "high",
    "假上涨": "mid", "缩量上涨": "mid", "放量下跌": "mid", "高位钝化": "mid",
    "放量滞涨": "mid",
    "量价齐升": "good", "缩量回调": "good", "低位放量长下影": "good",
    "放量长阳突破": "good", "缩量阴跌后放量阳线": "good",
    "量价背离": "mid",
}
LV_ORDER = {"high": 0, "mid": 1, "good": 2}


def risk_tags(board=None, pos=None, vp=None, line=None, kshape=None, breadth=None):
    """风险标签表（方案文档 §2 议题二那张表，实现就是照它写）。

    board : {"pct","amt_chg","amt_ratio5","ma5"?,"l20"?}
    pos   : pos_profile() 的输出
    vp    : (标签, 说明) 来自 vol_price_tag
    line  : {"zt_n","zb_n","zb_rate","mb","leader_zb"}
    kshape: detect_kshape() 的输出（[(标签, 说明)...]）
    breadth: 线内上涨家数占比 0~100（拿不到传 None，不许编）
    """
    out = []
    board = board or {}
    pos = pos or {}
    line = line or {}
    pct = board.get("pct")
    r5 = board.get("amt_ratio5")
    p60 = pos.get("p60")

    def add(tag, why, lv=None):
        out.append({"tag": tag, "lv": lv or RISK_LV.get(tag, "mid"), "why": why})

    # —— 板块内部结构（板指看不见的层）——
    zb_n = line.get("zb_n") or 0
    zb_rate = line.get("zb_rate")
    if zb_n >= 2 and (zb_rate is None or zb_rate >= 30):
        add("集中炸板", f"线内炸板{zb_n}家/炸板率{zb_rate if zb_rate is not None else '—'}%")
    if line.get("leader_zb"):
        add("龙头炸板", f"最高板{line.get('mb')}板已炸板 → 主线开始漏气")

    # —— 位置 + 量价 ——
    if p60 is not None and r5 is not None and pct is not None:
        if p60 >= 0.85 and r5 >= 1.35 and 0 <= pct < 0.5:
            add("高位放量滞涨", f"60日{p60:.0%}分位放量{r5:.2f}倍但不涨({pct:+.2f}%)")
        if p60 >= 0.80 and r5 >= 1.20 and pct <= -1.5:
            add("高位放量下跌", f"60日{p60:.0%}分位放量{r5:.2f}倍杀跌{pct:.2f}%")
        if pct >= 1.0 and r5 <= 0.70:
            add("缩量上涨", f"涨{pct:+.2f}%但量能仅{r5:.2f}倍（无量反弹）")
        if pct >= 1.0 and r5 >= 1.20 and p60 <= 0.70:
            add("量价齐升", f"60日{p60:.0%}分位放量{r5:.2f}倍上行{pct:+.2f}%")
        if pct <= -1.0 and r5 <= 0.70 and p60 <= 0.60:
            add("缩量回调", f"跌{pct:.2f}%但缩量{r5:.2f}倍（健康回调）")
        # 涨了但量价方向相反（放量滞涨的弱化版）
        if abs(pct) < 0.3 and r5 >= 1.50:
            add("放量滞涨", f"放量{r5:.2f}倍却只动{pct:+.2f}%（多空胶着）")
        # 高位钝化：位置极高 + 量能萎缩
        if p60 >= 0.90 and r5 <= 0.90:
            add("高位钝化", f"60日{p60:.0%}分位但量能萎缩至{r5:.2f}倍（上攻动能衰竭）")

    # —— 广度（板指是市值加权，会被少数大票拉动）——
    if pct is not None and breadth is not None:
        if pct >= 1.0 and breadth <= 35:
            add("假上涨", f"板指涨{pct:+.2f}%但线内仅{breadth:.0f}%上涨（少数大票拉指数）")
        if pct <= -1.0 and breadth >= 65:
            add("量价背离", f"板指跌{pct:.2f}%但{breadth:.0f}%上涨（指数失真，别被吓退）")

    # —— 破位 ——
    l20 = board.get("l20")
    cur = pos.get("cur")
    if l20 and cur and cur < l20:
        add("破位", f"收盘{cur:.2f}跌破近20日最低{l20:.2f}")

    # —— K线形态直接映射（只捞有方向的那些）——
    for tag, why in (kshape or []):
        if tag in ("高位放量滞涨", "高位放量下跌", "低位放量长下影",
                   "放量长阳突破", "缩量阴跌后放量阳线"):
            if not any(x["tag"] == tag for x in out):
                add(tag, why)

    out.sort(key=lambda x: LV_ORDER.get(x.get("lv"), 1))
    return out


def _verdict(risks, pos=None, vp=None, level=None):
    """把风险标签收成一句人话结论。**不构成投资建议**，只描述状态。"""
    who = "主线" if level == "主线" else ("候选线" if level == "候选主线" else "线内")
    if not risks:
        return "无显著风险信号" + (f"；{vp[1]}" if vp and vp[1] else "")
    highs = [r for r in risks if r["lv"] == "high"]
    if highs:
        return (f"风险信号：{' + '.join(r['tag'] for r in highs[:3])}"
                f" → {who}结构走坏，不加仓，持仓看5日线")
    mids = [r for r in risks if r["lv"] == "mid"]
    if mids:
        return (f"注意：{' + '.join(r['tag'] for r in mids[:3])}"
                f" → {who}有结构性问题，降低预期")
    return "状态健康：" + " + ".join(r["tag"] for r in risks[:2])


# ---------------------------------------------------------------- 市值结构

# 流通市值分档（亿元）。分档标准取 A 股惯例，重点是「微盘/小盘/大盘」的区分——
# 因为 A 股的主流行情性质（小票轮动 vs 权重护盘）几乎完全由这三档决定。
CAP_BUCKETS = [
    ("微盘", 0.0, 20.0),
    ("小盘", 20.0, 50.0),
    ("中盘", 50.0, 100.0),
    ("大盘", 100.0, 500.0),
    ("超大盘", 500.0, float("inf")),
]
CAP_ORDER = [b[0] for b in CAP_BUCKETS]


def cap_bucket(nmc_yi):
    """流通市值（亿元）→ 分档名。None 返回 None（不许当 0 处理，0 会落进微盘）。"""
    if nmc_yi is None:
        return None
    try:
        v = float(nmc_yi)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    for name, lo, hi in CAP_BUCKETS:
        if lo <= v < hi:
            return name
    return "超大盘"


def cap_bucket_of_any(v, unit="yi"):
    """容忍单位差异的分档：unit='yi' 亿 / 'wan' 万元 / 'yuan' 元。

    单位坑：新浪 nmc 是**万元**，东财 ltsz 是**元**，本地 TQ 流通市值也是**元**。
    混用一次就会出现「全市场都是超大盘」这种离谱结论，所以入口统一转成亿。
    """
    if v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if unit == "wan":
        x /= 1e4
    elif unit == "yuan":
        x /= 1e8
    return cap_bucket(x)


def cap_profile(items, cap_key="cap_yi", pct_key="pct"):
    """按市值档统计：家数 / 涨跌 / 平均涨幅 / 涨停数 / 中位数市值。

    items: [{"cap_yi": 38.96, "pct": 20.01, "is_zt": True}, ...]
    返回 {bucket: {...}} 以及 _all 汇总。
    """
    acc = {b: {"n": 0, "up": 0, "down": 0, "flat": 0, "zt": 0,
               "sum_pct": 0.0, "n_pct": 0, "caps": []} for b in CAP_ORDER}
    unknown = 0
    for it in (items or []):
        b = cap_bucket(it.get(cap_key))
        if b is None:
            unknown += 1
            continue
        a = acc[b]
        a["n"] += 1
        a["caps"].append(float(it.get(cap_key)))
        p = it.get(pct_key)
        if isinstance(p, (int, float)):
            a["sum_pct"] += p
            a["n_pct"] += 1
            if p > 0:
                a["up"] += 1
            elif p < 0:
                a["down"] += 1
            else:
                a["flat"] += 1
        if it.get("is_zt"):
            a["zt"] += 1
    total = sum(a["n"] for a in acc.values())
    out = {}
    for b in CAP_ORDER:
        a = acc[b]
        caps = sorted(a.pop("caps"))
        out[b] = {
            "n": a["n"],
            "share": round(100.0 * a["n"] / total, 1) if total else 0.0,
            "up": a["up"], "down": a["down"], "flat": a["flat"],
            "zt": a["zt"],
            "avg_pct": round(a["sum_pct"] / a["n_pct"], 2) if a["n_pct"] else None,
            "median_cap": round(caps[len(caps) // 2], 2) if caps else None,
        }
    all_caps = None  # 见下：中位数用原始 items 重算，避免被 groupby 的 pop 影响
    med = None
    caps_all = []
    for it in (items or []):
        v = it.get(cap_key)
        if isinstance(v, (int, float)) and v > 0:
            caps_all.append(float(v))
    if caps_all:
        caps_all.sort()
        med = round(caps_all[len(caps_all) // 2], 2)
    out["_all"] = {"n": total, "unknown": unknown, "median_cap": med}
    return out


def cap_dominance(cur, base=None, min_n=None):
    """市值主导判定：用**超额倍数**（占比 ÷ 存量占比），不用绝对家数。

    为什么不用绝对家数：微盘股本来就有 2000 多只，涨停 40 家里有 15 家微盘（37.5%）
    看着很多，但微盘存量占比可能就有 40% —— 那是**平均分布**，不是微盘主导。
    超额倍数 = 涨停占比 / 存量占比，>1.3 才算真的偏向这一档。

    cur : cap_profile() 的结果（当期，如涨停池/涨停+炸板）
    base: cap_profile() 的结果（存量基准，如全市场）。不传则只看平均涨幅排序。
    min_n: 单档最小样本数。自适应——盘初涨停只有 3~5 家时，固定写 3 会让每档都不够，
           结果恒为「均衡」，等于这个功能在早盘完全失效（踩过）。
    """
    rows = []
    for b in CAP_ORDER:
        c = (cur or {}).get(b) or {}
        n = c.get("n") or 0
        bs = ((base or {}).get(b) or {}) if base else {}
        base_share = bs.get("share")
        share = c.get("share")
        x = None
        if share is not None and base_share:
            x = round(share / base_share, 2)
        rows.append({
            "bucket": b, "n": n, "share": share,
            "base_share": base_share, "x": x,
            "avg_pct": c.get("avg_pct"),
            "median_cap": c.get("median_cap"),
        })
    total = ((cur or {}).get("_all") or {}).get("n") or sum(r["n"] for r in rows)
    if min_n is None:
        min_n = max(1, min(3, total // 8))
    # 主导档：超额倍数最高且样本 ≥min_n
    cand = [r for r in rows if r["n"] >= min_n and r["x"] is not None]
    lead = max(cand, key=lambda r: r["x"]) if cand else None
    if lead is None:
        # 没有基准（base 未传）：退化为「平均涨幅最强且样本够」的档
        cand2 = [r for r in rows if r["n"] >= min_n and r["avg_pct"] is not None]
        lead = max(cand2, key=lambda r: r["avg_pct"]) if cand2 else None
    weak = None
    if cand:
        weak = min(cand, key=lambda r: r["x"])

    # 小票 vs 大票 两分法（用户问的就是这个）
    # 分母必须是**全体**（含中盘），不能只用小+大：否则「中盘 4 家、小盘 0 家、大盘 0 家」
    # 会因为分母为 0 而变成 None，或者「中盘4+小盘1、大盘0」被算成「小票占比100%」——
    # 那是把中盘票偷偷算进了小票里（实测零售线就这么报错过）。
    small_n = sum((cur or {}).get(b, {}).get("n") or 0 for b in ("微盘", "小盘"))
    big_n = sum((cur or {}).get(b, {}).get("n") or 0 for b in ("大盘", "超大盘"))
    mid_n = (cur or {}).get("中盘", {}).get("n") or 0
    small_share = (round(100.0 * small_n / (small_n + mid_n + big_n), 1)
                   if (small_n + mid_n + big_n) else None)

    mode = "均衡"
    if lead is not None:
        if lead["bucket"] in ("微盘", "小盘") and (lead["x"] or 0) >= 1.3:
            mode = "小票主导"
        elif lead["bucket"] in ("大盘", "超大盘") and (lead["x"] or 0) >= 1.3:
            mode = "大票主导"
        elif lead["bucket"] == "中盘" and (lead["x"] or 0) >= 1.3:
            mode = "中盘主导"
    return {"rows": rows, "lead": lead, "weak": weak,
            "small_n": small_n, "big_n": big_n, "mid_n": mid_n,
            "small_share": small_share, "mode": mode}


def cap_text(dom, noun="涨停"):
    """一句人话。用于温度卡/主线卡片。

    noun 是样本口径的名词：涨停池→「涨停」、连板→「连板」、涨幅榜→「上榜」。
    写死「涨停」会在涨幅榜那档说出「涨停小盘11家」这种假话（那 11 家根本没涨停）。
    """
    if not dom or not dom.get("rows"):
        return "市值数据不足"
    lead = dom.get("lead")
    if not lead:
        return "市值分布无显著偏向"
    x = lead.get("x")
    med = lead.get("median_cap")
    if dom["mode"] == "均衡":
        return (f"市值分布均衡（{noun}{lead['bucket']}最多{lead['n']}家，"
                f"超额{x if x is not None else '—'}倍）")
    parts = [f"{dom['mode']}：{noun}{lead['bucket']}{lead['n']}家"]
    if x is not None:
        parts.append(f"超额{x:.2f}倍")
    if med is not None:
        parts.append(f"中位市值{med:.0f}亿")
    if dom.get("small_share") is not None:
        parts.append(f"小票(≤50亿)占比{dom['small_share']:.0f}%")
    return "，".join(parts)


def cap_by_ind(items, top_n=8, min_n=2):
    """行业 × 市值 交叉：回答「市场到底炒什么」。

    单看行业（半导体 5 家）或单看市值（中盘 19 家）都不够——
    真正的问题是「大市值的半导体在涨，还是小市值的半导体在涨」，这两件事含义完全不同。
    输出每个行业的涨停数 + 市值中位数 + 主导档。
    """
    by = {}
    for it in (items or []):
        hy = it.get("hy")
        if not hy:
            continue
        cap = it.get("cap_yi")
        b = cap_bucket(cap)
        e = by.setdefault(hy, {"hy": hy, "n": 0, "zt": 0, "caps": [],
                               "buckets": {}, "sum_pct": 0.0, "n_pct": 0})
        e["n"] += 1
        if it.get("is_zt"):
            e["zt"] += 1
        if isinstance(cap, (int, float)) and cap > 0:
            e["caps"].append(float(cap))
            if b:
                e["buckets"][b] = e["buckets"].get(b, 0) + 1
        p = it.get("pct")
        if isinstance(p, (int, float)):
            e["sum_pct"] += p
            e["n_pct"] += 1
    rows = []
    for hy, e in by.items():
        if e["n"] < min_n:
            continue
        caps = sorted(e["caps"])
        main_b = max(e["buckets"], key=e["buckets"].get) if e["buckets"] else None
        rows.append({
            "hy": hy, "n": e["n"], "zt": e["zt"],
            "median_cap": round(caps[len(caps) // 2], 1) if caps else None,
            "bucket": main_b,
            "buckets": e["buckets"],
            "avg_pct": round(e["sum_pct"] / e["n_pct"], 2) if e["n_pct"] else None,
        })
    rows.sort(key=lambda r: (-r["zt"], -r["n"]))
    return rows[:top_n]


# ---------------------------------------------------------------- 主线体检

def line_check(theme, cl, hi, lo, am, zt_n=0, zb_rows=None, mb=0,
               leader_zb=False, breadth=None, dates=None, level=None):
    """单条主线的板块体检（板指量价 + 位置 + K线形态 + 线内炸板 + 风险标签）。

    cl/hi/lo/am: 板指 OHLCV 序列（**升序，最后一根是今日**），am 单位亿元
    zb_rows    : 本线内当日炸板票
    mb         : 本线最高连板
    leader_zb  : 本线最高板票是否今日炸板
    breadth    : 本线内上涨家数占比 0~100（拿不到传 None）
    """
    if not cl or len(cl) < 2:
        return {"theme": theme, "level": level, "ok": False, "why": "板指序列不足"}
    pct = round((cl[-1] / cl[-2] - 1) * 100, 2) if cl[-2] else None
    seg5 = am[-6:-1] if len(am) >= 6 else am[:-1]
    amt_ratio5 = round(am[-1] / (sum(seg5) / len(seg5)), 2) if seg5 and sum(seg5) else None
    amt_chg = round(am[-1] / am[-2], 2) if len(am) >= 2 and am[-2] else None
    pos = pos_profile(cl)
    lv = kline_levels(cl, hi or cl, lo or cl)
    ks = detect_kshape(cl, hi or cl, lo or cl, am, dates=dates)
    vp = vol_price_tag(pct, amt_chg, amt_ratio5, pos.get("p60"))

    line = {
        "zt_n": int(zt_n or 0),
        "zb_n": len(zb_rows or []),
        "mb": mb,
        "leader_zb": bool(leader_zb),
    }
    if line["zt_n"] + line["zb_n"]:
        line["zb_rate"] = round(100.0 * line["zb_n"] / (line["zt_n"] + line["zb_n"]), 1)
    else:
        line["zb_rate"] = None

    board = {
        "pct": pct, "amt_chg": amt_chg, "amt_ratio5": amt_ratio5,
        "amt_yi": round(am[-1], 2) if am else None,
        "l20": min(cl[-20:]) if len(cl) >= 20 else (min(cl) if cl else None),
    }
    risks = risk_tags(board=board, pos=pos, vp=vp, line=line, kshape=ks, breadth=breadth)
    main = next((r for r in risks if r["lv"] in ("high", "mid")), None)
    return {
        "theme": theme, "level": level, "ok": True,
        "board": board,
        "pos": pos,
        "vp": {"tag": vp[0], "note": vp[1]} if vp else None,
        "kshape": [{"tag": t, "note": w} for t, w in ks],
        "levels": {"res": lv.get("res"), "sup": lv.get("sup"), "cur": lv.get("cur")},
        "line": line,
        "zb_top": (zb_rows or [])[:5],
        "risk": risks,
        "risk_top": main,
        # 前端只挂一个主标：同屏红色超过 3 个 = 标失效
        "mark": (main["lv"] if main else ("good" if risks else "none")),
        "verdict": _verdict(risks, pos, vp, level=level),
    }
