# -*- coding: utf-8 -*-
"""主线跟踪：题材波次 / 回调质量 / 阶段判定 / 轮动矩阵 / ETF 复核。

定位（与 latent.py 同一纪律）：**只做状态描述与跟进提示，不给买卖建议**。
· 数据由 server.theme_loop 提供（120 日板块指数 OHLC + 成交额）；
· 本模块纯计算、无 IO、无网络 —— 只有这样才能对 120 日历史做回测；
· 每个判定都要能回答「为什么是这个阶段」和「下一步看什么」。

核心是把用户口述的市场结构形式化：
  「8月底短剧影视异动成为主线 → 9.15 企稳启动第二波 → 10.15 见顶 → 回调轮动
   → 昨天再企稳启动第三波」
实测（2026-11-03）：短剧游戏(880692) 120 日、ZigZag 6% 恰好还原出这条时间轴
（08-12 顶 +19% / 09-15 低 / 10-14 顶 1249 / 10-30 低 / 11-03 反弹 1222）。
8% 则会把三波压成一波——所以阈值不是拍脑袋，是拿市场结构校验过的。

回调质量的五个维度直接对应用户原话：
  「回调不破20日线」→ ma20 项
  「或者破了20日线快速的企稳」→ ma20 破了但收回
  「同时缩量」→ 缩量项
  「也出现承接」→ 承接项（下影线 + 收盘位置）
  「板块效应一定是龙头企稳资金开始回流」→ 板块指数的波次 + 实时龙头证据（server 侧）
"""

# ---- 参数（全部集中在这里，回测敏感性分析直接改这里）----------------------
ZAG_PCT = 6.0          # 波次阈值：标定自「短剧游戏」三波结构，8% 会压成一波
ZAG_PCT_ALT = (4.0, 5.0, 8.0)   # 回测敏感性对比用，不进生产
WIN = 120              # 跟踪窗口（交易日）
BOLL_N, BOLL_K = 20, 2.0
QUAL_PASS = 60.0       # 「企稳待启」的回调质量硬门槛
QUAL_DEGRADE = 40.0    # 低于此值 + 破 MA60 → 退潮
PB_ZONE_MIN = 8.0      # 退潮门的绝对回撤地板：6% 小波回撤 6% 是噪声，不是结构破坏
MAX_SIGNAL_PER_DAY = 8  # 单日全市场「企稳待启」上限（超过按质量分截断）

# 五维权重（合计 100）——改这里必须同步改 test_theme_track 的断言
#
# 权重不是拍脑袋，是 2026-04~11 共 143 个交易日、641 个「中轨下潜伏」样本
# 逐维度回测出来的（见 _probe/backtest_theme.py 的「逐维度区分度」）：
#   depth 25 → 30 分：10分档 T+10 −2.73% / 18分档 +0.40% / 25分档 +1.20%，最强单调
#   hold  15 → 25 分：5分档 −0.37% / 10分档 +0.45% / 15分档 +1.15%，同样干净
#   time  15 分：3分档 −0.79% / 15分档 +0.98%
#   ma20  25 → 20 分：**回测不支持「破而快收」加分**（未破 +1.90% / 破后3日收回 +0.00%
#                     / 破未收回 +1.53%），所以「已破」不再细分，一律同分
#   vol   20 → 10 分：**回测方向是反的**（地量 −0.22% < 量能持平 +1.01%），
#                     与「缩量回调健康」的直觉冲突；只有 143 天一个市场状态，
#                     不下反向结论也不让它主导，降到 10 分待更多样本
W_DEPTH, W_MA20, W_VOL, W_HOLD, W_TIME = 30, 20, 10, 25, 15


# ============================================================ 基础指标
def sma_series(vals, n):
    """简单均线序列，前 n-1 个为 None（保持与 vals 等长，便于按索引取）。"""
    out = [None] * len(vals)
    if n <= 0 or len(vals) < n:
        return out
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def _last(seq):
    for v in reversed(seq or []):
        if v is not None:
            return v
    return None


def _std(vals):
    n = len(vals)
    if n < 2:
        return 0.0
    m = sum(vals) / n
    return (sum((v - m) ** 2 for v in vals) / n) ** 0.5


def boll(closes, i=None, n=BOLL_N, k=BOLL_K):
    """BOLL 带。i 为取哪一根（默认最后一根）。返回 mid/up/low 或 None。

    **中轨 = MA20**，但用法不同：MA20 判「破没破」，中轨判「站回没站回」。
    用户原话拆成两条独立判据就靠这个区分（见 pullback_quality / stage）。
    """
    if not closes:
        return None
    i = len(closes) - 1 if i is None else i
    if i + 1 < n:
        return None
    win = closes[i + 1 - n:i + 1]
    mid = sum(win) / n
    sd = _std(win)
    return {"mid": mid, "up": mid + k * sd, "low": mid - k * sd}


# ============================================================ 波次（ZigZag）
def zigzag(vals, pct=ZAG_PCT):
    """ZigZag 拐点识别。返回 {"pts": [(i, px, 'S'|'H'|'L')], "mode", "ext_i", "ext_v"}。

    单次遍历状态机：上行时创新高就抬高极值，回撤超过 pct% 才确认一个峰；
    下行反之。**只确认「回撤超过阈值」的拐点**，所以小波动不会被当成新波次。

    为什么不用 daban._zag：那个是给个股首板用的（阈值按 10/20/30% 分档限幅），
    题材指数要的是 120 日窗口 + 6% 固定阈值，口径完全不同，直接复用会把波次数错。
    """
    n = len(vals)
    if n < 2:
        return {"pts": [(0, vals[0], "S")] if vals else [], "mode": "up",
                "ext_i": 0, "ext_v": vals[0] if vals else None}
    pts = [(0, vals[0], "S")]
    mode, ext_v, ext_i = "up", vals[0], 0
    for i in range(1, n):
        v = vals[i]
        if mode == "up":
            if v > ext_v:
                ext_v, ext_i = v, i
            elif v <= ext_v * (1 - pct / 100.0):
                # 起点就是峰（窗口开头即见顶）：改标签而不是重复追加一个同索引点
                if ext_i == 0 and pts and pts[0][2] == "S":
                    pts[0] = (0, ext_v, "H")
                else:
                    pts.append((ext_i, ext_v, "H"))
                mode, ext_v, ext_i = "down", v, i
        else:
            if v < ext_v:
                ext_v, ext_i = v, i
            elif v >= ext_v * (1 + pct / 100.0):
                pts.append((ext_i, ext_v, "L"))
                mode, ext_v, ext_i = "up", v, i
    return {"pts": pts, "mode": mode, "ext_i": ext_i, "ext_v": ext_v}


def wave_legs(zag, amts=None):
    """把拐点拆成上升段（up-leg）。返回带 no/gain/days/amt 的列表。

    只统计「谷 → 峰」的上升段——用户说的「第几波」指的就是这个。
    """
    pts = zag.get("pts") or []
    legs = []
    for k in range(len(pts) - 1):
        a, b = pts[k], pts[k + 1]
        if b[2] != "H":
            continue
        gain = (b[1] / a[1] - 1) * 100 if a[1] else 0.0
        amt = None
        if amts and a[0] < len(amts) and b[0] < len(amts):
            seg = [x for x in amts[a[0]:b[0] + 1] if x]
            amt = sum(seg) / len(seg) if seg else None
        legs.append({"no": len(legs) + 1, "i0": a[0], "i1": b[0],
                     "px0": round(a[1], 2), "px1": round(b[1], 2),
                     "gain": round(gain, 2), "days": b[0] - a[0] + 1,
                     "amt": round(amt, 2) if amt else None,
                     "confirmed": True})
    # 尾部尚未确认的上升段（正在走的那一波）——单独标 confirmed=False
    if pts and zag.get("mode") == "up" and pts[-1][2] == "L":
        a = pts[-1]
        b = (zag["ext_i"], zag["ext_v"], "H")
        gain = (b[1] / a[1] - 1) * 100 if a[1] else 0.0
        amt = None
        if amts and a[0] < len(amts):
            seg = [x for x in amts[a[0]:zag["ext_i"] + 1] if x]
            amt = sum(seg) / len(seg) if seg else None
        legs.append({"no": len(legs) + 1, "i0": a[0], "i1": zag["ext_i"],
                     "px0": round(a[1], 2), "px1": round(b[1], 2),
                     "gain": round(gain, 2), "days": zag["ext_i"] - a[0] + 1,
                     "amt": round(amt, 2) if amt else None,
                     "confirmed": False})
    return legs


def wave_state(vals, zag, legs):
    """当前处在哪一波、哪个阶段。

    phase:
      up   —— 走在第 no 段上升中
      down —— 第 no 段见顶后回调中（no 是刚结束的那一波）
      base —— 窗口内没有确认的上升段（下跌趋势/底部盘整）

    两个回撤口径必须分开，混用会读错市场（实测踩到过）：
      pb_pct     —— **现价**距峰值，描述「现在在哪」（反弹了就会自动变小）
      pb_max_pct —— 回调**最低点**距峰值，描述「这一段到底跌了多少」
    短剧游戏 2026-10-14 顶 1249 → 10-30 低 1104（−11.6%）→ 11-02 反弹 1194。
    只用 pb_pct 会读成 −4.4%「浅回调」，对「跌了 12% 但反弹 8%」给出满分深度、
    连浪型已破的退潮门都不触发。所以深度评分与退潮门一律用 pb_max_pct。
    """
    pts = zag.get("pts") or []
    if not pts or not legs:
        return {"phase": "base", "no": 0, "pb_days": None, "pb_pct": None,
                "pb_max_pct": None, "trough_i": None,
                "peak_i": None, "peak_px": None}
    mode = zag.get("mode")
    last = pts[-1]
    if mode == "up" and last[2] == "L":
        leg = legs[-1]
        return {"phase": "up", "no": leg["no"], "pb_days": None, "pb_pct": None,
                "pb_max_pct": None, "trough_i": None,
                "peak_i": None, "peak_px": None,
                "leg_days": leg["days"], "leg_gain": leg["gain"],
                "confirmed": leg["confirmed"]}
    # 下行中：最后一个确认峰就是「第几波」的顶
    peak_i, peak_px = (last[0], last[1]) if last[2] == "H" else (None, None)
    if peak_i is None:
        return {"phase": "base", "no": 0, "pb_days": None, "pb_pct": None,
                "pb_max_pct": None, "trough_i": None,
                "peak_i": None, "peak_px": None}
    cur = vals[-1]
    pb_days = (len(vals) - 1) - peak_i
    pb_pct = (peak_px - cur) / peak_px * 100 if peak_px else None
    # 回调区间内的最低收盘 = 真正的坑底（反弹中 cur 会高于坑底）
    lo_i = min(range(peak_i, len(vals)), key=lambda i: vals[i])
    pb_max = (peak_px - vals[lo_i]) / peak_px * 100 if peak_px else None
    # 「第几波」= 到该峰为止已完成的上升段数
    no = sum(1 for L in legs if L["i1"] <= peak_i)
    gain, px0 = None, None
    for L in legs:
        if L["i1"] == peak_i:
            gain, px0 = L["gain"], L["px0"]
            break
    # 真实斐波那契回撤 = 价格回撤 / 价格涨幅。
    # **不能写成「回撤% / 涨幅%」**——那是两个不同分母：100→140（+40%）全跌回 100
    # 的回撤只有 28.6%，比值 0.715 永远到不了 1，退潮门形同虚设。
    fib = None
    if px0 is not None and peak_px and peak_px > px0:
        fib = (peak_px - vals[lo_i]) / (peak_px - px0)
    return {"phase": "down", "no": max(no, 1), "pb_days": pb_days,
            "pb_pct": round(pb_pct, 2) if pb_pct is not None else None,
            "pb_max_pct": round(pb_max, 2) if pb_max is not None else None,
            "fib_retr": round(fib, 3) if fib is not None else None,
            "trough_i": lo_i,
            "peak_i": peak_i, "peak_px": round(peak_px, 2),
            "leg_days": None, "leg_gain": gain, "confirmed": True}


# ============================================================ 位置与量能
def metrics(vals, amts=None, opens=None, highs=None, lows=None):
    """均线 / BOLL / 120 日分位 / 量能比 / 短中期动量。

    **`vs_boll` 与 `vs_ma20` 恒等**——BOLL 中轨按定义就是 MA20（见 boll()）。
    保留两个字段只是为了页面能分别说「站上中轨」「站上20日线」，
    **绝不能当成两条独立证据**去叠加确认（那等于同一件事算两票）。
    """
    if not vals:
        return {}
    n = len(vals)
    ma = {k: _last(sma_series(vals, k)) for k in (5, 10, 20, 60)}
    b = boll(vals)
    ma20s = sma_series(vals, 20)
    slope5 = None
    if n >= 26 and ma20s[-1] is not None and ma20s[-6] is not None and ma20s[-6]:
        slope5 = (ma20s[-1] / ma20s[-6] - 1) * 100
    hi, lo = max(vals), min(vals)
    pct5 = (vals[-1] / vals[-6] - 1) * 100 if n >= 6 and vals[-6] else None
    pct20 = (vals[-1] / vals[-21] - 1) * 100 if n >= 21 and vals[-21] else None
    amt_ratio = None
    if amts and len(amts) >= 20:
        a5 = [x for x in amts[-5:] if x]
        a20 = [x for x in amts[-20:] if x]
        if a5 and a20 and sum(a20):
            amt_ratio = (sum(a5) / len(a5)) / (sum(a20) / len(a20))
    return {
        "close": round(vals[-1], 2),
        "ma5": round(ma[5], 2) if ma[5] else None,
        "ma10": round(ma[10], 2) if ma[10] else None,
        "ma20": round(ma[20], 2) if ma[20] else None,
        "ma60": round(ma[60], 2) if ma[60] else None,
        "boll_mid": round(b["mid"], 2) if b else None,
        "boll_up": round(b["up"], 2) if b else None,
        "boll_low": round(b["low"], 2) if b else None,
        "vs_ma20": round((vals[-1] / ma[20] - 1) * 100, 2) if ma[20] else None,
        "vs_boll": round((vals[-1] / b["mid"] - 1) * 100, 2) if b else None,
        "ma20_slope5": round(slope5, 2) if slope5 is not None else None,
        "pos120": round((vals[-1] - lo) / (hi - lo) * 100, 1) if hi > lo else None,
        "dd_from_high": round((vals[-1] / hi - 1) * 100, 2) if hi else None,
        "hi120": round(hi, 2), "lo120": round(lo, 2),
        "pct5": round(pct5, 2) if pct5 is not None else None,
        "pct20": round(pct20, 2) if pct20 is not None else None,
        "amt_ratio": round(amt_ratio, 2) if amt_ratio else None,
    }


# ============================================================ 回调质量
def _hold_score(opens, highs, lows, closes, i0, i1):
    """承接强度：回调末端 5 日的「下影线占比」与「收盘位置」均值（0~1）。

    为什么这两个：日内被打下去又被买回来 = 有人接。
    下影线占比 = (min(o,c) - l) / (h - l)
    收盘位置   = (c - l) / (h - l)
    """
    if not (opens and highs and lows and closes):
        return None
    lo_i = max(i0, i1 - 4)
    vals = []
    for i in range(lo_i, min(i1, len(closes) - 1) + 1):
        h, l, o, c = highs[i], lows[i], opens[i], closes[i]
        rng = h - l
        if rng <= 0:
            continue
        shadow = (min(o, c) - l) / rng
        pos = (c - l) / rng
        vals.append((shadow + pos) / 2)
    if not vals:
        return None
    return sum(vals) / len(vals)


def pullback_quality(vals, amts, opens, highs, lows, state, legs):
    """回调质量 0~100，五个维度（权重见模块顶部常量）。

    只在 phase=down（或刚从 down 转 up）时有意义。返回 score + parts + notes，
    parts 用来在界面上把「为什么给这个分」摊开给人看。

    **深度/缩量/承接/时间四项都按「峰 → 坑底」量**（trough_i = 回调区间最低收盘），
    不按「峰 → 现价」。否则一反弹，四项全部自动变好，等于奖励「跌完又涨回去」
    这件事本身；而用户要看的是「这一段到底跌得多深、跌的时候有没有人接」。
    MA20 那一项仍按现价扫，因为它问的是「现在站回来没有」。
    """
    if not state or state.get("phase") == "base":
        return {"score": None, "parts": {}, "notes": {}, "note": "无波次结构，不评分"}
    peak_i = state.get("peak_i")
    cur_i = len(vals) - 1
    # 上行中（刚企稳/正在走）→ 评价「刚结束的那次回调」：上一确认峰 → 本波起点
    if peak_i is None:
        if len(legs) >= 2:
            peak_i = legs[-2]["i1"]
        else:
            return {"score": None, "parts": {}, "notes": {},
                    "note": "首波上行中，无历史回调可评"}
    leg_gain, leg_px0 = None, None
    for L in legs:
        if L["i1"] == peak_i:
            leg_gain, leg_px0 = L["gain"], L["px0"]
            break
    if not leg_gain or leg_gain <= 0:
        return {"score": None, "parts": {}, "notes": {}, "note": "找不到对应上升段"}

    cur = vals[-1]
    peak_px = vals[peak_i]
    # 坑底：回调区间最低收盘（反弹中 cur 会高于坑底）
    trough_i = min(range(peak_i, cur_i + 1), key=lambda i: vals[i])
    pb_max_pct = (peak_px - vals[trough_i]) / peak_px * 100 if peak_px else 0.0
    pb_pct = (peak_px - cur) / peak_px * 100 if peak_px else 0.0
    pb_days = max(trough_i - peak_i, 1)          # 回调持续天数（不含反弹）

    parts, notes = {}, {}
    # ① 回撤深度：**价格**回撤 / **价格**涨幅（真斐波那契档，非百分比相除）
    denom = (peak_px - leg_px0) if (leg_px0 is not None and peak_px) else None
    ratio = ((peak_px - vals[trough_i]) / denom) if (denom and denom > 0) else 1.0
    if ratio <= 0.382:
        s = W_DEPTH
    elif ratio <= 0.5:
        s = W_DEPTH * 0.72
    elif ratio <= 0.618:
        s = W_DEPTH * 0.40
    elif ratio <= 0.8:
        s = W_DEPTH * 0.12
    else:
        s = 0.0
    parts["depth"] = round(s, 1)
    notes["depth"] = (f"最深回撤{pb_max_pct:.1f}%/前波{leg_gain:.1f}%，"
                      f"斐波那契位{ratio * 100:.0f}%（现价距顶{pb_pct:.1f}%）" if pb_pct is not None
                      else f"最深回撤{pb_max_pct:.1f}%/前波{leg_gain:.1f}%，"
                           f"斐波那契位{ratio * 100:.0f}%")

    # ② MA20 关系。**不再区分「破后快收」与「破未收回」**：
    #    回测（641 样本）显示「未破」+1.90%、「破后3日内收回」+0.00%、「破未收回」+1.53%
    #    —— 一周内两次穿越均线是抽风，不是强势，给它加分等于给噪声发奖金。
    #    所以只分「未破 / 已破」两档，`recovered` 保留仅供界面显示。
    ma20s = sma_series(vals, 20)
    broke_at = None
    for i in range(peak_i, cur_i + 1):
        if ma20s[i] and vals[i] < ma20s[i] * 0.995:
            broke_at = i
            break
    if broke_at is None:
        parts["ma20"] = float(W_MA20)
        notes["ma20"] = "回调全程未破20日线"
        recovered = True
    else:
        recovered_days = None
        for i in range(broke_at + 1, cur_i + 1):
            if ma20s[i] and vals[i] >= ma20s[i]:
                recovered_days = i - broke_at
                break
        parts["ma20"] = round(W_MA20 * 0.40, 1)
        if recovered_days is not None and recovered_days <= 3:
            notes["ma20"] = f"破20日线{recovered_days}日内收回"
            recovered = True
        else:
            notes["ma20"] = ("破20日线未收回" if recovered_days is None
                             else f"破20日线{recovered_days}日才收回")
            recovered = False

    # ③ 缩量：回调段（峰→坑底）均额 / 前一波均额
    vol_ratio = None
    if amts:
        seg = [x for x in amts[peak_i:trough_i + 1] if x]
        base = None
        for L in legs:
            if L["i1"] == peak_i and L.get("amt"):
                base = L["amt"]
                break
        if seg and base:
            vol_ratio = (sum(seg) / len(seg)) / base
    if vol_ratio is None:
        parts["vol"] = None
        notes["vol"] = "量能数据缺失"
    elif vol_ratio <= 0.70:
        parts["vol"] = float(W_VOL); notes["vol"] = f"缩量至{vol_ratio:.2f}倍（地量）"
    elif vol_ratio <= 0.85:
        parts["vol"] = round(W_VOL * 0.60, 1); notes["vol"] = f"缩量至{vol_ratio:.2f}倍"
    elif vol_ratio <= 1.0:
        parts["vol"] = round(W_VOL * 0.30, 1); notes["vol"] = f"量能持平{vol_ratio:.2f}倍"
    else:
        parts["vol"] = 0.0; notes["vol"] = f"回调放量{vol_ratio:.2f}倍（不佳）"

    # ④ 承接：坑底前 5 日的下影线 + 收盘位置（跌到坑底那几天有没有人接）
    # 门槛按实测分位标定：全市场 586 只回调末端该值中位 ~0.20、90 分位 ~0.32。
    # 原设 0.55/0.40 是「连续 5 天收在区间上半、天天长下影」——现实里不存在，
    # 等于把 15 分权重永久锁死、总分上限压到 85（2026-11-02 实测 quality 中位 15 分）。
    hs = _hold_score(opens, highs, lows, vals, peak_i, trough_i)
    if hs is None:
        parts["hold"] = None; notes["hold"] = "K线数据缺失"
    elif hs >= 0.45:
        parts["hold"] = float(W_HOLD); notes["hold"] = f"承接强{hs:.2f}"
    elif hs >= 0.32:
        parts["hold"] = round(W_HOLD * 0.67, 1); notes["hold"] = f"承接较好{hs:.2f}"
    elif hs >= 0.22:
        parts["hold"] = round(W_HOLD * 0.33, 1); notes["hold"] = f"承接弱{hs:.2f}"
    else:
        parts["hold"] = 0.0; notes["hold"] = f"无承接{hs:.2f}"

    # ⑤ 时间：回调天数 / 前一波天数
    leg_days = None
    for L in legs:
        if L["i1"] == peak_i:
            leg_days = L["days"]
            break
    t_ratio = (pb_days / leg_days) if leg_days else 1.0
    if t_ratio <= 0.618:
        parts["time"] = float(W_TIME)
    elif t_ratio <= 1.0:
        parts["time"] = round(W_TIME * 0.6, 1)
    else:
        parts["time"] = round(W_TIME * 0.2, 1)
    notes["time"] = f"回调{pb_days}日/前波{leg_days}日={t_ratio:.2f}"

    known = [v for v in parts.values() if v is not None]
    total_w = sum(w for k, w in (("depth", W_DEPTH), ("ma20", W_MA20), ("vol", W_VOL),
                                 ("hold", W_HOLD), ("time", W_TIME))
                  if parts.get(k) is not None)
    score = round(sum(known) / total_w * 100, 1) if total_w else None
    return {"score": score, "parts": parts, "notes": notes,
            "pb_pct": round(pb_pct, 2), "pb_max_pct": round(pb_max_pct, 2),
            "pb_days": pb_days, "trough_i": trough_i,
            "leg_gain": round(leg_gain, 2), "vol_ratio": round(vol_ratio, 2) if vol_ratio else None,
            "hold": round(hs, 2) if hs is not None else None,
            "recovered": recovered, "ratio_vs_fib": round(ratio, 3)}


# ============================================================ 阶段判定
def stage_of(state, q, m, q_pending_vol=False):
    """五态判定：退潮 / 主升 / 企稳待启 / 回调 / 底部盘整。

    顺序刻意从「否决」开始（与 m31 的退潮门→发酵门一致）：
    先排除掉最坏的，再谈机会——否则退潮中的票也会因为「缩量了」被标成潜伏。
    """
    ph = (state or {}).get("phase")
    if ph == "base" or not m:
        return {"phase": "底部盘整", "why": "窗口内无确认上升段（下跌或横盘）",
                "watch": "等第一波：放量突破 120 日分位 50% 以上"}
    qs = (q or {}).get("score")
    close, ma20, ma60 = m.get("close"), m.get("ma20"), m.get("ma60")
    pb_pct = (state or {}).get("pb_pct")
    pb_max = (state or {}).get("pb_max_pct")
    if pb_max is None:
        pb_max = (q or {}).get("pb_max_pct")
    leg_gain = (state or {}).get("leg_gain")
    # 斐波那契回撤用**价格比**（见 wave_state 注释）；拿不到就退回评分里的同口径值
    fib = (state or {}).get("fib_retr")
    if fib is None:
        fib = (q or {}).get("ratio_vs_fib")
    dd = m.get("dd_from_high")

    # ① 退潮门
    if ma60 and close and close < ma60 and (qs is not None and qs < QUAL_DEGRADE):
        return {"phase": "退潮", "why": f"跌破60日线且回调质量{qs}分<{QUAL_DEGRADE:.0f}",
                "watch": "等重新站上60日线再看，不接下跌趋势"}
    # 用「坑底」而非现价：涨 9.5% 又跌 12% 的浪型已经废了，不能因为反弹 8% 就不算退潮；
    # 但绝对幅度要有个地板，否则 6% 的小波回撤 6% 也判退潮，那是噪声不是结构。
    # 只在 phase=down 时生效：一旦从坑底起出新腿（phase=up），这条描述的是**上一波**的事，
    # 拿旧结论盖新事实就会把「第三波刚启动」也标成退潮（2026-11-02 短剧游戏实测）。
    if ph == "down" and fib is not None and fib > 0.8 \
            and pb_max is not None and pb_max >= PB_ZONE_MIN:
        return {"phase": "退潮",
                "why": (f"最深回撤{pb_max:.1f}%已回吐前波涨幅的{fib * 100:.0f}%"
                        f"（现价距顶{(pb_pct if pb_pct is not None else 0):.1f}%）"),
                "watch": "波次结构破坏，等新低后重新起波"}

    # ② 主升门
    if ph == "up" and ma20 and close and close >= ma20 and (m.get("ma20_slope5") or 0) > 0:
        return {"phase": "主升", "why": (f"第{state.get('no')}波进行中，站上20日线且20日线向上"
                                        f"（斜率{m.get('ma20_slope5')}%）"),
                "watch": "看量能能否维持；跌破20日线转回调"}

    # ③ 企稳待启门 —— **左侧**：质量达标，但价格仍在 20 日线/中轨下方。
    #    回测定案（641 样本 / 143 交易日）：左侧 T+5 +0.53%、T+10 +0.73%、胜率 60%，
    #    随机对照 p=0.00；而「站回中轨之后」的右侧 T+10 只有 −0.52%、胜率 44%
    #    （等于随机）。所以「企稳待启」只给左侧，右侧另立一态明说「晚了」。
    if qs is not None and qs >= QUAL_PASS:
        # 中轨 == MA20，所以这里一个判据就够（别把 vs_boll / vs_ma20 当两条证据）
        above_mid = (m.get("vs_ma20") is not None and m["vs_ma20"] >= 0)
        vol_ok = (q or {}).get("parts", {}).get("vol")
        vol_ok = (vol_ok is not None and vol_ok > 0) if not q_pending_vol else True
        # 承接门槛与 pullback_quality 的「承接弱」档对齐（hs>=0.22 才算有承接）
        hold_ok = (q or {}).get("hold") is not None and q["hold"] >= 0.22
        if not above_mid and vol_ok and hold_ok:
            return {"phase": "企稳待启",
                    "why": (f"回调质量{qs}分（{(q.get('notes') or {}).get('depth', '')}｜"
                            f"{(q.get('notes') or {}).get('vol', '')}｜"
                            f"{(q.get('notes') or {}).get('hold', '')}），"
                            f"仍在20日线下方{(m.get('vs_ma20') if m.get('vs_ma20') is not None else 0):+.1f}%"),
                    "watch": "看能否放量站回中轨；跌破坑底则信号失效"}
        if above_mid:
            return {"phase": "启动确认",
                    "why": (f"回调质量{qs}分但已站回中轨"
                            f"（{(m.get('vs_ma20') if m.get('vs_ma20') is not None else 0):+.1f}%）"
                            f"——回测显示此位置后续跑输基准，不是潜伏位"),
                    "watch": "等回踩中轨不破再看，别在反弹第 4 天以后追"}

    # ④ 回调门
    if ph == "down" or (dd is not None and dd < -3):
        if state.get("pb_days") is not None:
            _mx = state.get("pb_max_pct")
            _cur = state.get("pb_pct")
            _mxt = "{:.1f}%".format(_mx) if _mx is not None else "—"
            _cut = "{:.1f}%".format(_cur) if _cur is not None else "—"
            why = (f"第{state.get('no')}波见顶后回调{state.get('pb_days')}日"
                   f"（最深{_mxt}，现价距顶{_cut}）")
        else:
            why = f"距120日最高回撤{dd}%"
        if qs is not None:
            why += f"，回调质量{qs}分未达{QUAL_PASS:.0f}"
        return {"phase": "回调", "why": why,
                "watch": ("等三件事：不破20日线 / 破而后3日内收回 / 缩量+下影线承接"
                          if q_pending_vol else "等缩量企稳与承接出现")}

    return {"phase": "观察", "why": f"第{state.get('no')}波，暂不满足任何阶段判据",
            "watch": "继续跟踪波次与量能"}


# ============================================================ ETF 复核
def etf_align(tm, em, t_phase=None):
    """题材与对应 ETF 的走势是否互相印证。

    confirmed —— 同向（都站上 MA20，或都还在 MA20 下方但都在缩量）
    diverge   —— 背离（题材站回中轨而 ETF 破 MA20；或题材缩量而 ETF 放量下跌）
    null      —— 没有映射到 ETF（细分题材常没有，别拿不相关宽基凑数）
    """
    if not em or em.get("vs_ma20") is None or not tm:
        return {"align": None, "why": "无对应ETF"}
    t_up = (tm.get("vs_ma20") or 0) >= 0
    e_up = em["vs_ma20"] >= 0
    if t_up == e_up:
        return {"align": "confirmed",
                "why": f"题材{'站上' if t_up else '跌破'}20日线，ETF 同向"
                       f"（{em['vs_ma20']:+.1f}%）"}
    # 题材缩量回调 + ETF 放量下跌 → 资金真在撤
    t_vol = tm.get("amt_ratio") or 1.0
    e_vol = em.get("amt_ratio") or 1.0
    if t_vol < 0.85 and e_vol > 1.15:
        return {"align": "diverge", "why": "题材缩量但 ETF 放量下跌，资金在撤"}
    return {"align": "diverge",
            "why": f"题材{'站上' if t_up else '跌破'}20日线而 ETF {'站上' if e_up else '跌破'}"
                   f"（{em['vs_ma20']:+.1f}%），指数与资金背离"}


# ============================================================ 轮动矩阵
def rotation(rows):
    """四象限 + 流入/流出榜。

    rows: [{name, pct5, pct20, amt_ratio, ...}]
    象限判据只用「5日动量 × 量能比」——20 日动量放榜里看趋势，不参与分象限，
    否则刚启动的题材（20日还是负的）会全被分到「杀跌」里。
    """
    quads = {"加速": [], "滞涨": [], "缩量回调": [], "放量杀跌": [], "未知": []}
    for r in rows or []:
        p5, ar = r.get("pct5"), r.get("amt_ratio")
        if p5 is None or ar is None:
            quads["未知"].append(r.get("name"))
            continue
        if p5 > 0 and ar > 1.15:
            quads["加速"].append(r.get("name"))
        elif p5 > 0 and ar < 0.85:
            quads["滞涨"].append(r.get("name"))
        elif p5 <= 0 and ar < 0.85:
            quads["缩量回调"].append(r.get("name"))
        else:
            quads["放量杀跌"].append(r.get("name"))
    valid = [r for r in (rows or []) if r.get("pct5") is not None]
    by5 = sorted(valid, key=lambda r: r["pct5"], reverse=True)
    return {
        "quads": {k: v[:30] for k, v in quads.items()},
        "quad_n": {k: len(v) for k, v in quads.items()},
        "inflow": [{"name": r["name"], "pct5": r["pct5"], "pct20": r.get("pct20"),
                    "amt_ratio": r.get("amt_ratio")} for r in by5[:10]],
        "outflow": [{"name": r["name"], "pct5": r["pct5"], "pct20": r.get("pct20"),
                     "amt_ratio": r.get("amt_ratio")} for r in by5[-10:][::-1]],
    }


# ============================================================ 单题材总入口
def analyze(name, dates, closes, opens=None, highs=None, lows=None, amts=None,
            code=None, opts=None):
    """单题材完整判定。返回可直接进 JSON 的 dict。

    dates/closes 至少 60 根；不足则返回 insufficient（回测里要能明确区分
    「没信号」和「数据不够」，这两件事在界面上必须长得不一样）。
    """
    o = dict(opts or {})
    zag_pct = o.get("zag_pct", ZAG_PCT)
    w = o.get("win", WIN)
    n = len(closes or [])
    if n < 60:
        return {"name": name, "code": code, "insufficient": True,
                "bars": n, "note": f"序列仅{n}根，不足60根不判定"}
    if n > w:
        closes = closes[-w:]
        dates = dates[-w:] if dates else dates
        if opens: opens = opens[-w:]
        if highs: highs = highs[-w:]
        if lows: lows = lows[-w:]
        if amts: amts = amts[-w:]

    zag = zigzag(closes, zag_pct)
    legs = wave_legs(zag, amts)
    st = wave_state(closes, zag, legs)
    m = metrics(closes, amts, opens, highs, lows)
    q = pullback_quality(closes, amts, opens, highs, lows, st, legs)
    sg = stage_of(st, q, m)
    return {
        "name": name, "code": code,
        "bars": n,
        "as_of": dates[-1] if dates else None,
        "first_day": dates[0] if dates else None,
        "state": st, "metrics": m,
        "wave_n": len(legs),
        "legs": [{"no": L["no"], "d0": dates[L["i0"]] if dates else None,
                  "d1": dates[L["i1"]] if dates else None,
                  "gain": L["gain"], "days": L["days"], "amt": L["amt"],
                  "confirmed": L["confirmed"]} for L in legs[-6:]],
        "quality": q, "stage": sg,
        # 摆动点给前端画时间轴用（只留最近 8 个）
        "marks": [{"d": dates[i] if dates else None, "px": round(v, 2), "k": k}
                  for i, v, k in (zag.get("pts") or [])][-8:],
    }


# ============================================================ 题材宇宙
# 587 个板块里混着一批**不是题材**的东西：地区、昨日统计、选股因子、指数工具。
# 不剔掉的话「黑龙江」「昨日涨停」「QFII重仓」「通达信88」会跟「短剧游戏」一起排队，
# 榜单立刻变成噪声榜。规则只留这一份，回测与生产共用（复制两份必然漂移）。
PROV = ("黑龙江", "新疆", "吉林", "甘肃", "辽宁", "青海", "北京", "陕西", "天津",
        "广西", "河北", "广东", "河南", "宁夏", "山东", "上海", "山西", "深圳",
        "湖北", "福建", "湖南", "江西", "四川", "安徽", "重庆", "江苏", "云南",
        "浙江", "贵州", "海南", "西藏", "内蒙", "港澳", "海峡西岸")
SEL_FACTOR = ("重仓", "新进", "增持", "减持", "持股", "吸筹", "调研", "连板", "首板",
              "涨停", "跌停", "断板", "破发", "破净", "高送转", "送转", "解禁", "质押",
              "商誉", "亏损", "市盈率", "市净率", "股息", "贝塔", "换手", "股东",
              "户数", "回购", "举牌", "定增", "配股", "可转债", "融资", "业绩预",
              "预增", "预降", "扭亏", "转亏", "业绩预升", "持续增长", "高增长",
              "股权激励", "员工持股", "股权转让", "股权集中", "股权分散",
              "控制权变更", "主营变更", "整体上市", "分拆上市", "要约收购",
              "承诺不减", "即将解禁", "近已解禁", "不活跃", "低安全分", "高商誉",
              "高应收款", "高负债率", "自由现金流", "专精特新", "机构")
TOOL = ("通达信88", "通达信热股", "最近情绪指数", "宽基ETF", "活跃ETF", "活跃可转债",
        "MSCI", "大盘股", "微盘股", "微小盘股", "微盘精选", "绩优股", "微利股",
        "低价股", "百元股", "中字头", "次新股", "近端次新", "次新预增", "两年新股",
        "含H股", "含B股", "含GDR", "外资背景", "台资背景", "高校背景", "个人持股",
        "科创成长层", "科创板次新", "活跃小盘非融", "活跃小盘国企", "小盘", "绩优",
        "周期股", "非周期股", "壳资源", "摘帽", "ST板块", "次新超跌", "送转超跌",
        "高贝塔值", "低市盈率", "高市盈率", "低市净率", "高市净率", "最近异动",
        "近期强势", "近期弱势", "近期新高", "近期新低", "近期复牌", "昨日", "昨")


def noise_reason(name):
    """返回剔除原因（地区/昨日统计/指数工具/选股因子），None = 保留。"""
    if not name:
        return "空名"
    if name.startswith("昨"):
        return "昨日统计"
    for p in PROV:
        if name.startswith(p) and len(name) <= len(p) + 2:
            return "地区"
    for t in TOOL:
        if name == t or (name.startswith(t) and len(name) <= len(t) + 2):
            return "指数工具"
    for s in SEL_FACTOR:
        if s in name:
            return "选股因子"
    return None


def build_pool(sector_map):
    """{板块名: 代码} → {"themes": [{code,name,kind}], "excluded": {原因: [名字]}}。

    kind: 881xxx 行业 / 880xxx 概念（页面上要分开看——行业是基本盘，概念是题材）。
    """
    themes, excluded = [], {}
    for name, code in (sector_map or {}).items():
        c = str(code)
        if c[:3] not in ("880", "881"):
            continue
        why = noise_reason(name)
        if why:
            excluded.setdefault(why, []).append(name)
            continue
        themes.append({"code": c, "name": name,
                       "kind": "行业" if c.startswith("881") else "概念"})
    themes.sort(key=lambda x: (x["kind"] != "行业", x["name"]))
    return {"themes": themes, "excluded": excluded}


# ============================================================ 题材 → ETF 映射
# 细分题材（短剧游戏/固态电池/PEEK材料）绝大多数**没有**对应 ETF。映射不到就 null，
# 绝不拿沪深300/中证A500 这类宽基凑数——那等于用大盘走势冒充题材资金流。
ETF_SYNONYM = {
    "短剧游戏": ("传媒", "游戏", "影视"),
    "影视院线": ("传媒", "影视"),
    "数字媒体": ("传媒",),
    "出版业": ("传媒",),
    "广播电视": ("传媒",),
    "广告营销": ("传媒",),
    "游戏": ("游戏", "传媒"),
    "固态电池": ("电池", "新能源"),
    "钠电池": ("电池",),
    "锂电池概念": ("电池", "新能源"),
    "电池": ("电池",),
    "光伏设备": ("光伏",),
    "光伏": ("光伏",),
    "半导体": ("芯片", "半导体"),
    "芯片": ("芯片", "半导体"),
    "存储芯片": ("芯片", "半导体"),
    "创新药": ("医药", "创新药"),
    "中药": ("中药", "医药"),
    "医疗器械": ("医疗", "医药"),
    "医疗服务": ("医疗",),
    "证券": ("证券", "券商"),
    "保险": ("保险",),
    "全国性银行": ("银行",),
    "地方性银行": ("银行",),
    "白酒概念": ("白酒", "食品饮料"),
    "酿酒": ("白酒", "食品饮料"),
    "军工电子": ("军工", "国防"),
    "航空装备": ("军工", "国防"),
    "航天装备": ("军工", "国防"),
    "机器人概念": ("机器人",),
    "人形机器人": ("机器人",),
    "人工智能": ("人工智能", "AI"),
    "算力租赁": ("算力", "人工智能"),
    "云计算": ("云计算", "科技"),
    "数据中心": ("算力", "云计算"),
    "稀土永磁": ("稀土", "有色"),
    "黄金概念": ("黄金", "有色"),
    "煤炭开采": ("煤炭",),
    "电力": ("电力",),
    "汽车零部件": ("汽车",),
    "乘用车": ("汽车",),
    "新能源车": ("新能源车", "汽车"),
}
# 宽基/风格 ETF 一律不参与映射（名字里本来就该没有题材词，这里再挡一道）
_WIDE = ("沪深300", "中证500", "中证1000", "中证A500", "上证50", "科创50",
         "创业板", "深证100", "国证2000", "A50", "MSCI", "红利", "价值", "成长",
         "等权", "增强", "债", "货币", "短融", "日利", "添益")


def _norm_etf_name(name):
    """ETF 名去掉「ETF」与「基金/联接」等后缀，留下方向词。"""
    s = str(name or "")
    for tag in ("ETF", "etf", "基金", "联接"):
        s = s.replace(tag, "")
    return s


def map_etf(theme_name, etf_names):
    """题材名 → 最贴切的 1~2 只 ETF。没有就返回空列表（页面显示「无对应ETF」）。

    匹配顺序：① 题材名直接出现在 ETF 名里；② 同义词表里任一词出现。
    同一档内按「ETF 名长度 − 命中词长度」升序（越贴切越靠前）。
    """
    if not theme_name or not etf_names:
        return []
    keys = [theme_name] + list(ETF_SYNONYM.get(theme_name) or ())
    tier1, tier2 = [], []
    for code, nm in etf_names.items():
        raw = str(nm or "")
        if any(w in raw for w in _WIDE):
            continue
        base = _norm_etf_name(raw)
        for k in keys:
            if not k:
                continue
            if k in base:
                (tier1 if k == theme_name else tier2).append(
                    (len(base) - len(k), code, k))
                break
    out, seen = [], set()
    for score, code, k in sorted(tier1) + sorted(tier2):
        if code in seen:
            continue
        seen.add(code)
        out.append({"code": code, "why": f"名称含「{k}」"})
        if len(out) >= 2:
            break
    return out


# ============================================================ 信号台账与追踪
# 为什么必须有这一层：m34 原先只给「当前快照」，答不了三件跟踪必须回答的事——
#   ① 这个信号是今天新出的，还是已经第 N 天了？（新出的才有位置优势）
#   ② 上次标它之后，到底涨了没有？（模块能不能自证）
#   ③ 实盘的胜率和回测的 67% 差多少？（跑偏了要立刻看见，而不是等自我感觉不对）
# 台账按**数据日**（完整 bar 的日期）落，不按自然日——盘中重算得到同一个 day，
# 天然幂等，不会一天写出十条。
SIGLOG_MAX_DAYS = 120          # 台账保留天数（与跟踪窗口一致）
SIG_LOG_HORIZONS = (1, 3, 5, 10)


def siglog_update(log, day, sigs):
    """把某**数据日**的信号清单写进台账（幂等）。返回是否发生变更。

    sigs 只取 code/name/score/vs_ma20 —— 台账是历史索引，不是快照仓库；
    存全量会让文件几百 KB 且字段口径随代码漂移，回头看不懂当时到底存的什么。
    """
    if not day:
        return False
    rows = [{"code": s.get("code"), "name": s.get("name"),
             "score": s.get("score"), "vs_ma20": s.get("vs_ma20")}
            for s in (sigs or []) if s.get("code")]
    old = log.get(day)
    if old is not None:
        if [(x.get("code"), x.get("score")) for x in old] == \
           [(x.get("code"), x.get("score")) for x in rows]:
            return False
    log[day] = rows
    # 只留最近 SIGLOG_MAX_DAYS 个数据日
    for d in sorted(log)[:-SIGLOG_MAX_DAYS]:
        log.pop(d, None)
    return True


def _streak(days_with_it, all_days):
    """从最新数据日往前数，连续出现几天。

    「连续」按**台账里有的数据日**算，不按自然日：服务没跑的日子台账本来就没有，
    把空档算成中断会把所有跨周末的信号都判成第 1 天。
    """
    n = 0
    for d in reversed(all_days):
        if d in days_with_it:
            n += 1
        else:
            break
    return n


def track_signals(log, pxmap, horizons=SIG_LOG_HORIZONS, limit=40):
    """把台账加工成「每条信号的首现日 + 持续天数 + 此后表现」。

    pxmap: {code: {"dates": [...], "c": [...]}}——用**当前**K线回算历史，
    所以每条信号的表现会随行情推进而更新（不是一次性快照）。
    """
    log = log or {}
    all_days = sorted(log)
    if not all_days:
        return {"rows": [], "stat": {}, "days": 0, "note": "台账为空（服务还没跑满一天）"}
    seen, order = {}, []
    for d in all_days:
        for s in log[d]:
            c = s.get("code")
            if not c:
                continue
            if c not in seen:
                seen[c] = {"code": c, "name": s.get("name"), "first_d": d,
                           "score0": s.get("score"), "days_set": set()}
                order.append(c)
            seen[c]["days_set"].add(d)
            if d == all_days[-1]:
                seen[c]["cur_score"] = s.get("score")

    rows = []
    for c in order:
        r = seen[c]
        ds = sorted(r["days_set"])
        row = {"code": c, "name": r["name"], "first_d": ds[0], "last_d": ds[-1],
               "n_days": len(ds), "streak": _streak(r["days_set"], all_days),
               "alive": ds[-1] == all_days[-1], "score0": r["score0"]}
        px = pxmap.get(c) or {}
        pxs, pds = px.get("c") or [], px.get("dates") or []
        # 三个字段无论如何都要有键：缺键和 None 是两件事——缺键让调用方 `.get()` 拿不到，
        # 只能靠 `or {}` 兜，一旦哪天真挂了分不清「没行情」还是「代码忘了填」。
        row["px0"], row["now"], row["bars_since"] = None, None, None
        row["ret"] = {h: None for h in horizons}
        if pxs and pds:
            pos = {d: i for i, d in enumerate(pds)}
            i0 = pos.get(ds[0])
            row["px0"] = round(pxs[i0], 2) if i0 is not None else None
            ret = {}
            for h in horizons:
                j = (i0 + h) if i0 is not None else None
                ret[h] = (round((pxs[j] / pxs[i0] - 1) * 100, 2)
                          if (j is not None and 0 <= j < len(pxs) and pxs[i0]) else None)
            row["ret"] = ret
            row["now"] = (round((pxs[-1] / pxs[i0] - 1) * 100, 2)
                          if (i0 is not None and pxs[i0]) else None)
            row["bars_since"] = (len(pxs) - 1 - i0) if i0 is not None else None
        rows.append(row)

    # 按「最近出现日」倒序，不按首现日：这张表要回答的是「谁最近还在被标」，
    # 按首现日排会把 10-28 还在榜上的标的压到最底下（它首现可能是 10-15），
    # 再叠加 limit 截断，被截掉的恰恰是「最近还活着」的那批。同日再按首现日、分数兜底。
    rows.sort(key=lambda x: (x["last_d"], x["first_d"], x["score0"] or 0), reverse=True)

    def _agg(h):
        v = [r["ret"][h] for r in rows
             if r.get("ret") and r["ret"].get(h) is not None]
        if not v:
            return None
        return {"n": len(v), "mean": round(sum(v) / len(v), 2),
                "win": round(sum(1 for x in v if x > 0) / len(v) * 100, 1)}

    stat = {f"t{h}": _agg(h) for h in horizons}
    stat["n_sig"] = len(rows)
    stat["n_alive"] = sum(1 for r in rows if r["alive"])
    stat["n_first_today"] = sum(1 for r in rows if r["first_d"] == all_days[-1])
    # meta 给**全部**信号（不受 limit 截断），页面要给当日每一条标「首现/第N天」，
    # 若从 rows 里找，热门信号一旦被挤出前 40 就查不到自己的首现日了。
    meta = {r["code"]: {"first_d": r["first_d"], "last_d": r["last_d"],
                        "streak": r["streak"], "n_days": r["n_days"],
                        "alive": r["alive"], "now": r.get("now")}
            for r in rows}
    return {"rows": rows[:limit], "n_rows": len(rows), "stat": stat, "meta": meta,
            "days": len(all_days), "d0": all_days[0], "d1": all_days[-1]}
