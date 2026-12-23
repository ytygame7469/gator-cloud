# -*- coding: utf-8 -*-
"""m36 主线内部结构：龙头梯队 / 扩散度 / 市值风格 / 量能 / 指数共振 / 银行背离。

为什么要有这一层
----------------
m34 判的是「这条线的**指数**走到哪个阶段」，m35 判的是「板块**波次**结构」。
这两层都只看指数，看不到**线里面发生了什么**。用户的问法更接近交易现场：

    「主线肯定是有强势股 然后开始扩散 有龙头 龙1 龙2；观察资金流入；
      判断领涨股的市值是大票还是小票；扫板块内成分股；判断和指数的共振；
      银行是反向指标，银行涨基本没好事」

所以这一层回答四个问题（每个都要能被数字反驳）：
    ① 有没有龙头、龙头是不是**独走**（独苗行情不可持续）
    ② 在**扩散**还是在收口（上涨家数占比、20 日为正的家数、涨停家数）
    ③ 领涨的是**大票还是小票**（决定资金性质：配置盘 vs 游资）
    ④ 是**独立行情**还是**跟指数/跟银行**（共振与背离）

数据边界（必须先说清，否则结论会被过度解读）
--------------------------------------------
· 个股 `get_more_info` 只给**当日快照**（多周期涨幅 ZAFPreN、流通市值 Ltsz、换手 fHSL、
  量比 fLianB、委比 Wtb、Beta），**没有历史序列** → 梯队/市值风格只能判「当下」，
  无法回补、无法回测其 alpha。想回测必须先落盘每日快照，攒够 60 天再说。
· `Zjl`（主力净额）、`TotalBVol/TotalSVol`（内外盘）在本机免费通道**恒为 0**
  → **没有真资金流**，只能用「成交额放大倍数 + 换手率」代理，且必须标注是代理。
· ETF 成分股（`get_trackzs_etf_info`）服务端无返回 → 用**板块成分股**代替
  （ETF 跟踪的就是该指数，名单基本同源）；ETF 只提供「资金面代理」（成交额/折溢价）。

口径与已知偏差
--------------
· 板块合成指数用**等权归一化**（各板指点位不同，直接取均值会被高位指数绑架）。
· 与指数的相关性用**日收益序列**，20 日 / 60 日两档：20 日看当下，60 日看属性。
· 「银行」= 全国性银行 + 地方性银行 等权合成（881386 / 881389）。
· 相关性只说明同步性，**不说明因果**；负相关也不等于对冲。
"""
from __future__ import annotations

import math
import statistics as st

# 龙头领先多少算「独走」、扩散到什么程度算「成立」——都是**可反驳的阈值**，写在这里便于调
GAP_SOLO = 20.0          # 龙一领先龙二 ≥20pp → 疑似独苗
UP_WEAK = 0.35           # 上涨家数占比 <35% → 没跟上
UP_GOOD = 0.50           # ≥50% → 扩散
THICK_GOOD = 0.40        # 20 日涨幅为正的家数占比 ≥40%
CO_FOLLOW = 0.70         # 与上证 20 日相关 ≥0.70 → 高度同步（跟指数）
EX_BAD = -8.0            # 20 日超额 ≤−8pp → 明显跑输
BANK_SWITCH = 3.0        # 银行 20 日**跑赢这条线** ≥3pp → 防御端占优（银行涨、主线弱）

STATES = ("扩散上行", "独苗拉升", "防御切换", "跟跌大盘", "分化震荡")


# ------------------------------------------------------------------ 基础工具
def _math_half_up(x: float, n: int = 2) -> float:
    """交易所口径四舍五入（half-up），规避 Python 银行家舍入。

    round(2.625, 2) = 2.62（银行家），但 A 股涨跌停价规则是 half-up → 2.63。
    用于「昨收 × (1±rate) → 精确涨跌停价」一类必须与交易所一致的场景；
    判涨停若用 round，1 分钱的偏差就会把封板误判成未封。
    （模式来自 TSP tickflow-stock-panel pipeline.py，源码级移植。）
    """
    m = 10 ** n
    return float((x * m + 0.5) // 1) / m if x >= 0 else -float((-x * m + 0.5) // 1) / m


def limit_of(code: str, name: str = "") -> float:
    """涨跌停幅度。北交 30 / 创业科创 20 / ST 5 / 主板 10。"""
    c = (code or "").split(".")[0]
    if c.startswith(("83", "87", "43", "92", "88")):
        return 30.0
    if c.startswith(("30", "68")):
        return 20.0
    if "ST" in (name or "").upper():
        return 5.0
    return 10.0


def pct_rank(vals, x):
    """x 在 vals 中的分位（0=最小，1=最大），并列取**中位秩**。

    不能用「≤ 计数 / n」：全体相等时会给所有人 1.0，于是每只票都判成「最大市值」。
    """
    if not vals:
        return None
    lo = sum(1 for v in vals if v < x)
    eq = sum(1 for v in vals if v == x)
    return (lo + eq / 2) / len(vals)


def corr(a, b):
    n = min(len(a), len(b))
    if n < 8:
        return None
    a, b = list(a[-n:]), list(b[-n:])
    ma, mb = sum(a) / n, sum(b) / n
    va = math.sqrt(sum((x - ma) ** 2 for x in a))
    vb = math.sqrt(sum((x - mb) ** 2 for x in b))
    if not va or not vb:
        return None
    return sum((a[i] - ma) * (b[i] - mb) for i in range(n)) / (va * vb)


def rets(c):
    return [c[i] / c[i - 1] - 1 for i in range(1, len(c)) if c[i - 1]]


def synth_index(series_list):
    """多个板指 → **等权归一化**合成序列（各点位不同，直接取均值会被高位指数绑架）。"""
    parts = [s for s in series_list if s and len(s) >= 2]
    if not parts:
        return []
    n = min(len(s) for s in parts)
    out = []
    for i in range(n):
        v = 0.0
        for s in parts:
            base = s[len(s) - n]
            v += (s[len(s) - n + i] / base) if base else 1.0
        out.append(v / len(parts))
    return out


def chg(c, k):
    """近 k 日涨幅（小数）。"""
    if not c or len(c) <= k:
        return None
    return c[-1] / c[-1 - k] - 1


# ------------------------------------------------------------------ 板块内结构
def stock_row(code, mi, name=None):
    """`get_more_info` 的一条 → 结构计算用的行。字段缺失返回 None（不拿 0 顶）。"""
    if not mi:
        return None
    zaf = mi.get("ZAF")
    if zaf in (None, ""):
        return None
    def f(k, d=0.0):
        try:
            return float(mi.get(k))
        except (TypeError, ValueError):
            return d
    nm = name or mi.get("Name") or code
    return {"code": code, "name": nm, "zaf": f("ZAF"),
            "p5": f("ZAFPre5"), "p20": f("ZAFPre20"), "p60": f("ZAFPre60"),
            "ltsz": f("Ltsz"), "hsl": f("fHSL"), "lb": f("fLianB"),
            "wtb": f("Wtb"), "beta": f("BetaValue"),
            "zt": f("ZAF") >= limit_of(code, nm) - 0.3}


def snap_row(code, s, base=None, prog=None, board=None):
    """新浪全市场快照（一条）+ 日级基准 → 结构行。**零 TQ 调用**。

    为什么不用 `get_more_info`：实测 7.5ms/只，28 条主线扫一遍要 10334 只次 ≈ 78s，
    还会全程占住 `_TQ_LOCK` 把 15s 主循环堵死。而新浪 56 页全市场快照**本来就在跑**
    （m3 异动扫描），复用它等于白拿，且拿到的是**真实时价**。

    s:     新浪快照行 {px, prev, chg, amt(元), turn, nmc(亿元), name}
    base:  日级基准 {p20, p60: 对应交易日收盘价, amt5: 5 日均额(元)}，来自批量 K 线
    prog:  当日量能进度(0,1]，用来把「今日额 / 5日均额」折成全天可比。
    board: 这只票归属的面板名（龙头上必须带，否则「交通运输的龙一是冷链物流的票」
           会在界面上被读成「交通运输出了个龙头」）。

    多周期涨幅自己算（px/base.p20 − 1），不用 `ZAFPre20`：
    后者是**盘前值、盘中不刷新**，而 m36 要判「今天这一波是不是还在扩散」。
    """
    if not s:
        return None
    chg = s.get("chg")
    if chg is None:
        return None
    px = s.get("px") or 0
    if px <= 0:
        return None
    nm = s.get("name") or code
    base = base or {}

    def from_base(k):
        b = base.get(k)
        return round((px / b - 1) * 100, 2) if (b and b > 0) else None

    p20 = from_base("p20")
    p60 = from_base("p60")
    amt5 = base.get("amt5")
    vr = None
    if amt5 and amt5 > 0 and prog and prog > 0.02:
        vr = round((s.get("amt") or 0) / (amt5 * prog), 2)
    lim = limit_of(code, nm)
    return {"code": code, "name": nm, "zaf": float(chg),
            "p5": None, "p20": p20, "p60": p60,
            "ltsz": s.get("nmc") or 0.0, "hsl": s.get("turn") or 0.0,
            "lb": vr, "wtb": None, "beta": None, "b": board,
            "zt": float(chg) >= lim - 0.3}


def rows_from_snap(pairs, snap, base=None, prog=None):
    """批量：[(面板名, [成分股代码])] → 结构行（缺失的票直接不出现，不拿 0 顶）。

    **每只票只记一个面板**：按面板成分数**从小到大**遍历，先到先得——
    一只票同时属于「人形机器人(488)」和「减速器(141)」时，归给减速器。
    这样龙头标注的面板才是它真正的主场，而不是某个 1229 只的宽松概念。
    `p20` 缺失（新股/除权）也保留行：扩散度还能算，只是不进龙头排名。
    """
    order = sorted([(len(set(c or [])), n, c) for n, c in pairs if c],
                   key=lambda x: x[0])
    seen, out = set(), []
    for _sz, n, codes in order:
        for code in codes:
            if code in seen:
                continue
            seen.add(code)
            s = snap.get(code.split(".")[0]) or snap.get(code)
            if not s:
                continue
            r = snap_row(code, s, (base or {}).get(code), prog, board=n)
            if r:
                out.append(r)
    return out


def _group(rows):
    """按面板分组。没有 `b` 的行归到同一组（离线/测试场景）。"""
    g = {}
    for r in rows:
        g.setdefault(r.get("b") or "?", []).append(r)
    return g


def breadth_mix(rows):
    """主线扩散度 = **各面板等权**聚合，不是成分股混在一起算一个比例。

    为什么必须等权：概念板成分极松（机器人概念 1229 只、芯片 935 只），
    混在一起算等于让最宽松的那几个概念板决定整条主线的扩散度——
    「上涨 33%」到底是「主线在扩散」还是「机器人概念这个大筐在涨」，分不清。
    等权的含义是：这条线有 6 个面板，5 个在涨、1 个在跌 → 而不是 1229 只里有多少只涨。
    """
    if not rows:
        return {}
    brs = [b for b in (breadth(v) for v in _group(rows).values()) if b]
    if not brs:
        return {}
    def _mean(k):
        vs = [b[k] for b in brs if b.get(k) is not None]
        return round(sum(vs) / len(vs), 3) if vs else None
    ths = [b["thick"] for b in brs if b.get("thick") is not None]
    qs = [b["q90_p20"] for b in brs if b.get("q90_p20") is not None]
    meds = sorted(b["med_zaf"] for b in brs)
    return {"n": len(rows), "n_board": len(brs),
            "up_ratio": _mean("up_ratio"),
            "big_up": sum(b["big_up"] for b in brs),
            "zt": sum(b["zt"] for b in brs),
            "med_zaf": round(meds[len(meds) // 2], 2),
            "thick": round(sum(ths) / len(ths), 3) if ths else None,
            "q90_p20": round(qs[len(qs) // 2], 1) if qs else None,
            "n_p20": sum(b.get("n_p20") or 0 for b in brs),
            "board_up": round(_mean("up_ratio") or 0, 3)}


def breadth(rows):
    """扩散度：涨跌比 / 涨超5% / 涨停 / 中位涨幅 / 20日为正占比。

    `thick`（20 日为正占比）分母只用**有 p20 的票**：K 线不足的新股算进分母
    会把扩散度稀释成假的偏低，而这是数据缺失、不是行情事实。
    """
    if not rows:
        return {}
    zafs = [r["zaf"] for r in rows]
    p20s = [r["p20"] for r in rows if r.get("p20") is not None]
    return {"n": len(rows),
            "up_ratio": round(sum(1 for z in zafs if z > 0) / len(rows), 3),
            "big_up": sum(1 for z in zafs if z >= 5),
            "zt": sum(1 for r in rows if r["zt"]),
            "med_zaf": round(st.median(zafs), 2),
            "thick": round(sum(1 for v in p20s if v > 0) / len(p20s), 3) if p20s else None,
            "n_p20": len(p20s),
            "q90_p20": (round(sorted(p20s)[min(len(p20s) - 1, int(len(p20s) * 0.9))], 1)
                        if p20s else None)}


def tier(rows, k=3, per_board=2):
    """龙头梯队：**各面板先出自己的头部，再横比**，按 20 日涨幅排。

    为什么不直接对全体成分股排：一条主线里若有个 1229 只的宽松概念板，
    「涨最猛的那只」几乎总落在它身上——但那只票可能跟这条主线的产业逻辑无关，
    只是恰好挂在这个概念里。先按面板取头部（每板 2 只），再横比，
    等于「每个面板都得有人站出来」，跨板比较才有意义。

    每条龙头都带 `b`（所属面板）。这是**必须露在界面上**的：
    「交通运输的龙一是澳洋健康」这句话，只有配上「（冷链物流）」才是真的。
    """
    cands = []
    for bname, rs in _group(rows).items():
        rank = sorted([r for r in rs if r.get("p20") is not None],
                      key=lambda r: -r["p20"])
        cands.extend(rank[:per_board])
    if not cands:
        return {"leaders": [], "gap": None}
    rank = sorted(cands, key=lambda r: -r["p20"])
    leaders = [{"name": r["name"], "code": r["code"], "b": r.get("b"),
                "p20": round(r["p20"], 1),
                "p60": round(r["p60"], 1) if r.get("p60") is not None else None,
                "ltsz": round(r["ltsz"], 0), "hsl": r["hsl"],
                "zaf": r["zaf"]} for r in rank[:k]]
    gap = (rank[0]["p20"] - rank[1]["p20"]) if len(rank) > 1 else None
    return {"leaders": leaders, "gap": round(gap, 1) if gap is not None else None}


def size_style(rows, top_frac=0.2):
    """领涨股的市值风格。

    `top_rank`：当日涨幅前 20% 的票，其流通市值在板块内的分位均值。
      >0.6 大票领涨（配置盘/指数化，慢但持续）
      <0.4 小票领涨（游资，扩散快、退潮也快）
    `corr`：市值与涨幅的相关系数，负值=越小越涨。
    """
    if len(rows) < 8:
        return {"top_rank": None, "corr": None, "style": "样本不足"}
    n_top = max(3, int(len(rows) * top_frac))
    top = sorted(rows, key=lambda r: -r["zaf"])[:n_top]
    szs = [r["ltsz"] for r in rows if r["ltsz"] > 0]
    ranks = [pct_rank(szs, r["ltsz"]) for r in top if r["ltsz"] > 0]
    top_rank = st.mean(ranks) if ranks else None
    pairs = [(r["ltsz"], r["zaf"]) for r in rows if r["ltsz"] > 0]
    c = corr([p[0] for p in pairs], [p[1] for p in pairs]) if len(pairs) >= 10 else None
    style = ("样本不足" if top_rank is None else
             ("大票领涨" if top_rank > 0.6 else ("小票领涨" if top_rank < 0.4 else "均衡")))
    return {"top_rank": round(top_rank, 3) if top_rank is not None else None,
            "corr": round(c, 3) if c is not None else None, "style": style}


def resonance(syn, idx_c, bank_c, win=20):
    """与指数 / 银行的共振。全部用**日收益**算相关，价格相关会被趋势污染。"""
    rs, ri, rk = rets(syn), rets(idx_c or []), rets(bank_c or [])
    out = {"co20": None, "co60": None, "ex20": None, "co_bank": None,
           "bank_ex20": None, "syn5": None, "bank5": None, "syn20": None}
    e_s20, e_i20 = chg(syn, win), chg(idx_c or [], win)
    e_k20 = chg(bank_c or [], win)
    if rs and ri:
        out["co20"] = corr(rs[-win:], ri[-win:])
        out["co60"] = corr(rs[-60:], ri[-60:])
        if e_s20 is not None and e_i20 is not None:
            out["ex20"] = round((e_s20 - e_i20) * 100, 2)
    if rs and rk:
        out["co_bank"] = corr(rs[-win:], rk[-win:])
        if e_k20 is not None and e_s20 is not None:
            out["bank_ex20"] = round((e_k20 - e_s20) * 100, 2)
    out["syn5"] = round(chg(syn, 5) * 100, 2) if chg(syn, 5) is not None else None
    out["syn20"] = round(e_s20 * 100, 2) if e_s20 is not None else None
    out["bank5"] = round(chg(bank_c or [], 5) * 100, 2) if chg(bank_c or [], 5) is not None else None
    for k in ("co20", "co60", "co_bank"):
        if out[k] is not None:
            out[k] = round(out[k], 3)
    return out


# ------------------------------------------------------------------ 结论
def classify(br, ti, sz, re_):
    """把四个维度拼成**一个状态 + 一串证据**。

    顺序即优先级（先硬否决，再讲结构）：跟跌大盘 > 独苗 > 防御切换 > 扩散 > 分化。
    不做 0~100 的合成分：加权是拍脑袋，人也没法核对；给状态 + 数字更经得起追问。
    """
    ev = []
    st_ = "分化震荡"
    gap = ti.get("gap")
    up = br.get("up_ratio") or 0
    thick = br.get("thick")
    # thick 算不出来（K 线不足）时**不许写 0%**——那是在说一句没数据支撑的话。
    th_txt = f"20 日为正 {thick:.0%}" if thick is not None else "20 日为正（K线不足，未算）"
    th_ok = thick is not None and thick >= THICK_GOOD
    nb = br.get("n_board")
    up_txt = f"各面板平均上涨 {up:.0%}" if nb else f"上涨 {up:.0%}"
    ex20 = re_.get("ex20")
    co20 = re_.get("co20")
    bank_ex = re_.get("bank_ex20")
    bank5, syn5 = re_.get("bank5"), re_.get("syn5")

    if ex20 is not None and ex20 <= EX_BAD and (co20 or 0) >= CO_FOLLOW:
        st_ = "跟跌大盘"
        ev.append(f"20 日超额 {ex20:+.1f}pp 且与上证相关 {co20:.2f}——没有独立性，跌是跟着跌")
    elif gap is not None and gap >= GAP_SOLO and up < UP_WEAK:
        st_ = "独苗拉升"
        ev.append(f"龙一领先龙二 {gap:+.0f}pp，但"
                  f"{'各面板平均上涨' if nb else '上涨家数'}只有 {up:.0%}"
                  f"（涨超5% {br.get('big_up')} 家）——一家在走，板块没跟")
    elif (bank_ex is not None and bank_ex >= BANK_SWITCH and (bank5 or 0) > 0
          and (syn5 or 0) < 0):
        st_ = "防御切换"
        ev.append(f"银行 5 日 {bank5:+.1f}% 而这条线 {syn5:+.1f}%，"
                  f"银行 20 日跑赢 {bank_ex:+.1f}pp——钱在往防御端躲")
    elif up >= UP_GOOD and th_ok:
        st_ = "扩散上行"
        ev.append(f"{up_txt}、{th_txt}、涨停 {br.get('zt')} 家——在扩散")
    else:
        ev.append(f"{up_txt}、{th_txt}——既没扩散也没崩")

    if sz.get("style") and sz["style"] != "样本不足":
        ev.append(f"{sz['style']}（领涨股市值分位 {sz.get('top_rank')}，"
                  f"市值-涨幅相关 {sz.get('corr')}）")
    if co20 is not None:
        ev.append(f"与上证 20 日相关 {co20:.2f}" +
                  ("（高度同步）" if co20 >= CO_FOLLOW else "（走自己的）"))
    if bank_ex is not None:
        ev.append(f"银行 20 日超额 {bank_ex:+.1f}pp")
    return {"state": st_, "evidence": ev}


def analyze(name, boards, idx_c, bank_c, more, names=None, per_board=40,
            rows=None, prog=None, snap=None, base=None):
    """一条主线的内部结构。

    boards: [(板块名, {"c": [...], "members": [...]}), ...]
            （该主线的方向板指，来自 m34 的 K 线缓存；members 是成分股代码）
    rows:   已构造好的结构行（**新链路**，来自 `rows_from_snap`）。给了就不再逐只查。
    more:   {code: get_more_info 结果}（旧链路，仅测试与离线用）
    """
    names = names or {}
    syn = synth_index([k.get("c") for _, k in boards])
    if rows is None:
        rows, seen = [], set()
        for _, k in boards:
            for code in (k.get("members") or [])[:per_board]:
                if code in seen:
                    continue
                seen.add(code)
                r = stock_row(code, more.get(code), names.get(code))
                if r:
                    rows.append(r)
    if not rows:
        return None
    br = breadth_mix(rows)
    ti = tier(rows)
    sz = size_style(rows)
    re_ = resonance(syn, idx_c, bank_c)
    cl = classify(br, ti, sz, re_)
    return {"name": name, "n": br["n"], "n_board": br.get("n_board"),
            "breadth": br, "tier": ti,
            "size": sz, "res": re_, "state": cl["state"], "evidence": cl["evidence"],
            "syn5": re_.get("syn5"), "syn20": re_.get("syn20"),
            "boards": [n for n, _ in boards]}
