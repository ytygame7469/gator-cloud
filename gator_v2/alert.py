# -*- coding: utf-8 -*-
"""盘中异动识别 · 纯计算层（无 IO、无网络、可单测）。

设计依据见 `docs/异动识别_预警版面_专家小组方案_v1.md`（含两条被实测否掉的单指标）。
这里只保留结论，踩坑理由写在对应常量旁边——**改阈值前先读那一行注释**。

一句话：异动 = 「幅度够 + 速度够 + 有量 + 不是低价票的 1 分钱抖动」四条件同时成立。
    · 只看 %/分钟  → 全是 1~1.5 元票（1.09 元跳 1 分钱 = 0.92%，22s 就是 2.5%/min）
    · 只看 tick/分钟 → 全是 300~600 元高价股（593 元抖 ±0.15% = 几百 tick/min）
两个指标各自偏向一端，**必须取交集**，这是本模块最核心的一条。
"""

# ============ 阈值（全部未回测，先记录后调参） ============
SURGE_PCT = 0.40        # 窗口内净幅度 ≥ 0.4%（沿用 TICK 引擎 §21 K 组标定）
SURGE_VPM = 0.80        # 速度 ≥ 0.8 %/分钟（同上）
SURGE_D_AMT = 300.0     # 窗口内成交额增量 ≥ 300 万元（挡掉挂单稀疏的假跳档）
LIQ_AMT = 2000.0        # 流动性门槛：当日累计成交额 ≥ 2000 万元（低于此不参与异动判定）
LOWPX = 3.00            # 低价保护门槛（元）：低于此价，0.01 元抖动就 >0.3%
LOWPX_TICKS = 3.0       # 低价票另需走过 ≥ 3 个 tick（0.01 元/个）
VOL_X = 5.0             # 巨量：窗口成交额增速 ≥ 5× 当日均额/分钟
VOL_MIN_AMT = 1000.0    # 巨量：窗口增量 ≥ 1000 万元（否则小票一根针也叫巨量）

# ---- 板块级（V4.2 S4）----
# 板块异动和个股异动的判据**不能共用**：个股看「速度」，板块看「结构变化」。
# 板指是市值加权，一两只大票就能拉起来，所以板指急拉必须配「家数」才能定性；
# 反过来「集中涨停」是结构事件，板指可能只涨 0.5% 也要报。
SEC_WIN_S = 300.0       # 观察窗口 5 分钟（与 tick 引擎异动窗口同量级）
SEC_SURGE_PCT = 1.20    # 板指窗口内涨幅 ≥1.2%（行业板指 5 分钟涨这么多很罕见）
SEC_DROP_PCT = -1.50    # 板指窗口内跌幅 ≤-1.5%（杀板块比拉板块更快，阈值给宽一点）
SEC_ZT_N = 3            # 窗口内同一行业新增涨停 ≥3 家 → 集中涨停
SEC_ZB_N = 2            # 窗口内同一行业新增炸板 ≥2 家 → 集中炸板
SEC_MIN_ZT = 2          # 板指急拉时线内至少要有 2 家涨停，否则是权重股拉的假板块行情

# 冷却（分钟）。键必须是 (kind, code)——旧 gator_watch/rules.py 用规则名做键，
# code="*" 时第一只命中的票会吃掉整条规则的冷却窗口，其余票全部静默。**不能重犯。**
COOL_MIN = {
    "surge": 3, "dump": 3,
    "seal": 5, "unseal": 10,
    "volume": 15,
    "high": 30, "low": 30,
    # 板块级：一个板块一天会反复触发同一判据，冷却给足，否则整页都是同一个板块。
    # 但升级（P3→P2）不受冷却限制，见 Dedup.allow。
    "sector_surge": 15, "sector_drop": 15,
    "sector_zt": 20, "sector_zb": 20,
}

KIND_CN = {
    "surge": "急拉", "dump": "急跌",
    "seal": "封板", "unseal": "炸板",
    "volume": "巨量",
    "high": "新高", "low": "新低",
    "sector_surge": "板块急拉", "sector_drop": "板块急跌",
    "sector_zt": "集中涨停", "sector_zb": "集中炸板",
    # 东财独有事件：我方快照差分没到阈值，但东财报了。
    # stamp() 会用 KIND_CN.get(kind, kind) 重算 kind_cn，所以这里不登记的话
    # 页面就会把中文「东财事件」覆盖成裸的 "em"（实测踩过）。
    "em": "东财事件",
}

LEVEL_CN = {"P1": "紧急", "P2": "重要", "P3": "记录"}


def _f(v, d=None):
    try:
        if v is None or v == "" or v == "-":
            return d
        return float(v)
    except (TypeError, ValueError):
        return d


def tick_pct(px):
    """一个最小变动价位（0.01 元）占当前价的百分比。

    1.09 元 → 0.917%；593 元 → 0.0017%。这个数量级差 500 倍，
    就是「低价票用 %/分钟已失真」与「高价票用 tick/分钟已失真」的同一个根源。
    """
    p = _f(px, 0) or 0
    return (0.01 / p * 100) if p > 0 else None


def norm_snap(raw):
    """把数据源的裸 dict 归一到 {code: {...}}。

    raw: 新浪 `Market_Center.getHQNodeData` 的 items（字段全是字符串）。
    输出字段：px 现价 / chg 涨幅% / amt 成交额(元) / turn 换手% / name / prev 昨收
              / nmc 流通市值(亿元)
    """
    out = {}
    for it in (raw or []):
        c = str(it.get("code") or "").strip()
        if not c or len(c) != 6:
            continue
        px = _f(it.get("trade"), 0) or 0
        if px <= 0:                      # 停牌/未开盘：现价 0，不参与差分
            continue
        out[c] = {
            "code": c,
            "name": (it.get("name") or "").strip(),
            "px": px,
            "prev": _f(it.get("settlement"), 0) or 0,
            "chg": _f(it.get("changepercent"), 0) or 0,
            "amt": _f(it.get("amount"), 0) or 0,
            "turn": _f(it.get("turnoverratio"), 0) or 0,
            "high": _f(it.get("high"), 0) or 0,
            "low": _f(it.get("low"), 0) or 0,
            "open": _f(it.get("open"), 0) or 0,
            # 流通市值：新浪原始 nmc 单位是**万元**，这里统一折算成**亿元**（与 board.py 同口径）。
            # m36 判「大票领涨还是小票领涨」要用，白拿的一列，不额外发请求。
            # 缺失给 None 而不是 0——0 会被下游当成「市值极小」，直接判成小票。
            "nmc": (round(_f(it.get("nmc"), 0) / 1e4, 2)
                    if (_f(it.get("nmc"), 0) or 0) > 0 else None),
        }
    return out


def diff_snap(a, b, dt, prog=None):
    """两轮快照差分 → 异动候选（急拉/急跌/巨量）。

    a / b  : 上一轮 / 本轮 `norm_snap` 结果。
    dt     : **两轮的实际间隔（秒）**。必须>0；
             **不要传全局 Δt**——56 页扫描不是同一瞬间，前后页能差 1~2 秒，
             速度要按「本票两轮的实际时间差」算（v1 简化为统一 dt，留出 per-code ts 的扩展位）。
    prog   : 当日量能进度(0~1]，用于「当日均额/分钟」，None 时按全天处理。

    返回 [{code,name,px,chg,d_pct,vpm,tpm,ticks,tick_pct,d_amt,kind,why}]
    """
    if not a or not b or not dt or dt <= 0:
        return []
    per_min = 60.0 / float(dt)
    prog = 1.0 if not prog or prog <= 0 else min(1.0, float(prog))
    out = []
    for c, y in b.items():
        x = a.get(c)
        if not x:
            continue
        px, p0 = y["px"], x["px"]
        if px <= 0 or p0 <= 0:
            continue
        # 流动性门槛：成交额太小，差分出来的速度没有意义（挂单稀疏跳一档就是 1%）
        if y["amt"] < LIQ_AMT * 1e4:
            continue
        d_pct = (px / p0 - 1) * 100
        if d_pct == 0:
            continue
        vpm = d_pct * per_min
        tp = tick_pct(px) or 0
        ticks = (d_pct / tp) if tp > 0 else 0
        d_amt = y["amt"] - x["amt"]        # 元
        # ① 幅度 ② 速度 ③ 有量 ④ 低价保护 —— 四条件同时成立才算急拉/急跌
        if (abs(d_pct) >= SURGE_PCT
                and abs(vpm) >= SURGE_VPM
                and d_amt >= SURGE_D_AMT * 1e4
                and not (px < LOWPX and abs(ticks) < LOWPX_TICKS)):
            out.append({
                "code": c, "name": y["name"], "px": round(px, 3), "chg": round(y["chg"], 2),
                "d_pct": round(d_pct, 3), "vpm": round(vpm, 2),
                "tpm": round(ticks * per_min, 1), "ticks": round(ticks, 1),
                "tick_pct": round(tp, 3), "d_amt": round(d_amt / 1e4, 1),
                "kind": "surge" if d_pct > 0 else "dump", "why": [],
            })
            continue
        # 巨量（价格没怎么动但成交额爆）：方向未定，单独一类
        # 窗口均额 = (当日额/进度) / 240 → 每分钟该有的额；窗口增量 / (窗口均额 × dt/60)
        avg_per_min = (y["amt"] / prog) / 240.0
        if avg_per_min > 0 and d_amt >= VOL_MIN_AMT * 1e4:
            x_ratio = d_amt / (avg_per_min * (dt / 60.0))
            if x_ratio >= VOL_X:
                out.append({
                    "code": c, "name": y["name"], "px": round(px, 3), "chg": round(y["chg"], 2),
                    "d_pct": round(d_pct, 3), "vpm": round(vpm, 2),
                    "tpm": round(ticks * per_min, 1), "ticks": round(ticks, 1),
                    "tick_pct": round(tp, 3), "d_amt": round(d_amt / 1e4, 1),
                    "kind": "volume", "x_ratio": round(x_ratio, 2), "why": [],
                })
    out.sort(key=lambda r: -(abs(r.get("vpm") or 0)))
    return out


def seal_state(q, lp):
    """是否封住涨停 / 跌停。

    为什么要单独判而不靠速度：**封板之后价格不再变化，速度恒为 0**。
    用速度去找封板永远找不到——这与 §21「封板票内外盘口径完全失效」是同一条教训的另一个面。

    q : {px, prev, chg, high, low, name}
    lp: 涨停幅度（10/20/30/5），来自 ledger.limit_pct
    返回 "up" / "down" / None
    """
    px, prev = _f(q.get("px"), 0) or 0, _f(q.get("prev"), 0) or 0
    if px <= 0 or prev <= 0:
        return None
    lim = _f(lp, 10) or 10
    up = round(prev * (1 + lim / 100), 2)
    dn = round(prev * (1 - lim / 100), 2)
    if abs(px - up) < 0.005:
        return "up"
    if abs(px - dn) < 0.005:
        return "down"
    return None


def seal_events(prev_map, cur_snap, lp_map):
    """封板/炸板**状态迁移**事件（不是「当前有没有封」）。

    封板状态本身每天都在变几十次，但只有「刚封上」和「刚打开」才有信息量。
    炸板尤其：它意味着排队买入的资金被打散，是当日情绪最灵敏的转折读数。

    返回 [{code,name,px,chg,kind}]，kind ∈ seal / unseal
    """
    out = []
    for c, q in (cur_snap or {}).items():
        st = seal_state(q, (lp_map or {}).get(c, 10))
        was = (prev_map or {}).get(c)
        if st == "up" and was != "up":
            out.append({"code": c, "name": q["name"], "px": round(q["px"], 3),
                        "chg": round(q["chg"], 2), "kind": "seal"})
        elif was == "up" and st != "up":
            out.append({"code": c, "name": q["name"], "px": round(q["px"], 3),
                        "chg": round(q["chg"], 2), "kind": "unseal"})
    return out


def cur_seal_map(snap, lp_map):
    """当前封板状态表，供下一轮做迁移比较。"""
    return {c: seal_state(q, (lp_map or {}).get(c, 10))
            for c, q in (snap or {}).items()}


def grade(row, ctx):
    """分级：决定「要不要吵人」。

    分级依据是**与你有没有关系**，不是「异动大小」。
    全市场最猛的异动如果和你无关，它只值 P3——否则一天 1000+ 条，
    第二天就会关掉声音，整个模块就废了。

    ctx: {"watch":set, "pos":set, "track":set, "zt":set}
    """
    if not isinstance(row, dict):
        return "P3"
    c, kind = row.get("code"), row.get("kind")
    ctx = ctx or {}
    watch, pos = ctx.get("watch") or set(), ctx.get("pos") or set()
    track, zt = ctx.get("track") or set(), ctx.get("zt") or set()

    # 自选/持仓：永远是 P1。**不参与全市场冷却名额**（见 Dedup 的 notes）
    if c in watch or c in pos:
        return "P1"
    # 板块级：板块是环境，跟你有没有这只票无关，但影响你所有票 → 固定 P2。
    # 为什么不抬 P1：板块信号每天几十条，抬到 P1 就等于天天报警，P1 立刻贬值。
    if str(kind or "").startswith("sector_"):
        return "P2"
    # 封板/炸板：市场级的情绪读数，即便与你无关也值得看一眼
    if kind in ("seal", "unseal"):
        return "P2"
    # 候选池/涨停池里的票：正在决策或正在观察
    if c in track or c in zt:
        return "P2"
    # 双源印证（东财事件也报了同一只票）→ 可信度高，抬一级
    if row.get("xver") == "both":
        return "P2"
    return "P3"


class Dedup:
    """冷却去重。**键必须是 (kind, code)**。

    旧 `gator_watch/rules.py` 用规则名做键：`code="*"` 时第一只命中的票就占掉整条规则的
    冷却窗口，其余票全部静默。那种 bug 在界面上表现为「明明在异动却一条都不报」，
    而且不会报错——静默且致命。

    另外两条与旧引擎不同、且被真实场景逼出来的规则：
      1. **同一票同一 kind 冷却期内不重复**，但**升级不过滤**（P3→P1 要能再报一次）。
      2. 自选/持仓票使用**独立命名空间**（前缀 `star:`），不被全市场冷却压掉。
         「自选股被别的票的冷却挤掉」是最容易让人彻底不信任这个模块的 bug。
    """

    def __init__(self, cool_min=None):
        self.cool = dict(cool_min or COOL_MIN)
        self._last = {}          # (kind, code) -> ts
        self._last_level = {}    # (kind, code) -> level

    def _key(self, row, level):
        c, k = row.get("code"), row.get("kind")
        star = bool(row.get("_star"))
        return (("star:" if star else "") + str(k), str(c))

    def allow(self, row, level, now=None):
        """是否允许产出。会同时记录时间戳（调用即占据冷却位）。"""
        now = now or _now()
        key = self._key(row, level)
        cool = self.cool.get(row.get("kind"), 5) * 60
        last = self._last.get(key)
        prev_level = self._last_level.get(key)
        if last is not None and now - last < cool:
            # 升级（P3→P2/P1）必须放行：同一件事变得更严重，不该被自己的冷却挡住
            if prev_level and _rank(level) > _rank(prev_level):
                self._last[key] = now
                self._last_level[key] = level
                return True
            return False
        self._last[key] = now
        self._last_level[key] = level
        return True

    def reset(self):
        self._last.clear()
        self._last_level.clear()

    def size(self):
        return len(self._last)


def _rank(level):
    return {"P1": 3, "P2": 2, "P3": 1}.get(level, 0)


def _now():
    import time
    return time.time()


def stamp(rows, ts=None, hm=None, day=None, ctx=None):
    """给候选补上时间戳/等级/中文名，并压成前端直接可渲染的形状。

    **不做冷却过滤**（那一步单独调 `Dedup.allow`），这样测试能分开验：
    判据错了要能定位到 `diff_snap`，去重错了要能定位到 `Dedup`。
    """
    from datetime import datetime
    d = datetime.now() if ts is None else ts
    day = day or d.strftime("%Y%m%d")
    hm = hm or d.strftime("%H:%M:%S")
    out = []
    for r in (rows or []):
        r = dict(r)
        r["day"] = day
        r["hm"] = hm
        r["kind_cn"] = KIND_CN.get(r.get("kind"), r.get("kind"))
        lv = grade(r, ctx)
        r["level"] = lv
        r["level_cn"] = LEVEL_CN.get(lv, lv)
        out.append(r)
    return out


def xver_marks(rows, em_codes):
    """交叉验证 V2：把我方候选与东财事件流按「同 code」标注印证状态。

    both = 双源都报（高可信）；self = 只有我方（可能是假异动）；
           em   = 只有东财（我方漏了——通常是它触发时速度还没超过我方阈值）
    注意：**这是同 code 匹配，不是同时间匹配**。东财事件带精确 tm，
    严格对齐会要求两边窗口重叠，第一版先用宽松匹配，并在文档里写清这一点。
    """
    em = set(em_codes or ())
    for r in (rows or []):
        if r.get("code") in em:
            r["xver"] = "both"
        else:
            r["xver"] = r.get("xver") or "self"
    return rows


def em_only(rows, em_codes, name_map=None):
    """东财报了但我方没报 → 补漏条目（xver=em，level 由 grade 定，默认 P3）。

    不把它们混进主判定（否则等于让外部源的阈值决定我方结论），
    而是单列，页面标「东财独有」——**看得见比混得清更重要**。
    """
    have = {r.get("code") for r in (rows or [])}
    out = []
    for c in (em_codes or ()):
        if c in have:
            continue
        nm = (name_map or {}).get(c) or ""
        out.append({"code": c, "name": nm, "kind": "em", "kind_cn": "东财事件",
                    "xver": "em", "why": ["仅东财事件命中，我方差分未达阈值"]})
    return out


def sector_events(sec_now, sec_prev, dt_win, zt_new, zb_new,
                  ind_zt_n=None, names=None):
    """板块级异动（V4.2 S4）：板指急拉/急跌 + 行业集中涨停/集中炸板。

    为什么板块要和个股分开判：
      · 个股异动的核心是**速度**（%/分钟），板块不是——板指是市值加权，
        两只权重股拉一下板指就红了，速度能过阈值但板块里其他票一分没动。
        所以板指急拉必须配「线内涨停家数」做二次确认（SEC_MIN_ZT），否则全是假信号。
      · 反过来「集中涨停」是**结构事件**：同行业 5 分钟内新增 3 家涨停，
        板指可能只涨 0.5%（权重没动、小票在涨停），但这是最真实的板块启动信号。
        所以这条判据**不看板指**。

    参数：
      sec_now / sec_prev : {"881xxx": 板指涨跌幅%} 当前 / 窗口起点
      dt_win             : 两点间实际秒数（<60s 不出板指类判定，样本太短）
      zt_new / zb_new    : {"行业名": [{"code","name",...}]} 窗口内**新增**的涨停/炸板
      ind_zt_n           : {"行业名": 当前涨停总数}，用于 SEC_MIN_ZT 二次确认
      names              : {"881xxx": 板名}

    返回的行与个股行同形（code 用板指代码），直接进 stamp()/Dedup 同一条流水线。
    """
    out = []
    dt_win = float(dt_win or 0)
    sec_now = sec_now or {}
    sec_prev = sec_prev or {}
    ind_zt_n = ind_zt_n or {}
    names = names or {}

    # ① 板指急拉 / 急跌：窗口够长才算（15s 两点的差值是噪声，不是趋势）
    if dt_win >= 60 and sec_prev:
        for code, p_now in sec_now.items():
            p_prev = sec_prev.get(code)
            if p_prev is None or p_now is None:
                continue
            d = float(p_now) - float(p_prev)
            if SEC_DROP_PCT <= d < SEC_SURGE_PCT:
                continue
            name = names.get(code) or code
            kind = "sector_surge" if d > 0 else "sector_drop"
            ztn = ind_zt_n.get(name)
            # 急拉要有线内涨停背书；急跌不需要（跌不需要理由，只需要证据）
            if kind == "sector_surge" and (ztn or 0) < SEC_MIN_ZT:
                continue
            why = [f"{dt_win/60:.1f}分钟板指{d:+.2f}%",
                   f"当日板指{float(p_now):+.2f}%"]
            if ztn is not None:
                why.append(f"线内涨停{ztn}家")
            out.append({"code": code, "name": name, "kind": kind,
                        "board_pct": round(float(p_now), 2),
                        "d_pct": round(d, 2), "win_s": int(dt_win),
                        "n": ztn, "why": why})

    # ② 集中涨停：不看板指，只看结构
    for ind, rows in (zt_new or {}).items():
        if len(rows) < SEC_ZT_N:
            continue
        names = [r.get("name") or r.get("code") for r in rows[:6]]
        out.append({"code": f"IND:{ind}", "name": ind, "kind": "sector_zt",
                    "n": len(rows), "stocks": names,
                    "why": [f"{SEC_WIN_S/60:.0f}分钟内新增涨停{len(rows)}家",
                            "同期新增：" + "、".join(nm for nm in names if nm)]})

    # ③ 集中炸板：同行业窗口内 ≥2 家炸板。这条比集中涨停更该报——
    #    涨停是「有人在买」，炸板是「买的人跑了」，后者对持仓的伤害是即时的。
    for ind, rows in (zb_new or {}).items():
        if len(rows) < SEC_ZB_N:
            continue
        names = [r.get("name") or r.get("code") for r in rows[:6]]
        out.append({"code": f"IND:{ind}", "name": ind, "kind": "sector_zb",
                    "n": len(rows), "stocks": names,
                    "why": [f"{SEC_WIN_S/60:.0f}分钟内炸板{len(rows)}家",
                            "同期炸板：" + "、".join(nm for nm in names if nm)]})
    return out

