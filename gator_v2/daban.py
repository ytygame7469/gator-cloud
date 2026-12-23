# -*- coding: utf-8 -*-
"""打板专项（m32）与断板锚的纯计算层 —— 不联网、不读全局，全部可单测。

两块内容：
  ① 断板质量 Q / 衰减 / 主线修正分  —— 断板票「只给否决权与修正权，永不给入选权」
  ② 首板打分卡 + 一进二情形 + 30 日节点 —— 「宽松全记」模式：只做否决，分数只用于排序

为什么断板要单独算 Q：断板是个**中性事件**，只说明"今天没封住"，不说明强弱。
「高位断板」既可能是最强蓄势（缩量红盘），也可能是最强退潮（放量收绿），
同一个状态名，Q 能差 70 分。所以**状态不承载方向，Q 才承载方向**。
"""
import math

from gator_v2.ledger import limit_pct

# ---------------- 断板质量 ----------------


def _f(v, d=0.0):
    try:
        if v is None:
            return d
        return float(v)
    except Exception:
        return d


def anchor_q(row_last, q, prog=1.0):
    """断板质量分 Q（0~100）。row_last=最近涨停日台账行，q=今日实时行情。

    Q = 40·A(收盘强度) + 25·B(量能结构) + 20·C(盘中承接) + 15·D(身位确认)
    收红放量是换手、收绿放量是出货 —— 所以 B 项按涨跌分两套档位，不能共用。

    `prog` 是盘中成交进度（0~1）：q.amount 是**到此刻**的累计额，而 amt_ma5 是**全天**均额，
    不折算会把 10:40 的半天量和全天量相比。这也是为什么盘中量比必须先折算。
    """
    pc0 = _f(q.get("last_close"))
    pr0 = _f(q.get("price") or q.get("close"))
    pct = round((pr0 / pc0 - 1) * 100, 2) if (pc0 and pr0) else _f(q.get("pct"))
    hi, lo, cl = _f(q.get("high")), _f(q.get("low")), pr0
    amt = _f(q.get("amount"))
    ma5amt = _f(row_last.get("amt_ma5"))
    lbc = int(_f(row_last.get("lbc"), 1) or 1)
    lp = limit_pct(q.get("code") or row_last.get("c"), q.get("name") or row_last.get("n"))

    # —— 硬否决（优先于加总）——
    if pct <= -(lp - 0.3):                       # 跌停/一字跌停
        return {"q": 0.0, "level": "D", "parts": {"A": 0, "B": 0, "C": 0, "D": 0},
                "note": "跌停，情绪锚资格清零"}

    # A 收盘强度 40
    if pct <= -7:
        A = 0.0
    elif pct <= 0:
        A = 20.0 * (pct + 7) / 7
    elif pct < 5:
        A = 20.0 + 20.0 * pct / 5
    else:
        A = 40.0

    # B 量能结构 25（vr = 折算后的今日额 / 前5日均额）
    amt_adj = amt / max(float(prog or 1.0), 0.2)
    vr = (amt_adj / ma5amt) if (amt and ma5amt) else None
    if vr is None:
        B = 12.0                                  # 缺数据给中性分，不许当满分也不许当 0
    elif pct > 0:
        B = 25.0 if vr <= 0.8 else 20.0 if vr <= 1.2 else 14.0 if vr <= 2 else 8.0
    else:
        B = 22.0 if vr <= 0.7 else 16.0 if vr <= 1.0 else 8.0 if vr <= 1.5 else 0.0

    # C 盘中承接 20（收在日内什么位置）
    rng = hi - lo
    cp = 0.5 if rng <= 1e-9 else max(0.0, min(1.0, (cl - lo) / rng))
    C = 20.0 * cp
    if pct <= -7:
        C = min(C, 8.0)

    # D 身位确认 15（只证明"这不是无名票"，不加权方向）
    D = 15.0 * min(lbc, 6) / 6

    qv = A + B + C + D
    # 关键位否决：破最近涨停日最低价 或 (破 MA5 且收绿)
    key_low = _f(row_last.get("l"))
    ma5_now = _f(q.get("ma5"))
    brk = False
    if key_low and cl and cl < key_low:
        brk = True
    if ma5_now and cl and cl < ma5_now and pct < 0:
        brk = True
    if brk:
        qv = min(qv, 15.0) if pct <= 0 else min(qv, 25.0)

    qv = round(max(0.0, min(100.0, qv)), 1)
    lvl = ("S" if qv >= 80 else "A" if qv >= 65 else "B" if qv >= 50
           else "C" if qv >= 35 else "D")
    note = {"S": "弱转强蓄势", "A": "强承接", "B": "中性换手",
            "C": "走弱", "D": "退潮确认"}[lvl]
    if brk:
        note += "·破关键位"
    return {"q": qv, "level": lvl, "parts": {"A": round(A, 1), "B": round(B, 1),
                                             "C": round(C, 1), "D": round(D, 1)},
            "vr": round(vr, 2) if vr else None, "cp": round(cp, 2), "brk": brk,
            "note": note}


def anchor_decay(td):
    """断板第 N 个交易日的权重（td = 距最后涨停日的交易日数）。

    **时间驱动，不是走势驱动。** 只要还看走势，就永远有理由"它没破位，再等等"——
    这正是续命的心理机制。

    td=1 是断板当日（通常在炸板池里，还看得见）；td=2 是断板次日，**这天它才真正从
    所有池子里消失**，也是锚最该说话的时点，所以同样给满权重，之后才衰减。
    """
    td = int(_f(td, 1))
    return 1.0 if td <= 2 else 0.6 if td == 3 else 0.3 if td == 4 else 0.0


def anchor_adj(q, lbc, td):
    """把断板锚折算成主线分的**修正值**（-6 ~ +6）。

    刻意不用"新增一个 15 分维度"：加新维度等于给断板票开了一条正向通道，
    最容易演变成"一只票撑一条主线"。这里只是修正，能把 A 打到 C，抬不起不存在的线。
    """
    d = anchor_decay(td)
    if d <= 0:
        return 0.0, 0.0
    pos = min(int(_f(lbc, 1) or 1), 7) / 7.0      # 身位：板越高话语权越大
    strength = (q / 100.0) * (0.6 + 0.4 * pos)    # 强锚也需要身位背书
    adj = 6.0 * max(-1.0, min(1.0, (strength - 0.5) * 2)) * d
    return round(adj, 1), round(strength, 3)


def fill_anchors(anchors, lines, hy_key="hy"):
    """把断板锚挂到主线上，**每条线最多 1 主锚**（单一来源原则，防一票多计分）。

    匹配顺序：①锚的行业 == 线的细分行业(subs 的 key) ②锚的行业出现在线的 subs 里。
    多个候选时取锚分最高的一只；一条锚只能挂一条线（挂分最高的那条）。
    """
    if not anchors or not lines:
        return {}
    cand = sorted(anchors, key=lambda a: -(a.get("q") or 0))
    out, taken = {}, set()
    for ln in lines:
        subs = set((ln.get("subs") or {}).keys())
        theme = str(ln.get("theme") or "")
        best = None
        for a in cand:
            if a.get("code") in taken:
                continue
            hy = str(a.get(hy_key) or "")
            if not hy:
                continue
            if hy in subs or hy in theme or any(hy in s or s in hy for s in subs):
                best = a
                break
        if best:
            taken.add(best.get("code"))
            out[ln.get("theme")] = best
    return out


# ---------------- 首板打分卡（宽松模式：只做否决 + 排序） ----------------

VETO = [
    ("ST", lambda r: "ST" in str(r.get("n") or "").upper()),
    ("北交所", lambda r: str(r.get("c") or "").startswith(("8", "4", "9"))),
    ("成交额不足2亿", lambda r: _f(r.get("amount")) < 2e8),
    ("流通市值<15亿", lambda r: 0 < _f(r.get("ltsz")) < 15e8),
    ("流通市值>250亿", lambda r: _f(r.get("ltsz")) > 250e8),
    ("股价<3元", lambda r: 0 < _f(r.get("cl")) < 3),
    ("炸板≥4次", lambda r: int(_f(r.get("zbc"))) >= 4),
    # —— 位置否决（按 TQ 历史K线核对，不是按分数）——
    # 用户原话「很多都是涨上去很多了，没法追」：一个封得再漂亮的板，
    # 20 日已经涨了 50% 也不该进池子——追进去的是别人的利润。
    ("20日已涨超50%", lambda r: (_f(r.get("chg20"), -99)) > 50),
    # 位置否决改成 60 日口径，且**必须带涨幅条件**：
    # 只有「在 60 日最高位」这一条会把芒果超媒 8-31 那个首板否掉——
    # 那天它 60 日分位正好 100%（突破创新高），但 60 日涨幅只有 +1.9%。
    ("已在60日最高位且涨幅过大",
     lambda r: _f(r.get("pos_pct"), 0) >= 0.97 and _f(r.get("chg60"), -99) >= 55),
]


def veto_reasons(r):
    return [name for name, fn in VETO if _safe(fn, r)]


def _safe(fn, r):
    try:
        return bool(fn(r))
    except Exception:
        return False


def _t_fbt(fbt):
    """东财 fbt 是 HHMMSS 整数（93500 = 09:35:00）→ 距开盘分钟数。"""
    try:
        v = int(fbt or 0)
    except Exception:
        return None
    if v <= 0:
        return None
    hh, mm = v // 10000, (v // 100) % 100
    return max(0, hh * 60 + mm - 570)


def score_first_board(r, sec_zt_n=1, sec_first=False):
    """首板质量分（0~100）。**宽松模式：分数只用于排序，不做入池门槛。**

    r 是台账行（含 cl/o/h/l/amt/ltsz/hs/zbc/fbt/lbt/fund/vr 等）。
    8 维：封板时间 20 / 炸板 15 / 封单 15 / 换手 10 / 量比 8 / 市值 10 / 地位+题材 15 / 板型 7
    """
    t_fbt = _t_fbt(r.get("fbt"))
    t_lbt = _t_fbt(r.get("lbt"))
    zbc = int(_f(r.get("zbc")))
    ltsz = _f(r.get("ltsz"))
    amt = _f(r.get("amount"))
    fund = _f(r.get("fund"))
    hs = _f(r.get("hs"))
    lp = limit_pct(r.get("c"), r.get("n"))
    is20 = lp >= 20
    p = {}

    # ① 封板时间 20
    if t_fbt is None:
        p["time"] = 8.0
    elif t_fbt <= 5:
        p["time"] = 20.0
    elif t_fbt <= 30:
        p["time"] = 17.0
    elif t_fbt <= 60:
        p["time"] = 13.0
    elif t_fbt <= 180:
        p["time"] = 8.0
    elif t_fbt <= 270:
        p["time"] = 4.0
    else:
        p["time"] = 0.0
    if t_fbt is not None and t_lbt is not None and (t_lbt - t_fbt) > 120:
        p["time"] = max(0.0, p["time"] - 3)

    # ② 炸板 15
    p["zbc"] = 15.0 if zbc == 0 else 9.0 if zbc == 1 else 4.0 if zbc == 2 else 1.0 if zbc == 3 else 0.0

    # ③ 封单 15（双轨：小市值看占流通比，大市值看占成交比）
    # 注意：seal_val 是**展示值**（占比百分数），绝不能留在 p 里参与 sum——
    # 它会被当成加分项（封单占流通 50% 就直接 +50 分，总分顶到 100 满天飞）。
    seal_val = 0.0
    if ltsz and ltsz <= 100e8:
        s = fund / ltsz if ltsz else 0
        p["seal"] = (15.0 if s >= 0.025 else 12.0 if s >= 0.015 else
                     8.0 if s >= 0.008 else 4.0 if s >= 0.004 else 0.0)
        seal_val = round(s * 100, 2)
    else:
        q_ = fund / amt if amt else 0
        p["seal"] = 15.0 if q_ >= 0.25 else 11.0 if q_ >= 0.15 else 6.0 if q_ >= 0.08 else 0.0
        seal_val = round(q_ * 100, 2)

    # ④ 换手 10
    if is20:
        p["hs"] = (10.0 if 8 <= hs <= 25 else 7.0 if 25 < hs <= 40 else
                   6.0 if 4 <= hs < 8 else 3.0 if 40 < hs <= 55 else 0.0)
    else:
        p["hs"] = (10.0 if 5 <= hs <= 15 else 8.0 if 15 < hs <= 25 else
                   7.0 if 3 <= hs < 5 else 4.0 if 25 < hs <= 35 else
                   2.0 if hs < 3 else 0.0)

    # ⑤ 量比 8
    vr = r.get("vr")
    if vr is None:
        p["vr"] = 4.0
    else:
        vr = _f(vr)
        p["vr"] = (8.0 if 2 <= vr <= 5 else 6.0 if 5 < vr <= 8 else
                   5.0 if 1.5 <= vr < 2 else 3.0 if 8 < vr <= 12 else
                   1.0 if 12 < vr <= 20 else 0.0)

    # ⑥ 市值 10
    yi = ltsz / 1e8 if ltsz else 0
    p["sz"] = (10.0 if 20 <= yi <= 60 else 8.0 if 60 < yi <= 100 else
               6.0 if 100 < yi <= 150 else 4.0 if 15 <= yi < 20 else
               3.0 if 150 < yi <= 250 else 0.0) if yi else 5.0

    # ⑦ 板内地位 + 题材 15
    base = 10.0 if sec_first and sec_zt_n >= 3 else 7.0 if sec_first and sec_zt_n == 2 \
        else 5.0 if 2 <= sec_zt_n <= 3 else 4.0
    theme = 5.0 if sec_zt_n >= 3 else 3.0 if sec_zt_n == 2 else 1.0
    p["pos"] = round(base + theme, 1)

    # ⑧ 板型 7
    o, h, l, cl = _f(r.get("o")), _f(r.get("h")), _f(r.get("l")), _f(r.get("cl"))
    amp = (h - l) / o * 100 if o else 0
    one_word = abs(h - l) < 0.005 and o == h
    if one_word:
        p["type"] = 5.0
    elif zbc == 0 and amp < (lp - 2):
        p["type"] = 7.0
    elif zbc == 1:
        p["type"] = 6.0
    elif amp > 15:
        p["type"] = 4.0
    elif 1 <= zbc <= 3:
        p["type"] = 3.0
    else:
        p["type"] = 1.0 if (t_lbt and t_lbt > 240) else 5.0

    total = sum(p.values())
    # 修正项
    if zbc >= 1 and t_lbt and t_lbt > 240:
        total -= 3
    total = round(max(0.0, min(100.0, total)), 1)

    # 宽松模式：只有绝对弱/绝对强两个标签，用来排序和分层看，不用来卡名单
    band = "强" if total >= 70 else "中" if total >= 55 else "弱"
    return {"score": total, "band": band, "parts": {k: round(v, 1) for k, v in p.items()},
            "seal_val": seal_val, "t_fbt": t_fbt, "one_word": one_word}


# ---------------- 位置体检（拿 TQ 历史K线核对：这票是不是已经涨太多了） ----------------


def position_check(ser, i=None, lp=10):
    """位置体检（**60 日口径**）：首板再强，位置太高也追不了。

    用户原话：「很多都是涨上去很多了啊，没法追啊」→ 随后明确「改看 60 天的位置吧」。
    60 日比 250 日更贴合打板的实际周期：炒作的记忆窗口就是两三个月，
    一年前的价格对现在的套牢盘几乎没有意义。

    **分位高本身不等于高位**——这是最容易犯的错。突破创新高的那一天，
    60 日分位必然是 100%、距高必然是 0%，可它恰恰是最好的买点。
    芒果超媒 8-31 首板当天实测：60 日分位 100%、距 60 日高 0%，
    但 60 日涨幅只有 **+1.9%**、MA60 乖离 +10.5%（启动前它还在跌）——
    此后一路涨到 27.12（+91.7%）。拿「分位 100%」判它高位，
    等于把整段行情的第一天筛掉。所以：

      · 分位（pos60）只用来区分「区间中下部 low」和「区间上沿 brk」
      · **方向由涨幅决定**（c20 / c60 / bias60）

    四档：
      low   低位·可做        —— 区间中下部，还没启动
      brk   突破新高·第一波  —— 位置在上沿但涨幅温和，正是「第一时间」
      mid   偏高·只做回踩     —— 已经涨了一波，追高不划算，等回调
      high  过高·不追        —— 涨幅/乖离过大，涨停也是别人的利润
    """
    cl = [x for x in (ser.get("c") or []) if x]
    n = len(cl)
    if n < 6:
        return {"ok": False, "why": "K线不足 6 日"}
    i = (n - 1) if i is None else min(i, n - 1)
    cur = cl[i]

    def chg(k):
        j = i - k
        if j < 0 or not cl[j]:
            return None
        return round((cur / cl[j] - 1) * 100, 2)

    # —— 60 日口径（主）——
    w60 = cl[max(0, i - 59):i + 1]
    lo60, hi60 = min(w60), max(w60)
    pos60 = round((cur - lo60) / (hi60 - lo60), 3) if hi60 > lo60 else 0.5
    from_high = round((cur / hi60 - 1) * 100, 2) if hi60 else None
    ma60 = sum(w60) / len(w60) if w60 else None
    bias60 = round((cur / ma60 - 1) * 100, 2) if ma60 else None
    # —— 250 日分位只作参照，不参与任何判定（页面并列展示用）——
    w250 = cl[max(0, i - 249):i + 1]
    lo250, hi250 = min(w250), max(w250)
    pos250 = round((cur - lo250) / (hi250 - lo250), 3) if hi250 > lo250 else 0.5

    lu20 = 0
    for k in range(max(1, i - 19), i + 1):
        if cl[k - 1] and (cl[k] / cl[k - 1] - 1) * 100 >= 9.5:
            lu20 += 1

    c20, c60 = chg(20), chg(60)
    # 20cm 票的乖离天然大一倍：芒果首板当天 bias60 就已 +10.5%，
    # 二板时 +32%，拿 10cm 的阈值（22%）去卡会把第一波当天就判成"偏高"。
    wide = _f(lp, 10) >= 18
    hot = ((c20 is not None and c20 >= 60)
           or (c60 is not None and c60 >= 70)
           or (bias60 is not None and bias60 >= (50 if wide else 32))
           or (pos60 >= 0.97 and (c60 is not None and c60 >= 55)))
    mid = ((c20 is not None and c20 >= 30)
           or (c60 is not None and c60 >= 38)
           or (bias60 is not None and bias60 >= (40 if wide else 22)))
    # brk 要求「20 日内确实有过涨停」：横盘一年的票今天涨 3% 创个新高，
    # 分位也是 1.0，但那不是启动，只是噪声。
    brk = (pos60 >= 0.90) and lu20 >= 1 and not hot and not mid
    if hot:
        level, tag = "high", "位置过高·不追"
    elif mid:
        level, tag = "mid", "位置偏高·只做回踩"
    elif brk:
        level, tag = "brk", "突破新高·第一波"
    else:
        level, tag = "low", "低位·可做"

    why = []
    if c20 is not None:
        why.append(f"20日{c20:+.0f}%")
    if c60 is not None:
        why.append(f"60日{c60:+.0f}%")
    why.append(f"60日分位{pos60 * 100:.0f}%")
    if from_high is not None:
        why.append(f"距高{from_high:+.1f}%")
    if bias60 is not None:
        why.append(f"乖离{bias60:+.0f}%")
    if lu20:
        why.append(f"20日{lu20}涨停")
    return {"ok": True, "chg5": chg(5), "chg10": chg(10), "chg20": c20, "chg60": c60,
            "pos_pct": pos60, "pos60": pos60, "pos250": pos250,
            "lo60": round(lo60, 2), "hi60": round(hi60, 2),
            "from_high": from_high, "bias60": bias60, "lu20": lu20,
            "level": level, "tag": tag, "why": "、".join(why),
            "closes": n}


# ---------------- 90 日全部压力与支撑 ----------------

LEVEL_KIND_ORDER = ("90日高", "90日低", "60日高", "60日低", "30日高", "30日低",
                    "前高", "前低", "密集区", "缺口", "整数关", "MA10", "MA20", "MA60")


def levels_90(ser, i=None, price=None, n=90, top=4):
    """90 日**全部**压力与支撑位（用户原话：「90天的全部压力与支撑」）。

    区分于只给一个「最近压力」：用户要的是「上方还有几道梁、下方还有几层托」——
    因为这决定两件事：上涨还有多少空间（几道梁就几道坎），
    以及跌破哪一层才叫真破了（下面的托一层层接不住才是趋势坏了）。

    五类来源，合并后按距离排序：
      ① 区间极值  90/60/30 日的最高最低（真实高低价，不是收盘）
      ② 摆动点    左右各 3 根的局部极值（前高/前低），90 日内反复出现的位置
      ③ 密集区    90 日成交额按价格分 40 档加权，权重超均值 1.6 倍的峰
                  —— 这是真正的「套牢盘/承接盘」所在，不是几何点位
      ④ 缺口      未回补的跳空缺口上下沿
      ⑤ 均线/整数  MA10/20/60 与按价格量级选的整数关口

    每个位置都带 `touch`（90 日内收盘落在 ±1.2% 内的天数）：
    **没被触碰过的点位只是几何，被反复触碰过的才是真的压力/支撑。**
    """
    cl = ser.get("c") or []
    N = len(cl)
    if N < 15:
        return {"ok": False, "why": "K线不足 15 日"}
    H = ser.get("h") or cl
    L = ser.get("l") or cl
    A = ser.get("a") or []
    i = (N - 1) if i is None else min(i, N - 1)
    cur = _f(price) or cl[i]
    s = max(0, i - n + 1)
    C, HH, LL = cl[s:i + 1], H[s:i + 1], L[s:i + 1]
    AA = A[s:i + 1] if len(A) >= i + 1 else []
    m = len(C)
    cand = []

    def add(px, kind):
        try:
            px = float(px)
        except Exception:
            return
        if px > 0:
            cand.append((round(px, 3), kind))

    # ① 区间极值
    add(max(HH), "90日高")
    add(min(LL), "90日低")
    for k, hi_lab, lo_lab in ((60, "60日高", "60日低"), (30, "30日高", "30日低")):
        if m >= k:
            add(max(HH[-k:]), hi_lab)
            add(min(LL[-k:]), lo_lab)
    # ② 摆动点（左右各 3 根）
    for j in range(3, m - 3):
        win_h = HH[j - 3:j + 4]
        win_l = LL[j - 3:j + 4]
        if HH[j] >= max(win_h):
            add(HH[j], "前高")
        if LL[j] <= min(win_l):
            add(LL[j], "前低")
    # ③ 密集成交区（成交额加权）
    if any(x for x in AA if x):
        lo_, hi_ = min(LL), max(HH)
        if hi_ > lo_:
            B = 40
            bins = [0.0] * B
            for j in range(m):
                mid = ((HH[j] + LL[j] + C[j]) / 3.0) if (HH[j] and LL[j]) else C[j]
                b = max(0, min(B - 1, int((mid - lo_) / (hi_ - lo_) * B)))
                bins[b] += _f(AA[j]) or 1.0
            avg = sum(bins) / B if sum(bins) else 0
            for b in range(1, B - 1):
                if (bins[b] >= bins[b - 1] and bins[b] >= bins[b + 1]
                        and avg and bins[b] > avg * 1.6):
                    add(lo_ + (b + 0.5) * (hi_ - lo_) / B, "密集区")
    # ④ 未回补缺口
    for j in range(1, m):
        if LL[j] and HH[j - 1] and LL[j] > HH[j - 1] * 1.005:      # 向上跳空
            filled = any((LL[x] or 1e9) <= HH[j - 1] for x in range(j + 1, m))
            if not filled:
                add(HH[j - 1], "缺口")
        if HH[j] and LL[j - 1] and HH[j] < LL[j - 1] * 0.995:      # 向下跳空
            filled = any((HH[x] or 0) >= LL[j - 1] for x in range(j + 1, m))
            if not filled:
                add(LL[j - 1], "缺口")
    # ⑤ 均线 + 整数关
    for k, lab in ((10, "MA10"), (20, "MA20"), (60, "MA60")):
        if i + 1 >= k:
            add(sum(cl[i - k + 1:i + 1]) / k, lab)
    step = 0.5 if cur < 10 else 1.0 if cur < 50 else 5.0 if cur < 200 else 10.0
    base = math.floor(cur / step) * step
    add(base, "整数关")
    add(base + step, "整数关")

    # 合并近似价位（0.8% 内视为同一道），保留更极端的那个价
    cand.sort(key=lambda x: -x[0])
    merged = []
    for px, kind in cand:
        if merged and abs(merged[-1]["px"] / px - 1) <= 0.008:
            if kind not in merged[-1]["kinds"]:
                merged[-1]["kinds"].append(kind)
        else:
            merged.append({"px": px, "kinds": [kind]})
    res, sup = [], []
    for it in merged:
        px = it["px"]
        d = (px / cur - 1) * 100 if cur else 0
        touch = sum(1 for j in range(m) if C[j] and abs(C[j] / px - 1) <= 0.012)
        item = {"px": round(px * 1.0, 3), "dist": round(d, 1),
                "kinds": it["kinds"][:3], "touch": touch}
        if d >= 0.3:
            res.append(item)
        elif d <= -0.3:
            sup.append(item)
    # 压力由近及远（升序），支撑由近及远（降序）——「由近及远」是用户看盘的顺序
    res.sort(key=lambda x: x["dist"])
    sup.sort(key=lambda x: -x["dist"])
    hh90, ll90 = max(HH), min(LL)
    return {"ok": True, "cur": round(cur, 3), "n": m,
            "hi90": round(hh90, 2), "lo90": round(ll90, 2),
            "pos90": round((cur - ll90) / (hh90 - ll90), 3) if hh90 > ll90 else 0.5,
            "res": res[:top], "sup": sup[:top],
            "res_n": len(res), "sup_n": len(sup),
            "note": f"上方 {len(res)} 道压力、下方 {len(sup)} 道支撑（90 日）"}


# ---------------- 波次结构：第一波 → 回调 → 第二波 ----------------

WAVE_OPP = {"A": "第一波第一时间", "B1": "第一波回调·等第二波启动",
            "B2": "第二波启动初期"}
WAVE_RANK = {"A": 0, "B1": 1, "B2": 2}


def _zag(cl, H, L, j0, j1, thr):
    """从 j0 起向上做 ZigZag 转折识别，返回 [{"k":"H"/"L","px","i","ci"}]。

    **必须用收盘价判转折，不能用最高/最低价**：20cm 的票单日振幅经常超过 20%
    （-5% 开盘拉到 +20%），拿最高最低价判，同一根 K 线内部就会先「创新高」再
    「回撤 12%」，一天自己走完一个波段——实测芒果超媒从 8-31 到 10-27 会被切成
    6 个假波段，波次彻底失效。用收盘价 + `elif`（同一根 bar 不许既更新极值又确认
    转折）后，真实结构就还原成「H 23.00 → L 17.02 → H 25.64 → 回调中」两波。

    转折**确认**用「从极值收盘回撤/反弹超过 thr%」（ci = 确认日），
    但 px/i 记的是极值本身（i = 极值日）——否则「第一波顶」会被记成见顶后
    第 5 天确认那天的价格，回调幅度就算错了。
    """
    piv = []
    if j1 <= j0:
        return piv
    mode, ext, ext_i = "up", cl[j0], j0
    for k in range(j0 + 1, j1 + 1):
        c = cl[k]
        if not c:
            continue
        if mode == "up":
            if c > ext:
                ext, ext_i = c, k
            elif ext and c <= ext * (1 - thr / 100.0):
                piv.append({"k": "H", "px": round(ext, 3), "i": ext_i, "ci": k})
                mode, ext, ext_i = "down", c, k
        else:
            if c < ext:
                ext, ext_i = c, k
            elif ext and c >= ext * (1 + thr / 100.0):
                piv.append({"k": "L", "px": round(ext, 3), "i": ext_i, "ci": k})
                mode, ext, ext_i = "up", c, k
    piv.append({"k": "CUR", "px": round(ext, 3), "i": ext_i, "ci": j1,
                "mode": mode, "px_cur": cl[j1]})
    return piv


def wave_state(ser, i_fb, price=None, thr=None, lp=10):
    """首板之后的波次结构：第一波 → 回调 → 第二波。

    为什么必须做波次（用户在芒果超媒上点出来的最关键一处）：
      8-31 首板 14.27 → 10-14 最高 27.12（+91.7%），中间走的正是
      「第一波（8-31~9-04 冲到 23.50）→ 回调 −27.6%（9-16 收 17.02）
       → 第二波（9-17~10-14 冲到 27.12）」两段上涨。

    这直接决定**同一个「首板 + 回调」形态该不该做**：
      · 首板出现在第一波起点 → 是机会（位置低、上方几乎没有套牢盘）
      · 首板出现在第二波中段 → 是接盘（第一波的人已经赚了 90%，
        他随时可以把货砸给你，而你看到的形态和第一波一模一样）

    现有 `pullback_state` 只看「回撤 8~20% + 首次回调」，对芒果 10-09 那个
    首板给出的是「5/5 全过·回调可跟」——可 10-09 已经是第二波了，
    这个判定方向就是错的。波次补的正是这个缺口。

    转折阈值按涨停幅度缩放：20cm 票一天就能「回撤 12%」再收回，
    用 10cm 的 6% 会把日内噪声识别成波段。
    """
    cl = ser.get("c") or []
    H = ser.get("h") or cl
    L = ser.get("l") or cl
    AM = ser.get("a") or []
    n = len(cl)
    if i_fb is None or i_fb < 0 or i_fb >= n:
        return {"ok": False, "why": "首板日不在K线序列里"}
    lp = _f(lp, 10) or 10
    thr = float(thr or max(6.0, min(14.0, lp * 0.6)))
    px = _f(price) or cl[-1]
    j0 = max(0, i_fb - 1)
    start = cl[j0]                                  # 波段起点＝首板前一日收盘
    piv = _zag(cl, H, L, j0, n - 1, thr)
    cur = piv.pop() if piv else {"mode": "up", "px": H[i_fb] or cl[i_fb], "i": i_fb}
    mode = cur.get("mode") or "up"
    peaks = [p for p in piv if p["k"] == "H"]
    troughs = [p for p in piv if p["k"] == "L"]
    wave = len(peaks) + (1 if mode == "up" else 0)   # 当前处在第几波
    phase = "run" if mode == "up" else "pb"

    # 当前段起点：上涨段＝上一个低点（没有就用波段起点）；下跌段＝上一个高点
    if mode == "up":
        leg0 = piv[-1]["px"] if (piv and piv[-1]["k"] == "L") else start
    else:
        leg0 = piv[-1]["px"] if (piv and piv[-1]["k"] == "H") else (H[i_fb] or start)
    leg_up = round((px / leg0 - 1) * 100, 2) if leg0 else None

    p1 = peaks[0]["px"] if peaks else (cur.get("px") if mode == "up" else None)
    t1 = troughs[0]["px"] if troughs else None
    p2 = peaks[1]["px"] if len(peaks) > 1 else None
    t2 = troughs[1]["px"] if len(troughs) > 1 else None
    peak_all = max(H[i_fb:]) if i_fb < n else px
    w1_up = round((p1 / start - 1) * 100, 2) if (p1 and start) else None
    dd1 = round((t1 / p1 - 1) * 100, 2) if (p1 and t1) else None
    w2_up = round((p2 / t1 - 1) * 100, 2) if (p2 and t1) else None
    dd2 = round((t2 / p2 - 1) * 100, 2) if (p2 and t2) else None

    # 回调段量能 / 上涨段量能：缩量回调才是洗盘，放量回调是出货
    vpb = None
    if peaks and AM:
        ai, bi = i_fb, min(peaks[0]["ci"], len(AM) - 1)
        up_am = [x for x in AM[ai:bi + 1] if x]
        pb_am = [x for x in AM[bi + 1:] if x]
        if up_am and pb_am:
            vpb = round((sum(pb_am) / len(pb_am)) / (sum(up_am) / len(up_am)), 2)

    if wave >= 3:
        tag = f"已走{wave}波·不做"
    elif wave == 2 and phase == "run":
        tag = f"第二波进行中 {(leg_up or 0):+.0f}%"
    elif wave == 2:
        tag = f"第二波回调 {(leg_up or 0):+.0f}%"
    elif phase == "run":
        tag = f"第一波进行中 {(leg_up or 0):+.0f}%（第{n - i_fb}日）"
    else:
        tag = f"第一波回调 {(leg_up or 0):+.0f}%"
    return {"ok": True, "thr": thr, "start": round(start, 3), "bars": n - 1 - i_fb,
            "wave": wave, "phase": phase, "tag": tag,
            "leg_up": leg_up, "leg0": round(leg0, 3) if leg0 else None,
            "px": round(px, 3), "now_up": round((px / start - 1) * 100, 2) if start else None,
            "peak1": p1, "w1_up": w1_up, "low1": t1, "dd1": dd1,
            "peak2": p2, "w2_up": w2_up, "low2": t2, "dd2": dd2,
            "peak_all": round(peak_all, 2),
            "from_peak": round((px / peak_all - 1) * 100, 2) if peak_all else None,
            "vpb": vpb, "pivots": piv[-6:]}


def wave_opp(ws, lu20=1, fb_low=None, px=None, ma20=None, prior=None, pos_level=None):
    """把波次翻译成「这是第几类机会」——**A 优先于 B1，B1 优先于 B2**。

    用户目标原话：「目标能第一时间抓住第一波的机会，不好抓就做第一波回调第二波的机会」。

      A  第一波第一时间：首板后 ≤3 根、仍在第一波上涨段、涨幅还没走远、前方没反复涨停
      B1 第一波回调到位：第一波走完、回撤 8~35%、没破首板低点（逻辑没断）
      B2 第二波启动初期：第一波走完 + 回调 + 第二波刚起 ≤25%

    **`prior` 是必须的**（`prior_wave` 的结果）：`wave_state` 只能看「首板之后」走了几波，
    而首板之前走了几波它完全看不见。芒果超媒 10-09 那个首板，单看之后确实是
    「第一波进行中」（10-09 → 10-14 到 27.12），`wave_state` 会老实说 wave=1/run，
    于是被判成机会 A ——可它前面已经走完 +65% 第一波和 −27.6% 回调了，
    这个「第一波」其实是第三波的起点，是别人第二轮出货的位置。
    所以 A/B1/B2 全部要求 `prior <= 1`。

    **`pos_level` 也是必须的**：波次回答「这是第几次机会」，位置回答「这个价还能不能进」，
    两者独立。领湃科技 10-08 是干净的第一波首板（prior=1），但那时 60 日已涨 46%、
    位置 mid —— 波次对、位置不对，照样不能给 A。

    刻意**不设「第二波走了一段还能追」**这一档：那正是接盘的位置。
    """
    if not ws or not ws.get("ok"):
        return {"opp": None, "rank": 9, "tag": "波次未知", "why": "K线不足，无法识别波段"}
    pn = (prior or {}).get("n") if isinstance(prior, dict) else None
    if pn is not None and pn >= 2:
        return {"opp": None, "rank": 9, "tag": f"第{pn}波首板·非介入",
                "why": f"首板之前已走过 {pn - 1} 轮有效波段"
                       f"（基线 {(prior or {}).get('base')} → 已涨 "
                       f"{(prior or {}).get('now_up')}%），这波是接力不是启动"}
    if pos_level == "high":
        return {"opp": None, "rank": 9, "tag": "位置过高·不做",
                "why": "60 日涨幅/乖离过大，位置先于波次 —— 波次对、位置不对也不做"}
    wave, phase = ws.get("wave"), ws.get("phase")
    bars = ws.get("bars") or 0
    leg_up = ws.get("leg_up")
    px = _f(px) or _f(ws.get("px"))
    lu20 = int(_f(lu20, 1) or 1)

    if wave == 1 and phase == "run" and bars <= 3 and (leg_up is None or leg_up <= 45) \
            and lu20 <= 2:
        # **A 只给「站上 60 日区间上沿」的首板**（pos=brk）。低位但没突破的板是
        # 反弹板：几何上它还在区间中部，上方全是套牢盘，和「第一波启动」不是一回事。
        # 三个真实样本（芒果 8-31 / 赛福天 10-22 / 领湃 9-01）全部落在 brk，
        # 这条限定把今日首板里「机会A」从 18/28 收敛到 9/28，才有筛选意义。
        if pos_level == "low":
            return {"opp": None, "rank": 3, "tag": "低位首板·未突破",
                    "why": "位置不高，但还没站上 60 日区间上沿——属反弹板，等突破再谈第一波"}
        # mid 也不给 A，但**不否决**——回调后的 B1/B2 本来就会落在中位，那个分支在后面
        if pos_level == "mid":
            return {"opp": None, "rank": 9, "tag": "位置偏高·不做首次介入",
                    "why": "波次是第一次启动，但 60 日已涨一波 —— 首次介入要低位置，回调另算"}
        return {"opp": "A", "rank": 0, "tag": WAVE_OPP["A"],
                "why": (f"首板当日、第一波进行中 {(leg_up or 0):+.0f}%，上方无套牢盘"
                        if bars == 0 else
                        f"首板后第{bars + 1}日、第一波进行中 {(leg_up or 0):+.0f}%，"
                        f"上方无套牢盘")}
    dd1 = ws.get("dd1")
    if wave == 1 and phase == "pb" and dd1 is not None and -35 <= dd1 <= -8:
        ok_low = (not fb_low) or (px and px >= _f(fb_low) * 0.99)
        if ok_low:
            why = f"第一波 {(ws.get('w1_up') or 0):+.0f}% 后回调 {dd1:.0f}%，未破首板低点"
            if ws.get("vpb"):
                why += f"，回调量能 {ws['vpb']:.2f}×上涨段"
                if ws["vpb"] <= 0.8:
                    why += "（缩量）"
            return {"opp": "B1", "rank": 1, "tag": WAVE_OPP["B1"], "why": why}
    if wave == 2 and phase == "run" and leg_up is not None and leg_up <= 25:
        return {"opp": "B2", "rank": 2, "tag": WAVE_OPP["B2"],
                "why": f"第一波 {(ws.get('w1_up') or 0):+.0f}% 已走完、回调 "
                       f"{(ws.get('dd1') or 0):+.0f}%，第二波刚起 {leg_up:+.0f}%"}
    if wave >= 3:
        return {"opp": None, "rank": 9, "tag": "多波完成·不做",
                "why": f"已走 {wave} 波，剩的是别人的利润"}
    if wave == 2 and phase == "run":
        return {"opp": None, "rank": 9, "tag": "第二波已走远",
                "why": f"第二波已涨 {(leg_up or 0):+.0f}%，追进去就是接第二波的货"}
    if wave >= 2 and phase == "pb":
        return {"opp": None, "rank": 9, "tag": "第二波回调·不做",
                "why": f"第二波已走完、当前回调 {(leg_up or 0):+.0f}%；"
                       f"本系统只做「第一波」和「第一波回调后的第二波启动」，第三波不接"}
    if phase == "pb":
        dd = dd1 if dd1 is not None else leg_up
        if dd is not None and dd < -35:
            return {"opp": None, "rank": 9, "tag": "回调过深·不做",
                    "why": f"第一波回调 {dd:.0f}%，超过 -35% 说明逻辑已被否定"}
        return {"opp": None, "rank": 9, "tag": "回调未到位·观察",
                "why": f"当前回调 {(dd or 0):+.0f}%，要跌到 -8%~-35% 才有性价比"}
    # 上涨段但不符合任何机会：多半是首板前已经反复涨停，或第一波已经涨太远
    return {"opp": None, "rank": 9, "tag": "非介入波次",
            "why": f"首板后第{bars + 1}日，本段已涨 {(leg_up or 0):+.0f}%"
                   f"（20日{lu20}涨停，非首次启动）"}


def prior_wave(ser, i=None, thr=None, lp=10, back=60):
    """到第 i 根为止，这只票**已经走过几个上涨段** → 回答「这是第几波的首板」。

    今日首板池必须用这个而不是 `wave_state`：`wave_state` 从首板日往后算，
    而今日首板后面还没有 K 线，它永远会返回「第一波进行中」。
    但芒果 10-09 那个首板，前面明明已经走完了 +65% 的第一波和 −27.6% 的回调
    ——它其实是第二波的首板，和 8-31 那个首板完全不是一回事。

    做法：以回看窗口内的**最低收盘**为起点向上跑 ZigZag，数已完成几个上涨段。

    回看 **60 个交易日**而不是更长：波段的记忆窗口就是两三个月，
    拉 120 日会把半年前的旧波段也算进来（赛福天实测会从「第一波首板」
    误判成「第 3 波首板」，就因为它 5 月有过一轮涨停）。

    阈值也**比 `wave_state` 宽一倍**（10cm 10%、20cm 16%）：这里只数「几波」，
    不找精确转折点。7 元的低价股 6% 只有 4 毛钱，日常波动就能造出一个假波段
    ——赛福天实测就是这么被数成 3 波的。
    """
    cl = ser.get("c") or []
    H = ser.get("h") or cl
    L = ser.get("l") or cl
    n = len(cl)
    if n < 20:
        return {"ok": False, "n": None, "tag": "K线不足"}
    i = min(i if i is not None else n - 1, n - 1)
    lp = _f(lp, 10) or 10
    thr = float(thr or max(10.0, min(20.0, lp * 0.8)))
    s = max(0, i - back + 1)
    if i - s < 10:
        return {"ok": False, "n": None, "tag": "K线不足"}
    j0 = min(range(s, i + 1), key=lambda j: cl[j] or 1e9)
    piv = _zag(cl, H, L, j0, i, thr)
    cur = piv.pop() if piv else {"mode": "up", "px": H[i] or cl[i]}
    mode = cur.get("mode") or "up"
    # 只统计**有效波段**：一段涨幅必须 ≥ min_up 才算「一波」。
    # 光靠转折阈值不够——7 元的低价股涨 0.6 元就是 10%，一次普通震荡就能
    # 造出一个假波段（赛福天实测因此被判成「第 3 波首板」，其实它 10-22 前
    # 横了两个月，就是干干净净的第一波）。20cm 票的波段门槛再抬到 30%。
    min_up = 30.0 if (_f(lp, 10) or 10) >= 18 else 25.0
    prev_low = cl[j0]
    ups = []
    for p in piv:
        if p["k"] == "H":
            if prev_low:
                u = (p["px"] / prev_low - 1) * 100
                if u >= min_up:
                    ups.append(round(u, 1))
        else:
            prev_low = p["px"]
    nb = len(ups) + (1 if mode == "up" else 0)
    last_low = prev_low
    tag = ("第一波首板" if nb == 1 else f"第{nb}波首板" if nb <= 3 else f"第{nb}波·高位")
    return {"ok": True, "n": nb, "tag": tag, "thr": thr, "min_up": min_up,
            "base": round(cl[j0], 3),
            "now_up": round((cl[i] / cl[j0] - 1) * 100, 2) if cl[j0] else None,
            "last_low": round(last_low, 3) if last_low else None,
            "ups": ups, "peaks_n": len([p for p in piv if p["k"] == "H"])}


# ---------------- 首板 30 日跟踪 / 回调识别 ----------------

NODES = (1, 3, 5, 10, 20)          # 首板后观察节点（交易日）


def node_perf(ser, i_fb):
    """首板后 T+1/3/5/10/20 的收盘涨幅 + 区间最大涨幅/最大回撤。

    ser 是 `_tq_series` 的日K序列，i_fb 是首板日在序列里的下标。
    节点不存在（还没走到那天）返回 None——**不许用最后一天冒充**，
    否则「T+20」在首板第 3 天就会显示成第 3 天的数，看着像已经跟踪完了。
    """
    cl = ser.get("c") or []
    if i_fb is None or i_fb < 0 or i_fb >= len(cl):
        return {}
    base = cl[i_fb]
    if not base:
        return {}
    out = {"base": round(base, 3), "bars": len(cl) - 1 - i_fb}
    for n in NODES:
        j = i_fb + n
        out[f"t{n}"] = round((cl[j] / base - 1) * 100, 2) if j < len(cl) else None
    tail = cl[i_fb + 1:]
    if tail:
        out["max_up"] = round((max(tail) / base - 1) * 100, 2)
        out["max_dd"] = round((min(tail) / base - 1) * 100, 2)
    return out


def pullback_state(row_fb, ser, i_fb, price=None, sec_zt_n=0):
    """首板回调「5 条必要条件 + 2 条加分」。

    为什么要做回调：用户原话「有时候首板回调反而好把握」——首板当天追高是
    最差的买点，回调到缩量的位置风险收益比才好。但回调必须**有边界**，
    否则「跌了」和「破了」长得一样。

    5 条**必要条件**（缺一不成立）：
      ① 回撤 8%~20%（跌太少没性价比，跌超 20% 说明逻辑已被否定）
      ② 不吞首板实体（回调期间收盘不跌破首板开盘价）
      ③ 守住实体半分位（收盘不低于 (首板开+首板收)/2）
      ④ 不破首板最低价，且现价 ≥ MA10
      ⑤ ≤20 个交易日，且**只做第一次回调**（反弹过首板收盘后再跌 = 第二次，不做）

    2 条**加分**（不参与成立判断，只用于排序）：
      + 回调期间日均额 ≤ 0.5×首板日成交额（缩量回调）
      + 板块今日仍有涨停（逻辑没散）
    """
    cl = ser.get("c") or []
    lo = ser.get("l") or []
    am = ser.get("a") or []
    if i_fb is None or i_fb < 0 or i_fb >= len(cl):
        return {"ok": False, "why": "首板日不在K线序列里"}
    o_fb = _f(row_fb.get("o"))
    c_fb = _f(row_fb.get("cl")) or cl[i_fb]
    l_fb = _f(row_fb.get("l")) or (lo[i_fb] if i_fb < len(lo) else None)
    a_fb = _f(row_fb.get("amount"))
    if not (o_fb and c_fb):
        return {"ok": False, "why": "首板日开/收缺失"}
    px = _f(price) or (cl[-1] if cl else 0)

    after_c = cl[i_fb + 1:]
    after_l = lo[i_fb + 1:] or after_c
    n = len(after_c)
    if n <= 0:
        return {"ok": False, "why": "首板当日，尚无回调"}
    if n > 20:
        return {"ok": False, "why": f"已过 {n} 个交易日，超出 20 日窗口"}

    low_after = min(after_l) if after_l else min(after_c)
    dd = (low_after / c_fb - 1) * 100
    half = (o_fb + c_fb) / 2
    ma10 = (sum(cl[-10:]) / 10) if len(cl) >= 10 else None

    # 只做第一次回调：从首板后第一次收盘 < 首板收盘 起算，若中途又收回首板收盘
    # 之上再跌破，说明已经反弹过一轮，这是第二次回调，不做。
    first_break = None
    for k, v in enumerate(after_c):
        if v < c_fb:
            first_break = k
            break
    second = False
    if first_break is not None:
        recovered = False
        for v in after_c[first_break:]:
            if v >= c_fb:
                recovered = True
            elif recovered:
                second = True
                break

    c1 = -20.0 <= dd <= -8.0
    # ② 用「最低价不破实体下沿」而不是收盘价：收盘不破实体（c3 的弱化版）与
    # 「守住半分位」会完全重叠，两条并成一条等于 5 条里只有 4 条在起作用。
    # 改成看**盘中插针**不破首板开盘价，才和 ③ 的「收盘守半分位」区分开。
    c2 = (min(after_l) if after_l else min(after_c)) >= o_fb
    c3 = min(after_c) >= half
    c4 = (min(after_c) >= l_fb) if l_fb else True
    c4 = c4 and (ma10 is None or px >= ma10)
    c5 = (first_break is not None) and (not second)
    conds = [
        {"k": "回撤8~20%", "ok": c1, "v": f"{dd:.1f}%"},
        {"k": "不吞首板实体", "ok": c2,
         "v": f"最低{(min(after_l) if after_l else min(after_c)):.2f} / 实体下沿{o_fb:.2f}"},
        {"k": "守住实体半分位", "ok": c3, "v": f"{min(after_c):.2f} / {half:.2f}"},
        {"k": "不破首板低点且≥MA10", "ok": c4,
         "v": f"低{l_fb:.2f} MA10 {ma10:.2f}" if ma10 else f"低{l_fb:.2f}"},
        {"k": "≤20日且首次回调", "ok": c5,
         "v": (f"{n}日" if not second else f"{n}日·已是第二次回调")},
    ]
    plus = []
    if am and a_fb:
        avg_a = sum(x for x in am[i_fb + 1:] if x) / max(1, n)
        if avg_a <= 0.5 * a_fb:
            plus.append(f"缩量回调({avg_a / a_fb:.2f}×首板额)")
    if sec_zt_n > 0:
        plus.append(f"板块仍有{sec_zt_n}家涨停")

    passed = sum(1 for c in conds if c["ok"])
    return {
        "ok": passed == 5, "pass_n": passed, "conds": conds, "plus": plus,
        "dd": round(dd, 1), "bars": n, "ma10": round(ma10, 3) if ma10 else None,
        "price": round(px, 2),
        "note": ("条件全满足·回调可跟" if passed == 5 else
                 f"差 {5 - passed} 条：" + "、".join(c["k"] for c in conds if not c["ok"])),
    }


def next_day_advice(r, pb=None, anchor=None, hm=920):
    """收盘后给「次日操作建议」——**分类 + 纪律**，不是胜率预测。

    做不出一进二的胜率预测（没有 L2、没有龙虎榜、没有真实主力净额），
    能做的是把「什么情形该做什么」写死，让次日开盘不用临场发挥。
    返回 12 个字段，前端按行展示。
    """
    code = r.get("code") or r.get("c")
    name = r.get("name") or r.get("n")
    close = _f(r.get("price") or r.get("cl"))
    lp = limit_pct(code, name)
    up_px = round(close * (1 + lp / 100), 2) if close else None
    out = {
        "code": code, "name": name, "hy": r.get("hy"),
        "close": close, "limit_px": up_px,
        "band": r.get("band"), "score": r.get("score"),
        "plan": [], "veto": list(r.get("veto") or []),
        "key_px": {}, "risk": [], "grade": "观察",
    }
    # 竞价三档：高开多少对应什么动作
    if close:
        out["key_px"] = {
            "竞价高开+5%以上": round(close * 1.05, 2),
            "竞价平开": close,
            "破位止损": round(close * 0.95, 2),
            "昨日均价线": r.get("vwap") or None,
        }
    if out["veto"]:
        out["plan"].append("先看否决项：" + "、".join(out["veto"]) + " —— 不满足就不做")
    # 位置先于一切：高位板再漂亮也不追（用户原话「很多都涨上去了，没法追」）
    pv = (pb or {}).get("pos") if isinstance(pb, dict) else None
    pv = pv or {}
    if pv.get("level") == "high":
        out["grade"] = "不追（位置过高）"
        out["plan"].insert(0, f"位置体检：{pv.get('tag')}（{pv.get('why')}）→ 只观察，不参与")
        out["risk"].append("已在高位区，涨停也是别人的利润；追进去等于接最后一棒")
    elif pv.get("level") == "mid":
        out["grade"] = "只做回踩"
        out["plan"].insert(0, f"位置体检：{pv.get('tag')}（{pv.get('why')}）→ 等回踩不追高")
    elif pv.get("level") == "brk":
        out["grade"] = "突破可做"
        out["plan"].insert(0, f"位置体检：{pv.get('tag')}（{pv.get('why')}）"
                              f"→ 位置在上沿但涨幅温和，是「第一时间」而不是「高位」")
    elif pv.get("level") == "low":
        out["grade"] = "低位可做"
        out["plan"].insert(0, f"位置体检：{pv.get('tag')}（{pv.get('why')}）")
    # 波次：同一个「首板 + 回调」形态，在第一波是机会，在第二波是接盘
    # 注意 wave 是 pb 的兄弟键（pb = {"pos":…, "wave":…, "ok":…}），不是 pos 的子键
    wv = pb.get("wave") if isinstance(pb, dict) else None
    wv = wv if isinstance(wv, dict) else {}
    wv_opp = wv.get("opp")
    wv_tag = str(wv.get("tag") or "")
    wv_known = bool(wv_tag) and wv_tag != "波次未知"
    # 波次有结论但没机会 = 明确否决。**这一步必须能压住后面「回调 5/5 成立」的升级**，
    # 否则芒果超媒 10-09 那种第二波首板会被标成「回调可跟」——形态对、位置错。
    wv_block = wv_known and not wv_opp
    if wv_known and wv_opp:
        out["plan"].insert(0, f"波次：{wv_tag}（{wv.get('why')}）")
        if wv_opp == "A":
            out["grade"] = "第一波第一时间"
        elif wv_opp in ("B1", "B2"):
            out["grade"] = "回调第二波"
    elif wv_block:
        out["plan"].insert(0, f"波次：{wv_tag}（{wv.get('why')}）→ 形态成立也不做")
        if out["grade"] in ("低位可做", "突破可做", "回调可跟"):
            out["grade"] = "形态成立·波次已于事无补"
        out["risk"].append(f"波次否决：{wv_tag}——{wv.get('why')}")
    if pb and pb.get("ok"):
        if wv_block:
            # 回调形态 5/5 全过，但波次说这是第二波/接力 —— 形态成立≠可做
            out["plan"].append(f"回调 {pb['dd']:.1f}%（{pb['bars']}日）5 条全过，"
                               f"但波次已过 → 只记录，不下手")
            out["risk"].append("「5/5 成立」只说明回撤幅度合规，不说明还在第一波；"
                               "第二波的回调和第一波长得一模一样")
        else:
            if out["grade"] not in ("第一波第一时间", "回调第二波"):
                out["grade"] = "回调可跟"
            out["plan"].append(f"回调 {pb['dd']:.1f}%（{pb['bars']}日），5 条全过 → "
                               f"次日不破 {pb['ma10']} 可分批")
            out["risk"].append("回调买入的前提是**没有放量破位**；次日若放量收绿，条件当场失效")
    elif pb and pb.get("pass_n") is not None:
        out["plan"].append("回调未成立：" + str(pb.get("note")))
    if anchor:
        out["plan"].append(f"该线断板锚 {anchor['name']} Q{anchor['q']:.0f}（{anchor['note']}）"
                           f"→ 锚若次日走弱，本票即使拉高也不追")
    if r.get("one_word"):
        out["plan"].append("一字板买不到，次日只观察是否开板；开板放量即转弱")
    out["plan"].append("9:45 前不下结论：情形判定要等两个硬时点（9:45 / 10:00）")
    out["risk"].append("不给买卖建议，只给纪律：失效条件触发即离场，不加仓摊薄")
    return out


CASES = {
    "S0a": "一字未开", "S0b": "一字开板", "S2": "高开秒板", "S3": "高开震荡上板",
    "S4": "高开不板", "S5": "高开转弱", "S6": "平开走强", "S7": "滞涨",
    "S8": "低开回抽", "S9": "低开走弱", "S10": "核按",
}

LABEL_OF = {"S0a": "可跟踪", "S0b": "转弱", "S2": "可跟踪", "S3": "可跟踪",
            "S4": "观察", "S5": "失效", "S6": "观察", "S7": "转弱",
            "S8": "观察", "S9": "失效", "S10": "失效"}


def next_day_case(row_last, q, hm):
    """次日情形判定。hm=当前分钟数，只认 585（9:45）与 600（10:00）两个硬时点。

    返回 {case, label, why}；未到硬时点返回 {"case": None, "label": "待定"}。
    """
    if hm < 585:
        return {"case": None, "label": "待定", "why": "9:45 前不下结论（防抖动误判）"}
    L = limit_pct(q.get("code") or row_last.get("c"), q.get("name") or row_last.get("n"))
    pc = _f(q.get("last_close") or row_last.get("cl"))
    op = _f(q.get("open") or q.get("price"))
    pr = _f(q.get("price"))
    hi, lo = _f(q.get("high")), _f(q.get("low"))
    if not pc or not pr:
        return {"case": None, "label": "待定", "why": "行情缺失"}
    R = (op / pc - 1) * 100 if op else 0.0       # 开盘涨幅
    k = R / L
    tb = hi >= round(pc * (1 + L / 100), 2) - 0.01     # 触板过
    P945 = (pr / pc - 1) * 100
    a1_low = _f(row_last.get("l"))

    if a1_low and pr < a1_low:
        return {"case": "S9", "label": "失效", "why": f"破首板日低点 {a1_low:.2f}"}
    if P945 < 0 and k >= 0.3 and hm >= 585:
        return {"case": "S5", "label": "失效", "why": f"高开 {R:+.1f}% 后砸破昨收"}
    if k >= 0.97:
        return {"case": "S0a", "label": "可跟踪", "why": "一字/准一字"}
    if k <= -0.7:
        return {"case": "S10", "label": "失效", "why": f"低开 {R:+.1f}% 核按"}
    if k >= 0.3 and tb:
        return {"case": "S2", "label": "可跟踪", "why": f"高开 {R:+.1f}% 并触板"}
    if k >= 0.2 and tb:
        return {"case": "S3", "label": "可跟踪", "why": f"高开 {R:+.1f}% 震荡上板"}
    if k >= 0.2:
        return {"case": "S4", "label": "观察", "why": f"高开 {R:+.1f}% 未触板"}
    if k <= -0.2:
        return ({"case": "S8", "label": "观察", "why": "低开回抽到昨收上方"}
                if P945 >= 0 else
                {"case": "S9", "label": "失效", "why": "低开且仍在昨收下方"})
    if abs(k) < 0.2 and P945 >= R + 2:
        return {"case": "S6", "label": "观察", "why": "平开走强"}
    return {"case": "S7", "label": "转弱", "why": "滞涨（兜底）"}
