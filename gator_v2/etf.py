# -*- coding: utf-8 -*-
"""etf.py —— ETF 监测纯计算层（m5，输出挂 STATE["modules"]["m33"]）。

方案：docs/ETF监测_专家小组方案_v1.md（已定稿）。本文件**只做计算，不发任何网络请求**，
与 server.py 的数据链路（_etf_pv / _etf_xver / etf_loop）严格分层——这样
_probe/test_etf.py 可以不 import server 直接全量单测。

四条从实测里钉死的铁律（方案 §2.4 / §3.3 / §3.5 / v5.2 修订）：
  1. **盘中没有 IOPV**：用「现价/T-1 净值−1」算出来的不是折溢价，是「今日涨跌+折溢价」
     的混合物（510500 实测：当日涨幅 −1.47%，"溢价" −1.46%，纯复述涨跌幅）。
     所以折溢价只有两档真值：盘前（昨收/昨净值，9:15 前）与盘后（今收/今夜净值，20:00 后）；
     盘中主指标改用「指数偏离」= (1+ETF涨幅)/(1+指数涨幅) − 1。
  2. **量比必须除日内进度**：ETF 尾盘放量比个股更集中（收盘套利盘），
     今日累计额不除 _CURVE 进度，14:00 算出的量比只有全天的 ~40%。
  3. **行情主源必须是本地 TQ 快照**（v5.2 修正）：`get_market_data` 的「今日那根日K」
     盘中**不会自己刷新**——2026-10-29 09:44/09:45/09:47 三连拍：510300 价格额都在动
     （在客户端行情里），159915/588000/512480 三个字段三次完全冻结，同期新浪已走 0.15%。
     → 日K只做**历史基准**（近5日均额），实时现价/涨幅/累计额一律走快照（get_pricevol）。
  4. **外部源只做交叉验证**：ETF 清单+名称外部取一次落盘（TQ 枚举不到 ETF），
     新浪每 15min 用池内 40 只对一个价/涨幅/成交额；东财再作第三意见（带熔断）。
     复核没做要显式写「未复核」，不能长得像「复核通过」。
"""
import time
from datetime import datetime

# —— 阈值与常量总表（方案 §5，全部未回测，先上线记录） ——
GUARD_RATIO = 1.5      # 护盘①：宽基量比 ≥ 1.5
GUARD_DN_RATIO = 0.60  # 护盘②：全市场跌家占比 ≥ 60%
GUARD_ALPHA = 0.5      # 护盘③：宽基均涨 > 全市场中位涨幅 + 0.5pp
GUARD_MIN_N = 2        # 护盘④：至少 2 只核心宽基同时满足
ETF_RATIO_ALERT = 2.0  # 量能异动：量比 ≥ 2.0
ETF_MIN_AMT_YI = 1.0   # 量能异动：绝对额 ≥ 1 亿元
RATIO_BASE_DAYS = 5    # 量比基准：近 5 日均额（单日可跳 3 倍，昨日做基准会被噪音打穿）
SECTOR_MISMATCH = 2.0  # V3：ETF 涨幅与板块指数差 > 2pp → sector_mismatch
EM_COOLDOWN_MIN = 30   # 东财连续 2 次空 → 熔断 30 分钟
EM_FULL_EVERY_MIN = 15 # 东财全量复核间隔
DETAIL_RPM = 10        # 详情类（日K/净值）每分钟上限
POOL_MAX = 40          # 关注池上限（含核心宽基）

PREM_OPEN_END = 915    # 折溢价(盘前) 窗口：now_hm < 915 才有值（昨收/昨净值，两个都是"昨天的"）
PREM_CLOSE_AT = 2000   # 折溢价(盘后)：20:00（hhmm 整数，与 hm_now 同格式）后回填
CORE_WIDE = ["510300", "510050", "510500", "159919",
             "159915", "588000", "512100", "512880"]


def hm_now(dt=None):
    """当前时刻 hhmm 整数（如 14:05 → 1405）。测试可传 dt。"""
    dt = dt or datetime.now()
    return dt.hour * 100 + dt.minute


def calc_ratio(today_amt_yi, base5_yi, prog):
    """量比 = (今日累计额/日内进度) / 近5日均额。

    prog 是 _CURVE 进度（0~1），由调用方传（server._expected_progress()）——
    本层不 import server，进度算法变更只改一处。
    返回 None 的三种情况都不该被读成 0：分母缺失就是缺失。
    """
    try:
        amt = float(today_amt_yi or 0)
        base = float(base5_yi or 0)
        p = float(prog or 0)
    except (TypeError, ValueError):
        return None
    if base <= 0 or p <= 0.02:
        return None
    return round(amt / p / base, 3)


def dev_index(etf_pct, idx_pct):
    """指数偏离（盘中主指标）：(1+ETF涨幅)/(1+指数涨幅) − 1，单位 pp。

    只反映「ETF 相对它声称跟踪的指数」的偏离，不含申赎套利信息；
    与折溢价是两列不同东西，前端表头必须分开写死。
    """
    try:
        e = float(etf_pct)
        i = float(idx_pct)
    except (TypeError, ValueError):
        return None
    # 分母保护：板指涨幅 −100% 是「数据坏了」的典型值（盘前日K出现 close=0 的空根时
    # 相邻两根相除就是 −100%），不是真实行情。除零会直接把整轮 etf_loop 打挂。
    if i <= -100.0:
        return None
    return round(((1 + e / 100.0) / (1 + i / 100.0) - 1) * 100, 3)


def prem_open(prev_close, nav_t1, now_hm=None):
    """折溢价(盘前) = 昨收盘价/昨日净值 − 1。仅 now_hm < 915 有值。

    为什么窗口卡 915：9:15 起场内价是今天的竞价价，分母却还是昨天的净值，
    算出来的又是混合物。9:15 前「昨收 vs 昨净值」两个都是昨天的，才是真折溢价。
    """
    now_hm = hm_now() if now_hm is None else now_hm
    if now_hm >= PREM_OPEN_END:
        return None
    try:
        px = float(prev_close or 0)
        nv = float(nav_t1 or 0)
    except (TypeError, ValueError):
        return None
    if px <= 0 or nv <= 0:
        return None
    return round((px / nv - 1) * 100, 2)


def prem_close(close_px, nav_today, nav_day, day, now_hm=None):
    """折溢价(盘后) = 今收盘价/今夜公布净值 − 1。20:00 后且回填的净值确属今日才给值。

    T 日净值 20:00~23:00 才披露且可能缺：nav_day != day 一律 None（缺失就空着，
    绝不拿 T-1 净值顶替——那是本文件开头钉死的错误做法）。
    """
    now_hm = hm_now() if now_hm is None else now_hm
    if now_hm < PREM_CLOSE_AT:
        return None
    try:
        px = float(close_px or 0)
        nv = float(nav_today or 0)
    except (TypeError, ValueError):
        return None
    if px <= 0 or nv <= 0:
        return None
    if not nav_day or not day or str(nav_day) != str(day):
        return None
    return round((px / nv - 1) * 100, 2)


# ---------------------------------------------------------------------------
# 行构造
# ---------------------------------------------------------------------------

def wide_rows(rows_map, codes, base_map, prog, med_pct=None):
    """核心宽基行。rows_map: {code: {name,now,pct,amt_yi}}；base_map: {code: 近5日均额亿}。

    alpha = 涨幅 − 全市场中位涨幅（相对强度，护盘③的原料）。
    折溢价三列（prem_open/prem_close/dev）在这里只放占位 None，
    由 server 在拿到净值/指数涨幅后回填——本层保持纯计算、不碰网络。
    """
    out = []
    for c in codes:
        r = rows_map.get(c)
        if not r:
            continue
        pct = r.get("pct")
        alpha = (round(pct - med_pct, 2)
                 if pct is not None and med_pct is not None else None)
        out.append({
            "code": c, "name": r.get("name") or c,
            "now": r.get("now"), "pct": pct,
            "amt_yi": r.get("amt_yi"),
            "ratio": calc_ratio(r.get("amt_yi"), (base_map or {}).get(c), prog),
            "alpha": alpha,
            "prem_open": None, "prem_close": None, "dev": None,
            "cross": False,
        })
    return out


def guard_radar(wide, dn_ratio, med_pct, limits=None):
    """护盘雷达：四条判据**同时成立才报**（方案 §2.1）。

    ① 宽基量比中位数 ≥ GUARD_RATIO
    ② 全市场跌家占比 ≥ GUARD_DN_RATIO（复用 _sina_breadth 的 down/total）
    ③ 宽基平均涨幅 > 全市场中位涨幅 + GUARD_ALPHA
    ④ ≥ GUARD_MIN_N 只同时满足「量比≥1.5 且 相对强度≥0.5」
    ④ 不是①③的复读：①③看的是整体，④看的是「有几只同时在扛」，
       一只 510300 独扛可能是国家队定向，四只全扛才是配置盘行为。
    """
    lm = dict(guard_ratio=GUARD_RATIO, guard_dn_ratio=GUARD_DN_RATIO,
              guard_alpha=GUARD_ALPHA, guard_min_n=GUARD_MIN_N)
    if limits:
        lm.update({k: v for k, v in limits.items() if v is not None
                   and k in lm})
    ratios = [w.get("ratio") for w in wide if w.get("ratio") is not None]
    pcts = [w.get("pct") for w in wide if w.get("pct") is not None]
    med_ratio = sorted(ratios)[len(ratios) // 2] if ratios else None
    mean_pct = (sum(pcts) / len(pcts)) if pcts else None

    cond1 = med_ratio is not None and med_ratio >= lm["guard_ratio"]
    cond2 = dn_ratio is not None and dn_ratio >= lm["guard_dn_ratio"]
    cond3 = (mean_pct is not None and med_pct is not None
             and mean_pct > med_pct + lm["guard_alpha"])
    meet = [w for w in wide
            if (w.get("ratio") or 0) >= lm["guard_ratio"]
            and (w.get("alpha") or 0) >= lm["guard_alpha"]]
    cond4 = len(meet) >= lm["guard_min_n"]
    on = cond1 and cond2 and cond3 and cond4
    note = None
    if on and pcts:
        note = (f"个股跌 {round(dn_ratio * 100)}%，宽基 {len(meet)} 只放量抗跌"
                f"（{meet[0]['code']} {meet[0]['ratio']}×）")
    return {"on": on, "n": len(meet),
            "dn_ratio": round(dn_ratio, 3) if dn_ratio is not None else None,
            "med_ratio": med_ratio, "mean_pct": (round(mean_pct, 2) if mean_pct is not None else None),
            "med_pct": med_pct, "meet": [w["code"] for w in meet],
            "cond": {"ratio": cond1, "dn": cond2, "alpha": cond3, "n": cond4},
            "note": note}


def groups_out(cfg_groups, rows_map, base_map, prog, board_pct_map=None,
               cross_codes=()):
    """行业/主题分组代表行。每组只出 rep 一只——同标的多份额（银行 8 只 ETF）
    全列出等于用 8 倍权重重复同一个信号（方案 §2.2）。

    board_pct_map: {index名: 板指当日涨幅%}，有值时算 vs_index 并做 V3 背离标记；
    没映射上就 None + no_map=True（漏掉不出错，加错才出错）。
    """
    board_pct_map = board_pct_map or {}
    cross_codes = set(cross_codes or ())
    out = []
    for gname, g in (cfg_groups or {}).items():
        rep = str(g.get("rep") or "")
        r = rows_map.get(rep)
        if not r:
            out.append({"name": gname, "rep": rep, "name_rep": None,
                        "no_data": True})
            continue
        idx = g.get("index") or ""
        b_pct = board_pct_map.get(idx)
        d = {
            "name": gname, "rep": rep, "index": idx,
            "name_rep": r.get("name") or rep,
            "now": r.get("now"), "pct": r.get("pct"),
            "amt_yi": r.get("amt_yi"),
            "ratio": calc_ratio(r.get("amt_yi"), (base_map or {}).get(rep), prog),
            "board_pct": b_pct,
            "vs_index": (dev_index(r.get("pct"), b_pct)
                         if b_pct is not None and r.get("pct") is not None else None),
            "cross": rep in cross_codes,
        }
        d["mismatch"] = (d["vs_index"] is not None
                         and abs(d["vs_index"]) > SECTOR_MISMATCH)
        out.append(d)
    return out


def vol_alerts(cand_rows, limits=None, cross_codes=()):
    """量能异动：量比 ≥ 2.0 且 绝对额 ≥ 1 亿。跨境 ETF 溢价是常态，不参与预警。"""
    lm = dict(etf_ratio_alert=ETF_RATIO_ALERT, etf_ratio_min_amt_yi=ETF_MIN_AMT_YI)
    if limits:
        lm.update({k: v for k, v in limits.items() if v is not None and k in lm})
    cross_codes = set(cross_codes or ())
    out = []
    for r in cand_rows:
        if r.get("code") in cross_codes:
            continue
        ratio, amt = r.get("ratio"), r.get("amt_yi")
        if ratio is None or amt is None:
            continue
        if ratio >= lm["etf_ratio_alert"] and amt >= lm["etf_ratio_min_amt_yi"]:
            out.append({"code": r.get("code"), "name": r.get("name"),
                        "pct": r.get("pct"), "ratio": ratio, "amt_yi": amt})
    out.sort(key=lambda x: -x["ratio"])
    return out


# ---------------------------------------------------------------------------
# 交叉验证 V1~V4（方案 §3.6）
# ---------------------------------------------------------------------------

def v1_xver(main_map, chk_map, tol_pct=0.3):
    """V1 价格/涨幅双源比对（main=主源，chk=复核源）。容差 0.5% / 0.3pp。

    **低价 ETF 的涨幅容差必须按价位折算**：0.331 元的票，一个最小变动单位
    就是 0.30%——固定 0.3pp 容差会让它每天随机报警（实测 512170 差 0.302%）。
    所以 涨幅容差 = max(tol_pct, 一个价位折成的百分点×1.2)，价格越低容差越宽。

    chk_map 为空（限流/未复核）不算偏差；调用方负责把「没复核」显式说出来。

    **源未换日要跳过涨幅比对**：TQ 在开盘前会先切到新交易日（LastClose=上一交易日收盘），
    新浪要等到 9:15 竞价才切。这段时间两边「昨收」不是同一个基准，涨幅必然全偏——
    2026-11-02 08:58 实测 18/18 全部「偏」，而价格 0 偏差。拿这两个涨幅互比是在比两个分母，
    不是发现数据错误。价格仍然照比（价格与昨收无关，随时可比）。
    """
    common = [c for c in (main_map or {}) if c in (chk_map or {})]
    bad_p = bad_c = skip_c = 0
    for c in common:
        s, e = main_map[c], chk_map[c]
        sp, ep = s.get("now"), e.get("now")
        if sp and ep and ep > 0 and abs(sp / ep - 1) > 0.005:
            bad_p += 1
        # 昨收基准不同 → 涨幅不可比（记 skip，不算偏差）
        sl, el = s.get("last"), e.get("last")
        if sl and el and el > 0 and abs(sl / el - 1) > 0.002:
            skip_c += 1
            continue
        spc, epc = s.get("pct"), e.get("pct")
        if spc is not None and epc is not None:
            tol = tol_pct
            if sp and 0 < sp < 1.5:
                tol = max(tol, 100 * 0.001 / sp * 1.2)
            if abs(spc - epc) > tol:
                bad_c += 1
    return {"n_common": len(common), "bad_price": bad_p, "bad_pct": bad_c,
            "skip_pct": skip_c,
            "ok": (bad_p + bad_c) == 0 and len(common) > 0,
            "note": ("源未换日：两边昨收不同基准，涨幅已跳过比对（价格仍比过）"
                     if skip_c else None)}


def v4_xver(stock_med_ratio, wide_med_ratio):
    """V4 ETF 量能 vs 个股量能：同时 >1.5 或同时 <0.7 → consistent，否则 divergent。"""
    if stock_med_ratio is None or wide_med_ratio is None:
        return None
    a, b = float(stock_med_ratio), float(wide_med_ratio)
    if (a > 1.5 and b > 1.5) or (a < 0.7 and b < 0.7):
        return "consistent"
    return "divergent"


def cross_link(a_pct, b_pct):
    """主线联动：只输出「一致/背离」两个词 + 双方数值由调用方带。

    硬约束（方案 §2.5）：不输出任何结论性的话——一旦解释「背离意味着什么」
    就变成了预测。一方幅度 <0.05% 视为方向未定，返回 None。
    """
    try:
        a = float(a_pct)
        b = float(b_pct)
    except (TypeError, ValueError):
        return None
    if abs(a) < 0.05 or abs(b) < 0.05:
        return None
    return "一致" if (a > 0) == (b > 0) else "背离"


def em_status(em_dead, until_ts, now_ts=None):
    """东财熔断状态。空白会被读成「没有异常」，必须显式给出 ✅ / ⏳ / ❌。"""
    now_ts = time.time() if now_ts is None else now_ts
    if not em_dead:
        return {"state": "ok", "left_min": 0, "text": "东财 ✅"}
    if until_ts and now_ts < until_ts:
        left = int(round((until_ts - now_ts) / 60)) or 1
        return {"state": "cooldown", "left_min": left,
                "text": f"⏳熔断中(剩余{left}min)"}
    return {"state": "ok", "left_min": 0, "text": "东财 ✅"}


# ---------------------------------------------------------------------------
# 输入归一
# ---------------------------------------------------------------------------

def norm_sina(item):
    """新浪 etf_hq_fund 单条 → 统一行。amount 单位是**元**（新浪惯例），转亿。"""
    sym = str(item.get("symbol") or "")
    code = sym[2:] if len(sym) > 2 else str(item.get("code") or "")
    try:
        amt_yi = round(float(item.get("amount") or 0) / 1e8, 3)
    except (TypeError, ValueError):
        amt_yi = None
    try:
        pct = round(float(item.get("changepercent") or 0), 3)
    except (TypeError, ValueError):
        pct = None
    try:
        now = float(item.get("trade") or 0)
    except (TypeError, ValueError):
        now = 0.0
    return {"code": code, "name": item.get("name") or "", "now": now,
            "pct": pct, "amt_yi": amt_yi,
            "turnover": item.get("turnoverratio")}


def pick_watch(cfg, pool_max=POOL_MAX):
    """关注池 = 核心宽基 + watch + 跨境 + 分组 rep，去重截断 POOL_MAX。

    顺序即优先级：超额时先丢跨境再丢 watch 尾部，核心宽基永不丢。
    """
    seq, seen = [], set()
    for c in (list(cfg.get("core_wide") or CORE_WIDE)
              + list(cfg.get("watch") or [])
              + list(cfg.get("cross_border") or [])
              + [str(g.get("rep")) for g in (cfg.get("groups") or {}).values()
                 if g.get("rep")]):
        c = str(c)
        if c and c not in seen:
            seen.add(c)
            seq.append(c)
    return seq[:pool_max]


# ---------------------------------------------------------------------------
# TQ 快照归一（v5.2：行情主源从新浪换成 get_pricevol）
# ---------------------------------------------------------------------------

PV_NOW = ("Now", "Price", "Close", "now")
PV_LAST = ("LastClose", "PreClose", "LastClosePrice", "PreClosePrice")
PV_AMT = ("Amount", "amount")
PV_VOL = ("Volume", "Vol", "volume")


def pick_field(d, names):
    """按候选名顺序取第一个非空值（插件字段名不公开，靠实测 + 容错）。"""
    if not isinstance(d, dict):
        return None
    for k in names:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return None


def amt_to_yi(amt, vol, px):
    """成交额 → 亿元，单位**靠量价反推**而不是猜。

    用「手数×100×价格」算出应有金额，与实际值比数量级：比值≈1 当元、≈1e-4 当万元。
    这条不是洁癖：万元/元 搞错就是 10000 倍的量比，会直接把「缩量」读成「天量」。
    三个输入都缺 → None（前端显示 — ，绝不显示 0）。
    """
    try:
        a = float(amt or 0)
    except (TypeError, ValueError):
        a = 0.0
    try:
        v, p = float(vol or 0), float(px or 0)
    except (TypeError, ValueError):
        v = p = 0.0
    if a > 0 and v > 0 and p > 0:
        exp = v * 100 * p
        if exp > 0:
            return round(a / 1e8, 3) if a / exp > 0.1 else round(a / 1e4, 3)
    if a > 0:                       # 无量参照：>500万按元、否则按万元
        return round(a / 1e8, 3) if a > 5e6 else round(a / 1e4, 3)
    if v > 0 and p > 0:
        return round(v * 100 * p / 1e8, 3)
    return None


def norm_pv(d):
    """TQ get_pricevol 单条 → 统一行 {now, last, pct, amt_yi, pre}。

    涨幅一律用**昨收**（LastClose）算：日K相邻两根相除在除权日会假跌，
    昨收才是交易所口径（新浪 changepercent 同口径，交叉验证才有意义）。

    `now<=0` 有两种情况，**不能一律当坏数据丢掉**：
      · 停牌（LastClose 也没有）→ 返回 None，真的没价；
      · **今日未开盘**（TQ 已切到新交易日，Now=0 但 LastClose 正常）→
        盘前这就是正常状态，价格取昨收，`pre=True` 标记「尚未有今日成交」。
    2026-11-02 08:5x 实测：TQ 在 08:50 前后把 Now 从「昨收」清成 0.000，
    若继续返回 None，整个 ETF 关注池会变成 0 行（"tq_pv 无有效行"）。
    """
    try:
        now = float(pick_field(d, PV_NOW) or 0)
        last = float(pick_field(d, PV_LAST) or 0)
    except (TypeError, ValueError):
        return None
    pre = False
    if now <= 0:
        if last <= 0:
            return None            # 昨收也没有 → 停牌/退市，真的没价
        now, pre = last, True       # 未开盘：用昨收占位，并显式标记
    return {"now": now, "last": last, "pre": pre,
            "pct": round((now / last - 1) * 100, 3) if last > 0 else None,
            "amt_yi": amt_to_yi(pick_field(d, PV_AMT),
                                pick_field(d, PV_VOL), now)}

