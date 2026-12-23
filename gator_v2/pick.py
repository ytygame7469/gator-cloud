# -*- coding: utf-8 -*-
"""m35 选股跟踪 · 纯计算引擎（无 IO，可单测）。

## 这个模块只做一件事

在「第一波有力、回调很浅」的板块里，挑出结构没坏的几只票，等权持有，然后按数据日跟踪。
不做单只龙头推荐——理由见 `docs/选股跟踪_专家小组方案_v1.md` §2：实测「买最强的那只」中位数为负，
「成交额占比最高」是反指（−2.32%／胜率 22%）。

## 三条硬约束（都有对应单测）

1. **无未来函数**：`sec_signal` 只用 `c[:i+1]` 能算出的东西。把序列截断到某一天再算，
   必须和全序列在那一天给出的判定完全一致。这条是拿血换的——第一版回测就是拿「本腿涨幅」筛样本，
   而那是入场之后才知道的数。
2. **结构破了不出信号**：跌破第二波起点（`c[-1] <= c[lo]`）＝这波失效，不是「更便宜」。
3. **排除要留痕**：被剔掉的票必须带原因回传，否则用户会以为我们没看到它。

口径来源全部写在 `docs/选股跟踪_专家小组方案_v1.md`，这里是它的代码化。
"""
from __future__ import annotations

import math

from gator_v2.theme_track import zigzag

# ---------------------------------------------------------------- 阈值
ZAG = 6.0             # zigzag 百分比阈值（注意单位是「百分数」）
CONFIRM = 0.06        # 低点确认所需涨幅
PREV_MIN = 0.10       # 上一腿（第一波）最小涨幅：0~10% 档实测 −0.77%/43%，10% 以上转正
STRONG_MIN = 0.20     # 「强」档：≥20% 实测 +1.68%/71%，页面上单独标力度，不用它当门槛（样本太少）
PB_MAX = 0.15         # 回调上限：>15% 且首波弱的组合实测 −1.48%／31%
MAX_AGE = 3           # 信号时效（交易日）：确认日距今超过就只是历史事件
PREV_CAP = 2.0        # 上一腿涨幅上限：>200% 基本是脏数据（实测有板块一腿 +2725%），不是机会
CHASE_MAX = 0.08      # 超过这个涨幅标「已追高」，但不隐藏（隐瞒等于骗人）
MIN_MEMBER = 5        # 板块内可评估成分少于此数，不给组合（分位没有意义）
KEEP = 5              # 组合最多 5 只
WIN = 120             # 判定窗口（交易日）：上线、回测、历史回补三者必须同一个数
# 可做的波次区间。**不是「只做第 2 波」**——4 年 3293 个样本分档（滚动 120 根，
# 超额 = 减全板块同日中位，T+10）：
#   第1波  −0.27%/50%（n=12）   第2波 +0.26%/52%（n=345）
#   第3波  +0.56%/53%（n=870）   第4波 +0.61%/52%（n=915）← 最好
#   第5波  −0.30%/41%（n=591）   第6波 −0.90%/44%（n=393）← 转负且胜率掉
# 所以门槛是「2~4 波」：一是不做第 1 波（用户体感对，数据也支持），二是不做第 5 波以后
# （那是震荡里反复的小腿，不是新一波行情）。卡死在 2 会漏掉一大半真机会：
# 影视院线 2026-07 那波是第 5 波、2026-07-16 是第 4 波，前者该排除、后者该入池。
STAGE_MIN, STAGE_MAX = 2, 4


# 窗口为什么必须是**固定长度滚动**而不是「从上市/建池那天开始累加」：
# 腿序号是窗口的函数。同一条上升腿，在 120 根里是第 2 条，在 1000 根里可能是第 6 条
# （实测：250 根窗口判 410 板块，只剩 49 条信号且全挤在 2025-12~2026-05；
#  换成滚动 120 根，同样数据出 350 条、散布在 2023-03~2026-11）。
# 所以「历史回补」不能简单把 window 拉长——要每个历史日都回看**当时那 120 根**，
# 那才等于「如果那天就在跑，它会这么判」。


# 结构分权重（见方案 §3.3）
W_G1, W_DD, W_SHARE = 40, 35, 25

# 波次口径（v5.8 重写，按用户指正）
# 旧写法：在固定 120 根窗口里数 zigzag 上升腿 → 序号是**窗口的函数**，窗口里混进上一轮的
# 碎腿，同一条腿今天算第 2 波、明天算第 5 波。影视院线就是这样被算成第 5 波的。
# 新写法：先找**本轮行情的止跌点**（长时间下跌后「创新低 + 反弹 6% 确认 + 不再破低」），
# 从止跌点开始数「波」；相邻腿之间回调 < MERGE_PB 的是**中继**（上涨中继），不是新一波。
# 实测影视院线：7-24 止跌 → 第1波 +17% → 回调 12.5%（够深，分）→ 第2波 +22%（含两次
# 6%/8.3% 的浅回调，算上涨中继不另起）→ 现在 = **第 3 波**，与人工判断一致。
MERGE_PB = 0.10        # 回调不足 10% 视为中继，不另起一波
CYCLE_LB = 60          # 「创 60 日新低」才算深跌，作为止跌点候选
CYCLE_BREAK = 0.985    # 跌破止跌点 1.5% → 本轮结束，重新找底
CYCLE_DROP = 0.15      # 相对 250 日高点至少跌 15% 才配叫「止跌」（否则只是回调）



# ---------------------------------------------------------------- 趋势状态
def trend_state(series, dates=None, ma_fast=60, ma_slow=120, hi_lb=250):
    """当前处于**上升趋势 / 下跌趋势 / 震荡**，以及证据。

    为什么必须单独判趋势：用户举的 CPO 就是活例子——2024 年 2 月 1122 起涨，
    2026-06-25 见顶 7774.7，之后跌到 4395（−43.5%）。这种形态里，zigzag 照样会画出
    一条条「上升腿」，但那都是**下跌中继的反抽**，不是新一轮行情的第 1、2 波。
    只看波次不判趋势，就会在下跌趋势里反复给「第 N 波」的候选——K 线上毫无参与价值。

    四个证据（都能当场算出来、也能在页面上讲清楚）：
      ① 现价 vs MA60        站上/跌破中期均线
      ② 现价 vs MA120       站上/跌破长期均线
      ③ MA60 近 20 日斜率   中期方向
      ④ 距 hi_lb 日最高回撤 是不是已经跌成「见顶后的下跌」
    四项打分，≥+2 上升，≤−2 下跌，其余震荡。
    """
    n = len(series)
    if n < 70:
        return None
    px = series[-1]
    ma_f = sum(series[-ma_fast:]) / ma_fast
    ma_s = sum(series[-min(ma_slow, n):]) / min(ma_slow, n)
    prev_i = max(0, n - 20 - ma_fast)
    ma_f_prev = sum(series[prev_i:prev_i + ma_fast]) / ma_fast if n - 20 >= ma_fast else ma_f
    slope = (ma_f / ma_f_prev - 1) if ma_f_prev else 0.0
    hi = max(series[-min(hi_lb, n):])
    dd = px / hi - 1 if hi else 0.0

    sc = 0
    why = []
    if px >= ma_f:
        sc += 1; why.append(f"站上MA{ma_fast}")
    else:
        sc -= 1; why.append(f"跌破MA{ma_fast}")
    if px >= ma_s:
        sc += 1; why.append(f"站上MA{ma_slow}")
    else:
        sc -= 1; why.append(f"跌破MA{ma_slow}")
    if slope > 0.01:
        sc += 1; why.append(f"MA{ma_fast}上行{slope * 100:.1f}%")
    elif slope < -0.01:
        sc -= 1; why.append(f"MA{ma_fast}下行{slope * 100:.1f}%")
    else:
        why.append(f"MA{ma_fast}走平")
    if dd <= -0.20:
        sc -= 1; why.append(f"距{hi_lb}日高点{dd * 100:.0f}%")
    elif dd >= -0.05:
        sc += 1; why.append(f"贴近{hi_lb}日高点({dd * 100:+.0f}%)")
    else:
        why.append(f"距高点{dd * 100:.0f}%")

    state = "up" if sc >= 2 else ("down" if sc <= -2 else "range")
    top_day = None
    if dates and len(dates) == n:
        top_day = dates[-min(hi_lb, n) + series[-min(hi_lb, n):].index(hi)]
    return {"state": state, "score": sc, "dd": round(dd, 4), "slope": round(slope, 4),
            "ma_fast": round(ma_f, 1), "ma_slow": round(ma_s, 1), "px": round(px, 1),
            "top_day": top_day, "why": why}

def cycle_starts(series, lb=CYCLE_LB, hi_lb=250, drop=CYCLE_DROP,
                 confirm=CONFIRM, brk=CYCLE_BREAK):
    """每个时点的「本轮行情止跌点」索引（一次正向扫描，O(n)）。

    止跌点三个条件缺一不可（只要求「创新低」会把 2022 年的底一直算成起点，
    结果同一条线数出 20 多波——一轮行情必须是有边界的）：
      ① 是过去 lb 根的最低点
      ② **相对过去 hi_lb 根的最高点跌够 drop**（≥15%）—— 没跌够就不叫「止跌」，只是回调
      ③ 之后 confirm 幅度反弹确认，且没有跌破它（破 1.5% 就是还在下跌，本轮结束）
    返回 list[int]，长度 = len(series)；**没有有效本轮时给 -1**（不是 0）。
    这一点是踩出来的：本轮被跌破后若回落到 0，调用方会以为「本轮止跌点在第 0 根」，
    于是从数据开头数腿——CPO 因此被数出 **22 波**，而且 leg 2~4 会凭空命中，
    把「三年前的碎腿」当成当下的第 2 波。宁可答「没有可编号的波」。
    这是**as-of** 语义：第 i 个值只用 series[:i+1] 的信息算得出来。
    """
    n = len(series)
    out = [-1] * n
    floor = None          # 已确认的止跌点
    cand = None           # 待确认的候选底
    for i in range(n):
        lo_i = max(0, i - lb)
        if series[i] <= min(series[lo_i:i + 1]):
            hi_i = max(0, i - hi_lb)
            hmax = max(series[hi_i:i + 1])
            if hmax and series[i] <= hmax * (1 - drop):
                cand = i
        if floor is not None and series[i] < series[floor] * brk:
            floor = None                      # 本轮被打穿，重新找底
        if cand is not None and series[i] >= series[cand] * (1 + confirm):
            # 确认了新的深底 → 本轮从它重新起算。
            # 不覆盖的话，一轮会被拉成三年前的底（实测影视院线会数到第 20 波）。
            if floor is None or cand > floor:
                floor = cand
            cand = None
        out[i] = floor if floor is not None else -1
    return out


def waves(series, start=0, merge_pb=MERGE_PB):
    """从止跌点开始的**波**（不是 zigzag 腿）。

    相邻上升腿之间回调 < merge_pb 且低点抬高 → 合并（上涨中继），不另起一波；
    回调够深才编号 +1。返回 [[lo, hi], ...]，hi 取合并区间内的最高点。

    `start` < 0（本轮还没出现/已被跌破）→ 空列表：没有可编号的波，不许从数据开头数。
    """
    if start is None or start < 0:
        return []
    seg = series[start:]
    if len(seg) < 10:
        return []
    pts = zigzag(seg, ZAG)["pts"]
    legs = []
    for i in range(len(pts) - 1):
        ia, _pa, ka = pts[i]
        ib, _pb, kb = pts[i + 1]
        if ka in ("L", "S") and kb == "H":
            legs.append((start + int(ia), start + int(ib)))
    out = []
    for lo, hi in legs:
        if not out:
            out.append([lo, hi])
            continue
        plo, phi = out[-1]
        pb = (1 - series[lo] / series[phi]) if series[phi] else 1.0
        if pb < merge_pb and lo > plo:
            out[-1][1] = max(phi, hi)         # 中继：并进上一波，高点取更高者
        else:
            out.append([lo, hi])
    return out


def legs_of(series, start=0):
    """波序列 → [(k, lo, hi, prev_gain, pullback)]（兼容旧接口）。

    `prev_gain` = 上一波涨幅（当前波入场时已知）；第 1 波为 None。
    `pullback`  = 本波起点相对上一波高点跌了多少。
    """
    ws = waves(series, start)
    out = []
    for k, (lo, hi) in enumerate(ws, 1):
        pg = pb = None
        if k >= 2:
            plo, phi = ws[k - 2]
            if series[plo]:
                pg = series[phi] / series[plo] - 1
            if series[phi]:
                pb = 1 - series[lo] / series[phi]
        out.append((k, lo, hi, pg, pb))
    return out


def relay_of(done, series):
    """中继性质：最近两波的高/低点关系（**比价格，不比索引**）。

    HH+HL=上涨中继（可以继续拿）；LH+LL=下跌中继（反弹结束，别当新一波）；
    一高一低=震荡收敛/扩散，不给结论。
    """
    if len(done) < 2:
        return None
    l1, h1 = done[-2]
    l2, h2 = done[-1]
    try:
        p_h1, p_h2 = series[h1], series[h2]
        p_l1, p_l2 = series[l1], series[l2]
    except IndexError:
        return None
    if p_h2 > p_h1 and p_l2 > p_l1:
        return "up"
    if p_h2 < p_h1 and p_l2 < p_l1:
        return "down"
    return "mix"


def active_leg(series):
    """**本轮行情里正在走的那一波** → (k, lo, prev, start) 或 None。

    v5.8 起改为「相对止跌点」编号，不再是窗口里的 zigzag 腿序号：
    窗口一变序号就变（同一波今天第 2、明天第 5），那样没法跟人对话。

    `prev` 是上一条**已合并的波** (lo, hi)，用来算首波涨幅与回调深度。
    """
    if len(series) < 30:
        return None
    st = cycle_starts(series)[-1]
    if st < 0:                      # 本轮已跌破止跌点、还在找底 → 没有可编号的波
        return None
    seg = series[st:]
    if len(seg) < 10:
        return None
    z = zigzag(seg, ZAG)
    pts = z["pts"]
    if not pts or z.get("mode") != "up" or pts[-1][2] not in ("L", "S"):
        return None
    lo = st + int(pts[-1][0])
    done = waves(series, st)
    if done and done[-1][1] >= lo:
        # 末尾这个低点已经被配对（属于已完成的波），不是新波起点
        return None
    if done and lo < done[-1][0]:
        return None                       # 低点破了上一波起点 = 下跌中继，不是新一波
    return len(done) + 1, lo, (tuple(done[-1]) if done else None), st


def confirm_idx(series, lo, pct=CONFIRM):
    """低点确认日：lo 之后第一根收盘 ≥ 收盘[lo]×(1+pct)。没有则 None。"""
    if lo is None or lo < 0 or lo >= len(series):
        return None
    base = series[lo]
    if not base or base <= 0:
        return None
    for j in range(lo + 1, len(series)):
        if series[j] >= base * (1 + pct):
            return j
    return None


# ---------------------------------------------------------------- 板块层
def sec_signal(series, dates, stage=(STAGE_MIN, STAGE_MAX), prev_min=PREV_MIN, pb_max=PB_MAX,
               max_age=MAX_AGE):
    """板块是否处在「可做的波次」。→ dict 或 None。

    `stage`：None = 不限；int = 只要这一波；(lo, hi) = 区间（默认 2~4 波）。

    返回的每个字段都是**入场那一刻能算出来的**。特别地：
      · `days_since` 用「最后一个交易日 − 确认日」，不是自然日（周末不算中断）
      · `chase` 是确认日到今天的涨幅，超阈值只标记不隐藏
      · **不返回本腿高点**：那是入场之后才会出现的数，放进 payload 就是未来函数
    """
    n = len(series)
    if n < 30 or len(dates) != n:
        return None
    # 趋势闸门：下跌趋势里的上升腿是**反抽**，不是新一波。
    # 不设这道门，CPO 那种「见顶 −44% 的下跌趋势」照样会天天给出「第 N 波」候选。
    ts = trend_state(series, dates)
    if ts and ts["state"] == "down":
        return None
    al = active_leg(series)
    if not al:
        return None
    k, lo, prev, cstart = al
    if stage is not None:
        if isinstance(stage, (tuple, list)):
            if not (int(stage[0]) <= k <= int(stage[1])):
                return None
        elif k != stage:
            return None
    if not prev:                     # 第 1 波没有「上一波」，默认不参与（stage=None 时放行）
        if stage is not None:
            return None
        ci0 = confirm_idx(series, lo) or lo
        return {"leg": k, "lo": lo, "ci": ci0,
                "lo_day": dates[lo], "ci_day": dates[ci0],
                "prev_lo": lo, "prev_hi": lo, "prev_lo_day": dates[lo], "prev_hi_day": dates[lo],
                "prev_gain": None, "pullback": None,
                "days_since": n - 1 - ci0,
                "chase": 0.0, "chase_flag": False, "last": round(series[-1], 3), "from_low": 0.0,
                "cycle_day": dates[cstart], "relay": None,
                "trend": ts["state"] if ts else None, "trend_dd": ts["dd"] if ts else None}
    plo, phi = prev
    if series[plo] <= 0 or series[phi] <= 0:
        return None
    pg = series[phi] / series[plo] - 1
    pb = 1 - series[lo] / series[phi]
    if pg > PREV_CAP:                # 脏数据：一波翻倍以上不现实
        return None
    if pg < prev_min or pb > pb_max:
        return None
    ci = confirm_idx(series, lo)
    if ci is None or ci > n - 1:
        return None
    days_since = n - 1 - ci
    if days_since > max_age:
        return None
    if series[-1] <= series[lo]:        # 结构破了：跌破本波起点
        return None
    return {
        "leg": k,
        "lo": lo, "ci": ci,
        "lo_day": dates[lo], "ci_day": dates[ci],
        "prev_lo": plo, "prev_hi": phi,
        "prev_lo_day": dates[plo], "prev_hi_day": dates[phi],
        "prev_gain": round(pg, 4),
        "strong": pg >= STRONG_MIN,
        "pullback": round(pb, 4),
        "days_since": days_since,
        "chase": round(series[-1] / series[ci] - 1, 4),
        "chase_flag": series[-1] / series[ci] - 1 > CHASE_MAX,
        "last": round(series[-1], 3),
        "from_low": round(series[-1] / series[lo] - 1, 4),
        # 本轮止跌点 + 最近两波的中继性质（上涨中继=还能拿，下跌中继=反弹不是新一波）
        "cycle_day": dates[cstart],
        "relay": relay_of(waves(series, cstart), series),
        "trend": ts["state"] if ts else None,
        "trend_dd": ts["dd"] if ts else None,
        "trend_why": ts["why"] if ts else None,
        "top_day": ts["top_day"] if ts else None,
    }


# ---------------------------------------------------------------- 历史回补
def near_miss(series, dates, win=WIN):
    """这条线最近一次「差一点」的机会，以及差在哪。

    为什么需要它：规则筛不出信号时，页面若只显示「无信号」，用户没法判断是
    「这条主线确实没有机会」还是「规则太窄把它挡了」。挡了就要说出来，不能沉默。

    ⚠ 这里**不能切窗口**（曾写成 `series[-win:]`）：波次锚在本轮止跌点上，
    切掉前面 120 根会把止跌点切掉，波次从 1 重新数，于是「差在哪」写第 1 波、
    台账写着第 3 波，同一块页面自相矛盾。
    """
    n = len(series)
    if n < win:
        return None
    ts = trend_state(series, dates)
    if ts and ts["state"] == "down":
        # 下跌趋势里也要给一句话：不是「没看过」，是「看了，反抽不算新一波」
        return {"leg": None, "ci_day": ts.get("top_day"), "prev_gain": None, "pullback": None,
                "days_since": None, "state": "down", "trend_dd": ts["dd"],
                "fails": [f"下跌趋势（距 {ts.get('top_day')} 顶部 {ts['dd'] * 100:.0f}%），反抽不算新一波"],
                "ok": False}
    if cycle_starts(series)[-1] < 0:
        # 本轮被跌破、新的底还没确认：这时**没有可编号的波**。
        # 不能拿数据开头当起点数腿（CPO 就被数成 22 波），也不能沉默——要说清是哪种情况。
        return {"leg": None, "ci_day": None, "prev_gain": None, "pullback": None,
                "days_since": None, "state": "nocycle", "ok": False,
                "fails": ["本轮已跌破止跌点、还在找底（或数据里还没出现过 ≥15% 的深跌），没有可编号的波"]}
    s = sec_signal(series, dates, stage=None,
                   prev_min=0.0, pb_max=1.0, max_age=10 ** 6)
    if not s:
        return None
    why = []
    if not (STAGE_MIN <= s["leg"] <= STAGE_MAX):
        why.append(f"第{s['leg']}波，不在可做的 {STAGE_MIN}~{STAGE_MAX} 波")
    if s.get("prev_gain") is None:
        why.append("没有上一腿（还在第 1 波）")
    else:
        if s["prev_gain"] < PREV_MIN:
            why.append(f"首波只有 {s['prev_gain'] * 100:.0f}%（要 ≥{PREV_MIN * 100:.0f}%）")
        if s["pullback"] is not None and s["pullback"] > PB_MAX:
            why.append(f"回调 {s['pullback'] * 100:.0f}%（要 ≤{PB_MAX * 100:.0f}%）")
    if s["days_since"] > MAX_AGE:
        why.append(f"确认日 {s['ci_day']} 距今 {s['days_since']} 个交易日")
    return {"leg": s["leg"], "ci_day": s["ci_day"], "prev_gain": s.get("prev_gain"),
            "pullback": s.get("pullback"), "days_since": s["days_since"],
            "fails": why, "ok": not why}


def hist_signals(series, dates, win=WIN, **kw):
    """历史信号回补：把每一个历史日都当「今天」，只喂它当时能看到的那些 K 线。

    这是 `sec_signal` 的 walk-forward 外壳，**判定本身完全复用同一个函数**——
    口径只有一份代码，回补出来的信号和盘中会出现的信号必然同源。

    注意 `win` 现在只是「至少要给多少根历史」的下限，**不再切窗口**：
    波次锚定在本轮止跌点上（`cycle_starts`），窗口长度不再影响「第几波」，
    所以直接用前缀就够，不必在 120 根上滑动（滑动反而会把止跌点切掉）。

    → [{...sec_signal 的字段...}]，按确认日升序；只保留 `days_since == 0`
    （即「当天刚确认」那一根），否则同一波会连着记 4 天。
    """
    out = []
    n = len(series)
    if n < win:
        return out
    for i in range(win - 1, n):
        s = sec_signal(series[:i + 1], dates[:i + 1], **kw)
        if s and s["days_since"] == 0:
            out.append(s)
    return out


# ---------------------------------------------------------------- 个股层
def _pct_rank(vals, x):
    """x 在 vals 里的分位（0~1，越大越靠前）。样本不足返 None。

    用**中位秩**（并列取中点），不是「≤ 计数 / n」：后者在全体相等时会给所有人 1.0，
    于是每只票都被判成「额占比最高」——整块候选会被自己的规则清空。
    板块内成分走势高度一致时（跟涨的普涨板）这是常态，不是极端情况。
    """
    v = [y for y in vals if y is not None]
    if len(v) < 3 or x is None:
        return None
    if max(v) == min(v):
        return 0.5
    lo = sum(1 for y in v if y < x)
    eq = sum(1 for y in v if y == x)
    return (lo + eq / 2.0) / len(v)


def stock_metrics(c, dates, prev_lo_day, prev_hi_day, entry_day, ma_n=10):
    """个股在「首波窗口 + 到入场日」的结构指标。数据不齐返回 None。

    只用入场日之前（含）的数据：`ret_in` 是入场日之后的收益，**仅用于事后跟踪，不参与打分**。
    """
    pos = {d: i for i, d in enumerate(dates)}
    if entry_day not in pos or prev_lo_day not in pos or prev_hi_day not in pos:
        return None
    ji, jl, jh = pos[entry_day], pos[prev_lo_day], pos[prev_hi_day]
    if not (jl < jh <= ji) or ji >= len(c):
        return None
    if c[jl] <= 0:
        return None
    g1 = c[jh] / c[jl] - 1
    peak = max(c[jl:ji + 1])
    dd = 1 - c[ji] / peak if peak else None
    ma = sum(c[max(0, ji - ma_n + 1):ji + 1]) / len(c[max(0, ji - ma_n + 1):ji + 1])
    return {"g1": g1, "dd": dd, "px": c[ji],
            "above_ma": bool(ma and c[ji] >= ma),
            "ma": round(ma, 3) if ma else None}


def score_of(pg1, pdd, psh):
    """结构分（0~100）。输入是板块内分位（0~1），缺项按中性 0.5 记。

    **打分不是「越强越好」**——这是实测出来的反直觉部分（7261 条个股记录，T+10 板块内超额）：

      额占比分位  前1/3 −0.72%（中位 −1.51%，胜率 39%）／后1/3 **+2.02%（中位 +1.17%，61%）**
                  → 成交额占比最高是**反指**，所以这里给低分位满分、高分位重罚
      回撤分位    抗跌前1/3 +0.23%／中1/3 **+1.22%**／后1/3 +0.58% → 中档最好，两端降
      首波涨幅    前1/3 +0.51%（中位 −0.92%）／后1/3 +0.77%（中位 +0.47%）
                  → 「涨得最多」不产生超额，不做正向加分（只避开最热那一小撮防追高）

    把反指写进规则是**先验约束**，不是已证实的 alpha：n 小、单一 120 日窗口，
    等真实台账跑 6 个月再回来调权重。
    """
    pg1 = 0.5 if pg1 is None else pg1
    pdd = 0.5 if pdd is None else pdd
    psh = 0.5 if psh is None else psh

    # 首波位置：中档满分，最热的扣一点（追高），最冷的只轻微扣（数据不支持重罚）
    if 0.40 <= pg1 <= 0.85:
        s1 = 1.0
    elif pg1 > 0.90:
        s1 = 0.7
    elif pg1 < 0.30:
        s1 = 0.85
    else:
        s1 = 0.9

    # 回调抗跌（pdd 大 = 更抗跌）：中档满分，两端降
    if 0.30 <= pdd <= 0.70:
        s2 = 1.0
    elif pdd > 0.90 or pdd < 0.15:
        s2 = 0.65
    else:
        s2 = 0.8

    # 额占比（反指）：低占比满分，高占比重罚
    if psh <= 0.50:
        s3 = 1.0
    elif psh <= 0.75:
        s3 = 0.8
    else:
        s3 = 0.4
    return round(W_G1 * s1 + W_DD * s2 + W_SHARE * s3, 1)


def pick_stocks(rows, keep=KEEP, min_member=MIN_MEMBER):
    """rows: [{code,name,g1,dd,share,ret_in,above_ma}] → (kept, excluded)。

    排除三档（都带原因）：
      · 首波涨幅垫底（分位 <0.33）—— 分档表：后 1/3 为 −1.10%
      · 回调最深（抗跌分位 <0.33）—— 同上
      · 放量滞涨（额占比 >0.80 且入场至今为负）—— R2 反指的直接形态
    """
    ok = [r for r in rows if r.get("g1") is not None]
    if len(ok) < min_member:
        return [], [{"code": r.get("code"), "name": r.get("name"),
                     "why": f"板块内可评估成分仅 {len(ok)} 只（<{min_member}），分位无意义"} for r in rows]

    g1s = [r["g1"] for r in ok]
    dds = [r.get("dd") for r in ok]
    shs = [r.get("share") for r in ok]
    kept, exc = [], []
    for r in ok:
        pg1 = _pct_rank(g1s, r["g1"])
        # dd 越小越抗跌 → 抗跌分位 = 1 - dd 分位
        pdd_raw = _pct_rank(dds, r.get("dd"))
        pdd = None if pdd_raw is None else 1 - pdd_raw
        psh = _pct_rank(shs, r.get("share"))
        r = dict(r, p_g1=pg1, p_dd=pdd, p_share=psh)
        r["score"] = score_of(pg1, pdd, psh)
        reasons = []
        if pg1 is not None and pg1 < 0.33:
            reasons.append("首波涨幅垫底（后 1/3 实测 −1.10%）")
        if pdd is not None and pdd < 0.33:
            reasons.append("回调最深（后 1/3 实测 −1.10%）")
        if psh is not None and psh > 0.80:
            reasons.append("成交额占比最高（反指：前 1/3 实测 −0.72%／胜率 39%）")
        if reasons:
            exc.append(dict(r, why="；".join(reasons)))
        else:
            kept.append(r)

    # 同分必须显式排序：score 是**档位分**（满分带宽很宽，5 只全 100 是常态）。
    # 只用 -score 排序时 Python 稳定排序会保留输入顺序 = TQ 返回的成分股顺序，
    # 等于「谁排前面谁入选」——看起来排过序，其实是随机的。
    # 同分次序：额占比低（反指最弱）→ 回撤最靠中 → 首波最靠中，与主分方向一致。
    def _tie(r):
        psh = r.get("p_share")
        pdd = r.get("p_dd")
        pg1 = r.get("p_g1")
        return (psh if psh is not None else 0.5,
                abs((pdd if pdd is not None else 0.5) - 0.5),
                abs((pg1 if pg1 is not None else 0.62) - 0.62))

    kept.sort(key=lambda x: (-x["score"], _tie(x)))
    if len(kept) > keep:
        exc.extend([dict(r, why=f"结构分排第 {i + keep + 1}，只取前 {keep} 只") for i, r in enumerate(kept[keep:])])
        kept = kept[:keep]
    # 露出手牌：同分几只、按什么次序定的（否则一排 100.0 看不出为什么是这 5 只）
    cnt = {}
    for r in kept:
        cnt[r["score"]] = cnt.get(r["score"], 0) + 1
    for i, r in enumerate(kept):
        r["tie"] = cnt.get(r["score"], 0)
        r["tie_rank"] = sum(1 for x in kept[:i] if x["score"] == r["score"]) + 1
    return kept, exc


# ---------------------------------------------------------------- 组装
def build(secs, member_k, codes_of, name_of_board, meta_of=None, keep=KEEP, asof=None):
    """把板块信号 + 个股数据拼成页面要的候选结构。

    secs: {board_code: {"name","dates","c","sig"}}
    member_k: {stock_code: {"name","dates","c","a"}}
    codes_of: board_code -> [stock_code]
    asof: 只在这些「历史回补」里用——按那一天的价格算「当时」的结构分与入场价。
          不传就是最新价（盘中口径）。
    """
    out = []
    for bcode, s in secs.items():
        sig = s.get("sig")
        if not sig:
            continue
        mem = codes_of(bcode) or []
        rows = []
        amt_tot = 0.0
        raw = []
        for code in mem:
            k = member_k.get(code)
            if not k:
                continue
            m = stock_metrics(k["c"], k["dates"], sig["prev_lo_day"], sig["prev_hi_day"], sig["ci_day"])
            if not m:
                continue
            a = k.get("a") or []
            pos = {d: i for i, d in enumerate(k["dates"])}
            jl, jh, ji = pos[sig["prev_lo_day"]], pos[sig["prev_hi_day"]], pos[sig["ci_day"]]
            amt = sum(a[jl:jh + 1]) if len(a) > jh else 0.0
            amt_tot += amt
            # 「now」的语义：盘中=最新价，历史回补（asof）=入场那天的收盘价。
            # 回补时若仍用 c[-1]，历史行会显示「至今 +80%」——那是把今天的价贴到几个月前的候选上。
            now = k["c"][-1] if k["c"] else None
            if asof:
                ea = pos.get(asof)
                now = k["c"][ea] if (ea is not None and ea < len(k["c"])) else None
            raw.append({"code": code, "name": k.get("name") or code, **m, "amt": amt,
                        "ret_in": (now / m["px"] - 1) if (m["px"] and now) else None,
                        "now": now,
                        "now_day": asof})
        for r in raw:
            r["share"] = (r["amt"] / amt_tot) if amt_tot else None
        kept, exc = pick_stocks(raw, keep=keep)
        meta = (meta_of or {}).get(bcode) or {}
        out.append({
            "board": bcode,
            "name": meta.get("name") or name_of_board(bcode),
            "main": meta.get("main"),
            "dir": meta.get("dir"),
            "sig": sig,
            "n_member": len(mem),
            "n_eval": len(raw),
            "picks": kept,
            "excluded": exc[:8],
            "comb_ret": (sum(x["ret_in"] for x in kept if x.get("ret_in") is not None)
                         / max(1, len([x for x in kept if x.get("ret_in") is not None]))
                         if kept else None),
        })
    out.sort(key=lambda x: (-len(x["picks"]), x["name"]))
    return out


def combo_forward(combo_picks, member_k, entry_day, horizon):
    """组合等权 T+h 收益（事后回算用）。缺数据返回 None。"""
    rs = []
    for p in combo_picks:
        k = member_k.get(p["code"])
        if not k:
            continue
        pos = {d: i for i, d in enumerate(k["dates"])}
        if entry_day not in pos:
            continue
        i = pos[entry_day]
        if i + horizon >= len(k["c"]) or k["c"][i] <= 0:
            continue
        rs.append(k["c"][i + horizon] / k["c"][i] - 1)
    if not rs:
        return None
    return sum(rs) / len(rs)


def safe(x, nd=4):
    if x is None:
        return None
    if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
        return None
    return round(x, nd)


# ---------------------------------------------------------------- 历史回补成台账
def fwd_ret(k, day, h):
    """个股/板块从 day 起 h 个交易日后的收益。数据不够给 None，不拿 0 顶。"""
    if not k:
        return None
    dates, c = k.get("dates") or [], k.get("c") or []
    if h <= 0 or not dates:
        return None
    try:
        i = dates.index(day)
    except ValueError:
        return None
    if i + h >= len(c) or not c[i] or c[i] <= 0:
        return None
    return c[i + h] / c[i] - 1


def backfill_rows(secs, member_k, codes_of, name_of_board, meta_of=None,
                  horizons=(1, 3, 5, 10), win=WIN, keep=KEEP, sigs=None):
    """把长历史直接回补成台账行——**不需要逐日积累**。

    对每个板块的每条历史信号：用当时那 win 根判（`hist_signals`，与盘中同一函数）、
    用当时的价格选（`build(asof=确认日)`）、再用真实后续 K 线回算 T+h。

    `sigs` 可传 {board: [sig,...]} 跳过内部重算（按年分批时用，避免重复 walk-forward）。

    ⚠ 成分股用的是**今天的**成分表（TQ 只给当前成分），所以：
      · 后上市的票天然取不到当时价 → 自动排除（这点是安全的）；
      · 期间调入/调出的票会造成幸存者偏差 → 页面必须写明「这是结构演示，不是策略业绩」。
    """
    rows = []
    for bcode, s in secs.items():
        dates, c = s.get("dates") or [], s.get("c") or []
        name = s.get("name") or name_of_board(bcode)
        meta = (meta_of or {}).get(bcode) or {}
        slist = sigs.get(bcode) if sigs is not None else hist_signals(c, dates, win=win)
        for sig in (slist or []):
            day = sig["ci_day"]
            boards = build({bcode: {"name": name, "dates": dates, "c": c, "sig": sig}},
                           member_k, codes_of, name_of_board, meta_of=meta_of,
                           keep=keep, asof=day)
            if not boards:
                continue
            b = boards[0]
            picks = []
            for p in b["picks"]:
                k = member_k.get(p["code"]) or {}
                pr = {"code": p["code"], "name": p["name"], "px": p["px"],
                      "score": p["score"], "now": (k.get("c") or [None])[-1]}
                for h in horizons:
                    pr[f"r{h}"] = safe(fwd_ret(k, day, h))
                picks.append(pr)
            if not picks:
                continue
            rec = {"day": day, "board": bcode, "name": name,
                   "main": meta.get("main"), "dir": meta.get("dir"),
                   "leg": sig["leg"], "prev_gain": sig["prev_gain"],
                   "pullback": sig["pullback"], "strong": bool(sig.get("strong")),
                   "strong_tag": "强" if sig.get("strong") else "次强",
                   "cycle_day": sig.get("cycle_day"), "relay": sig.get("relay"),
                   "trend": sig.get("trend"), "trend_dd": sig.get("trend_dd"),
                   "n": len(picks), "picks": picks}
            # 板块口径（指数自己的后续走势）
            for h in horizons:
                rec[f"br{h}"] = safe(fwd_ret(s, day, h))
            # 组合口径（等权入选票）
            for h in horizons:
                v = [p[f"r{h}"] for p in picks if p.get(f"r{h}") is not None]
                rec[f"cr{h}"] = safe(sum(v) / len(v)) if v else None
            bx = fwd_ret({"dates": dates, "c": c}, day, len(c) - 1 - dates.index(day)) if day in dates else None
            rec["bx"] = safe(bx)
            cv = [p["now"] / p["px"] - 1 for p in picks
                  if p.get("now") and p.get("px")]
            rec["cx"] = safe(sum(cv) / len(cv)) if cv else None
            rec["n_missing"] = len(picks) - len(cv)
            rows.append(rec)
    rows.sort(key=lambda x: (x["day"], x["name"] or ""))
    return rows


def aggregate(rows, horizons=(1, 3, 5, 10), by_main_n=1):
    """台账行 → 分周期 / 分主线 / 分年份 / 分波次的统计。

    全部用**组合口径**（cr*，等权入选票），因为那才是「按这套规则买进去」的结果；
    板块口径（br*）另给一列做对照，避免把「板块涨了」误读成「选股选对了」。
    """
    def agg(vals):
        v = [x for x in vals if x is not None]
        if not v:
            return None
        sv = sorted(v)
        return {"n": len(v), "mean": round(sum(v) / len(v) * 100, 2),
                "med": round(sv[len(sv) // 2] * 100, 2),
                "win": round(sum(1 for x in v if x > 0) / len(v) * 100, 1)}

    days = sorted({r["day"] for r in rows})
    out = {"n_rows": len(rows), "n_days": len(days),
           "d0": days[0] if days else None, "d1": days[-1] if days else None,
           "by_h": {}, "by_board_h": {}, "by_year": {}, "by_stage": {}, "by_main": []}
    for h in horizons:
        out["by_h"][str(h)] = agg([r.get(f"cr{h}") for r in rows])
        out["by_board_h"][str(h)] = agg([r.get(f"br{h}") for r in rows])
    out["to_now"] = agg([r.get("cx") for r in rows])
    out["board_to_now"] = agg([r.get("bx") for r in rows])

    for r in rows:
        y = (r["day"] or "")[:4]
        out["by_year"].setdefault(y, []).append(r)
        st = "首波强" if r.get("strong") else "首波次强"
        out["by_stage"].setdefault(st, []).append(r)
    for y, rs in list(out["by_year"].items()):
        out["by_year"][y] = {"n": len(rs), **{f"c{h}": agg([r.get(f"cr{h}") for r in rs])
                                              for h in horizons}}
    for st, rs in list(out["by_stage"].items()):
        out["by_stage"][st] = {"n": len(rs), **{f"c{h}": agg([r.get(f"cr{h}") for r in rs])
                                                for h in horizons}}

    # 主线聚合：同一条主线下可能多个板块、多次信号
    bym = {}
    for r in rows:
        m = r.get("main") or "未归并"
        bym.setdefault(m, []).append(r)
    out["by_main"] = [
        {"main": m, "n": len(rs), "boards": len({r["board"] for r in rs}),
         "last_day": max(r["day"] for r in rs),
         "first_day": min(r["day"] for r in rs),
         **{f"c{h}": agg([r.get(f"cr{h}") for r in rs]) for h in horizons}}
        for m, rs in sorted(bym.items(), key=lambda kv: -len(kv[1]))
        if len(rs) >= by_main_n
    ]
    return out


# ---------------------------------------------------------------- 台账跟踪
def track(log, kmap, horizons=(1, 3, 5, 10), limit=40, keep_days=40, cur_px=None):
    """台账回算。→ {"days","d0","d1","n_sig","n_alive","stat","rows"}

    log:    {数据日: [{"board","name","main","picks":[{"code","name","px"}]}]}
    kmap:   {board_code: {"dates":[…], "c":[…]}}  ← 板块历史（算信号本体的 T+h）
    cur_px: {stock_code: 最新价}  ← 只有「今天还在候选池里」的票有，缺的显式留 None

    **为什么主口径是板块而不是组合**：板块指数历史一直在内存里（410 个 120 日），
    个股 K 只对当日候选取。用组合做主口径，就会出现「历史信号算不出来 → 显示 0%」这种
    看起来像没跌的假数据。个股只在「当前还能取到价」时给「至今」，取不到就 None（页面显示 —）。
    """
    days = sorted(k for k in log if k)
    days = days[-keep_days:]
    rows = []
    for d in days:
        for e in (log.get(d) or []):
            b = e.get("board")
            k = kmap.get(b) or {}
            ds = k.get("dates") or []
            c = k.get("c") or []
            px0 = None
            if ds and c and d in ds:
                i = ds.index(d)
                px0 = c[i]
            rec = {"day": d, "board": b, "name": e.get("name"), "main": e.get("main"),
                   "n_pick": len(e.get("picks") or []), "px0": px0}
            # 信号本体（板块口径）的 T+h；数据不够给 None，不给 0
            i = ds.index(d) if (ds and d in ds) else None
            for h in horizons:
                rec[f"r{h}"] = (c[i + h] / c[i] - 1) if (i is not None and px0 and i + h < len(c)) else None
            rec["ret_to_now"] = (c[-1] / px0 - 1) if (px0 and c) else None
            rec["bars"] = (len(c) - 1 - i) if i is not None else None
            picks = []
            for p in (e.get("picks") or []):
                ck_ = p.get("px")
                now = (cur_px or {}).get(p.get("code"), p.get("now"))
                picks.append({"code": p.get("code"), "name": p.get("name"),
                              "px": ck_, "now": now,
                              "ret": (now / ck_ - 1) if (ck_ and now) else None})
            rec["picks"] = picks
            rets = [x["ret"] for x in picks if x["ret"] is not None]
            rec["comb_now"] = (sum(rets) / len(rets)) if rets else None
            rec["comb_missing"] = len(picks) - len(rets)
            rows.append(rec)

    rows.sort(key=lambda x: (x["day"], x["name"] or ""), reverse=True)

    def agg(h):
        v = [r[f"r{h}"] for r in rows if r.get(f"r{h}") is not None]
        if not v:
            return None
        return {"n": len(v), "mean": round(sum(v) / len(v) * 100, 2),
                "win": round(sum(1 for x in v if x > 0) / len(v) * 100, 1),
                "med": round(sorted(v)[len(v) // 2] * 100, 2)}

    # 只统计「已经有下一根 bar」的入场日：入场日 == 数据日时 ret 恒为 0，
    # 把它算进均值会把「还没开始跟踪」显示成 0%（看起来像没动），胜率还会被判成 0/1。
    combos = [r["comb_now"] for r in rows
              if r.get("comb_now") is not None and (r.get("bars") or 0) > 0]
    pending = sum(1 for r in rows
                  if r.get("comb_now") is not None and (r.get("bars") or 0) == 0)
    alive = sum(1 for r in rows if (r.get("bars") or 0) <= 10)
    stat = {"n_sig": len(rows), "n_alive": alive, "comb_pending": pending,
            "comb": ({"n": len(combos), "mean": round(sum(combos) / len(combos) * 100, 2),
                      "win": round(sum(1 for x in combos if x > 0) / len(combos) * 100, 1)}
                     if combos else None)}
    for h in horizons:
        stat[f"t{h}"] = agg(h)
    return {"days": len(days), "d0": days[0] if days else None, "d1": days[-1] if days else None,
            "n_sig": len(rows), "n_alive": alive, "stat": stat, "rows": rows[:limit],
            "n_rows": len(rows)}
