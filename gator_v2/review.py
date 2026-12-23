# -*- coding: utf-8 -*-
"""市场复盘报告引擎（m30）。

================================ 需求 ================================
用户原话：「一是竞价复盘，二是开盘半个小时的复盘，三是连板梯队复盘。竞价结束后做一次，
开盘半小时做一次，再就是每小时全场复盘一次。中午收盘复盘一次，但中午复盘要全面一些，
对连板梯队、当日涨停、昨天涨停的整体，包括断板连板、几日几板，包括市场资金流向、板指
情况，要全面复盘。再就是下午 1 点半一次，2 点半一次，最后下午 3 点半彻底收盘后复盘一次。」

→ 七个时点：09:26 竞价 / 10:00 开盘半小时 / 11:00 上午整点 / 11:32 午间（**全面版**）/
  13:30 / 14:30 / 15:30 收盘（**全面版**）。

================================ 设计要点 ================================
1. **生成即冻结**。复盘的价值在于「当时看到的是什么」。若用当前数据反复重算，11:30 的
   午间复盘到收盘就变成收盘数据，事后回看全是假的。所以每份报告落盘后不再更新，
   只允许 rebuild 覆盖（显式动作）。

2. **本模块纯计算，不联网**。所有原始数据由 server 取好后通过 ctx 传进来：
   ctx = {"zt","zb","dt","prev","m2","m25","m27","mfg","sector","now"}
   这样单测可以直接喂合成数据，不需要连 TQ / 东财。

3. **两级详略**。light（5 份）：环境速览 + 梯队 + 涨停/跌停 + 断板晋级 + 结论 + 与上次对比。
   full（2 份，午间与收盘）：再加**当日涨停明细**、**昨日涨停逐票复盘**、**板指与板块资金
   流向**、**题材线**、**主线引擎快照**、**辨识度票**。

4. **过期不补**。服务若 10:30 才启动，09:26 与 10:00 两个时点已过去——补做出来的报告是
   假的（数据是 10:30 的），所以标记 skipped，宁可缺一份也不造假。

================================ 口径说明 ================================
- 涨停幅度按板块区分：北交所 30% / ST 5% / 创业科创 20% / 主板 10%（否则计数爆炸）。
- 「晋级」= 昨日涨停、今日仍涨停；「断板」= 昨日涨停、今日未涨停。
- 「几日几板」来自东财 zttj{days,ct}，主轨用 lbc（连续连板），副轨 days>lbc 为断板反包。
- 板块资金流向是**成交额环比口径**（TQ 板块日K 的 Amount 环比），不是主力净流入——
  免费源拿不到真实净流入，报告里必须写明这一点，避免被当成 L2 资金流。
"""
from datetime import datetime

# ---------------- 时点定义 ----------------
# cut: 分钟数（9:30 = 570）。grace: 允许补做的宽限分钟，超时即 skipped（不造假）。
SESSIONS = [
    {"id": "auction", "label": "竞价复盘", "hm": "09:26", "cut": 566,
     "kind": "light", "grace": 15,
     "desc": "竞价撮合后的第一手态度：高开低开结构、竞价额、一字板与核按钮"},
    {"id": "open30", "label": "开盘半小时", "hm": "10:00", "cut": 600,
     "kind": "light", "grace": 15,
     "desc": "半小时定全天基调：承接强弱、炸板与回封、晋级率首次可见"},
    {"id": "h11", "label": "上午整点", "hm": "11:00", "cut": 660,
     "kind": "light", "grace": 15,
     "desc": "午收前最后一次全场扫描：资金是否加速、梯队有无断层"},
    {"id": "midday", "label": "午间收盘复盘", "hm": "11:32", "cut": 692,
     "kind": "full", "grace": 40,
     "desc": "上半天完整截面：连板梯队/涨停明细/昨日涨停逐票/板指与资金流向，最全面的一次"},
    {"id": "h1330", "label": "午后半小时", "hm": "13:30", "cut": 810,
     "kind": "light", "grace": 15,
     "desc": "午后开盘承接：有没有资金接着做、高位板是否松动"},
    {"id": "h1430", "label": "尾盘前", "hm": "14:30", "cut": 870,
     "kind": "light", "grace": 15,
     "desc": "尾盘方向确定：封板质量、明日预期、要不要留过夜"},
    {"id": "close", "label": "收盘复盘", "hm": "15:30", "cut": 930,
     "kind": "full", "grace": 240,
     "desc": "全天定稿：完整梯队与题材、昨日涨停成绩单、板指与资金流向、明日预案"},
]

SESSION_BY_ID = {s["id"]: s for s in SESSIONS}


def now_min(dt=None):
    """当前分钟数（0~1440）。"""
    n = dt or datetime.now()
    return n.hour * 60 + n.minute


def due_sessions(minute, done, today_done_skip=None):
    """返回[(session, status)]，status ∈ due / skipped。

    done: 已生成的 id 集合；today_done_skip: 已判定跳过的 id 集合（避免每轮重复判定）。
    过期超过 grace 的时点直接 skipped——**不补做**，因为补出来的数据不属于那个时点。
    """
    out = []
    skip = today_done_skip or set()
    for s in SESSIONS:
        if s["id"] in done or s["id"] in skip:
            continue
        if minute < s["cut"]:
            continue
        lag = minute - s["cut"]
        out.append((s, "due" if lag <= s["grace"] else "skipped"))
    return out


# ---------------- 基础工具 ----------------
def limit_pct(code, name=""):
    """该票的涨停幅度（%）。按板块区分，ST 优先。"""
    c = str(code).split(".")[0]
    nm = (name or "").upper()
    if "ST" in nm:
        return 5.0
    if c.startswith(("4", "8")):
        return 30.0
    if c.startswith(("30", "68")):
        return 20.0
    return 10.0


def _f(v, default=None):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return default if x != x else x


def _is_zt(row):
    """该票今日是否涨停（含各板块幅度差异，容差 0.3%）。"""
    pct = _f(row.get("zdp"))
    if pct is None:
        return False
    return pct >= limit_pct(row.get("c") or row.get("code"), row.get("n") or row.get("name")) - 0.3


def _first_board(row):
    return int(_f(row.get("lbc"), 1) or 1) <= 1


def _days_ct(row):
    """东财 zttj：days 天 ct 板。返回 (days, ct)。"""
    tj = row.get("zttj") or {}
    return int(_f(tj.get("days"), 0) or 0), int(_f(tj.get("ct"), 0) or 0)


# ---------------- 各块计算 ----------------
def calc_env(ctx):
    """环境面：温度分、评级、周期、涨停/跌停/炸板、封板率、昨日涨停溢价。"""
    m2 = ctx.get("m2") or {}
    zt = ctx.get("zt") or []
    zb = ctx.get("zb") or []
    dt = ctx.get("dt") or []
    lu, zbn = len(zt), len(zb)
    seal = round(100.0 * lu / (lu + zbn), 1) if (lu + zbn) else None
    return {
        "temp": m2.get("total"), "rating": m2.get("rating"), "cycle": m2.get("cycle"),
        "limit_up": m2.get("limit_up") if m2.get("limit_up") is not None else lu,
        "limit_down": m2.get("limit_down") if m2.get("limit_down") is not None else len(dt),
        "dn5": m2.get("dn5"), "dn9": m2.get("dn9"),
        "zb_n": zbn, "seal_rate": m2.get("seal_rate") if m2.get("seal_rate") is not None else seal,
        "premium": m2.get("premium"),          # 昨日涨停今日平均涨幅
        "eff": m2.get("eff_limitdown"),
    }


def _breadth_ok(b):
    """宽度样本完整性闸门（2026-10-28 事故防御）。

    `_sina_breadth` 按涨幅降序翻页，一旦缓存进了不完整扫描（只扫到涨幅榜前段），
    up/down 就是系统性偏差的假读数（实测冻出过「1999涨/0跌」）。服务端已加 5000
    完整性闸门，这里再兜一层：total 非 None 但 <5000 一律当缺失处理，宁缺勿假。
    """
    if not b:
        return False
    tot = b.get("total")
    return tot is None or tot >= 5000


def calc_breadth(ctx):
    """涨跌家数与比值（新浪全市场宽度）。

    **盘前（9:35 前）一律返回空**：m2 的盘前闸门会跳过重算（防体温单假点），
    `m2.breadth` 此时还是**上一交易日收盘**的值（2026-10-26 实测：9:13 取到
    2251涨/3156跌）。直接透传会把昨天收盘的宽度写进 9:26 竞价复盘，是假读数。
    竞价阶段全市场还没成交，涨跌家数本来也不适用。
    """
    now = ctx.get("now")
    hm = now.hour * 60 + now.minute if now else None
    if hm is not None and hm < 575:
        return {"up": None, "down": None, "flat": None, "up5": None,
                "down5": None, "total": None, "ratio": None,
                "note": "盘前无成交，涨跌家数不适用（m2 宽度为上一交易日收盘值，已屏蔽）"}
    m2 = ctx.get("m2") or {}
    b = m2.get("breadth") or {}
    if not _breadth_ok(b):
        return {"up": None, "down": None, "flat": None, "up5": None,
                "down5": None, "total": None, "ratio": None,
                "note": "宽度采样不完整（疑似数据源限流），已屏蔽，宁缺勿假"}
    up, dn = b.get("up"), b.get("down")
    ratio = round(up / dn, 2) if (up and dn) else None
    return {"up": up, "down": dn, "flat": b.get("flat"),
            "up5": b.get("up5"), "down5": b.get("down5"),
            "total": b.get("total"), "ratio": ratio, "n": b.get("n")}


def calc_ladder(ctx, limit=None):
    """连板梯队（主轨）：按连续连板数分组，组内按封单额降序。

    为什么主轨用 lbc 而不是 zttj.ct：lbc 是「连续」连板，代表当下强度；
    zttj.ct 是「几天几板」的累计板数，断板一天后 ct 仍保留，用它当梯队会把
    反包票混进高标里，梯队就虚高了（副轨单独列，见 calc_sub）。
    """
    zt = ctx.get("zt") or []
    groups = {}
    for p in zt:
        b = int(_f(p.get("lbc"), 1) or 1)
        groups.setdefault(b, []).append(p)
    rows = []
    for b in sorted(groups, reverse=True):
        ps = sorted(groups[b], key=lambda p: -(_f(p.get("fund"), 0) or 0))
        rows.append({
            "boards": b, "count": len(ps),
            "names": [f"{p.get('n')}({str(p.get('hybk') or '')[:4]})" for p in ps[:limit or 10]],
            "funds": [round((_f(p.get("fund"), 0) or 0) / 1e8, 2) for p in ps[:limit or 10]],
        })
    mx = rows[0]["boards"] if rows else 0
    high = sum(r["count"] for r in rows if r["boards"] >= 3)
    return {"rows": rows, "max_board": mx, "n_high": high,
            "n_first": sum(r["count"] for r in rows if r["boards"] == 1),
            "n_lian": sum(r["count"] for r in rows if r["boards"] >= 2),
            "verdict": ladder_verdict(rows)}


def ladder_verdict(rows):
    """梯队健康度：先看「有没有断层」，再看「高位有没有人接力」。

    顺序很重要：断层（中间缺板）比最高的板数是几更重要。
    5板1家 + 4板3家 是正常高位；5板1家 + 4板0家 才是断层。
    """
    if not rows:
        return "无连板（冰点）"
    by = {r["boards"]: r["count"] for r in rows}
    mx = max(by)
    if mx <= 1:
        return f"全是首板（{by.get(1, 0)}家），无接力"
    gap = [b for b in range(2, mx) if not by.get(b)]
    if gap:
        return f"最高{mx}板但{gap[-1]}板断层，梯队不连续"
    if mx >= 4 and by.get(mx, 0) <= 1 and by.get(mx - 1, 0) <= 1:
        return (f"{mx}板独苗、{mx - 1}板{by.get(mx - 1, 0)}家、2板{by.get(2, 0)}家"
                "——高位无人接力，风险大")
    if by.get(2, 0) >= 6:
        return f"最高{mx}板、2板{by[2]}家——梯队厚实，接力氛围好"
    return f"最高{mx}板、2板{by.get(2, 0)}家，层级完整但偏薄"


def calc_sub(zt, limit=12):
    """副轨：几日几板（days > lbc 的断板反包/趋势票）。"""
    out, seen = [], set()
    for p in zt:
        days, ct = _days_ct(p)
        lbc = int(_f(p.get("lbc"), 1) or 1)
        if days > lbc and ct >= 2 and p.get("c") not in seen:
            seen.add(p.get("c"))
            ratio = days / ct if ct else 0
            out.append({
                "label": f"{days}天{ct}板",
                "tier": "紧密" if ratio <= 1.5 else "反包" if ratio <= 2.2 else "老妖",
                "code": p.get("c"), "name": p.get("n"),
                "fund_yi": round((_f(p.get("fund"), 0) or 0) / 1e8, 2),
            })
    out.sort(key=lambda r: (-int(r["label"].split("天")[0]), r["tier"]))
    return out[:limit]


def calc_stars(ctx, limit=10):
    """辨识度票：m2 已算好（弱转强/反包确认/连板中/晋级/断板各态），直接取。"""
    return (ctx.get("m2") or {}).get("stars") or []


def calc_zt_detail(zt, cap=60):
    """当日涨停明细（全面版才出）。按连板数降序、封单额降序。"""
    zt = zt or []
    rows = []
    for p in zt:
        days, ct = _days_ct(p)
        lbc = int(_f(p.get("lbc"), 1) or 1)
        rows.append({
            "code": p.get("c"), "name": p.get("n"), "boards": lbc,
            "days": f"{days}天{ct}板" if days and ct else "",
            "fund_yi": round((_f(p.get("fund"), 0) or 0) / 1e8, 2),
            "fbt": p.get("fbt"),                  # 首次封板时间（HHMMSS）
            "hy": str(p.get("hybk") or ""),
            "zdp": _f(p.get("zdp")),
            "zbc": int(_f(p.get("zbc"), 0) or 0),  # 炸板次数
        })
    rows.sort(key=lambda r: (-r["boards"], -r["fund_yi"]))
    return {"n": len(zt), "rows": rows[:cap], "truncated": len(rows) > cap}


def calc_prev(prev, cap=40):
    """昨日涨停今日成绩单：晋级率、断板、溢价、高位断板名单。

    「晋级」以**今日是否涨停**判定（含各板块幅度），不用 zdp>=9.8 一刀切：
    创业板 20cm 的票涨 12% 也可能没涨停，用固定阈值会把它们错算成晋升。
    """
    prev = prev or []
    promote, broken, rows, valid = 0, 0, [], 0
    pcts, broken_high = [], []
    for p in prev:
        pct = _f(p.get("zdp"))
        ylbc = int(_f(p.get("ylbc") or p.get("lbc"), 1) or 1)
        if pct is None:                      # 停牌/无数据，不参与统计
            continue
        valid += 1
        pcts.append(pct)
        zt_today = _is_zt({"c": p.get("c"), "n": p.get("n"), "zdp": pct})
        if zt_today:
            promote += 1
        else:
            broken += 1
            if ylbc >= 3:
                broken_high.append({"code": p.get("c"), "name": p.get("n"),
                                    "ylbc": ylbc, "zdp": round(pct, 2)})
        rows.append({"code": p.get("c"), "name": p.get("n"), "ylbc": ylbc,
                     "zdp": round(pct, 2), "zt": zt_today})
    rows.sort(key=lambda r: -r["zdp"])
    avg = round(sum(pcts) / len(pcts), 2) if pcts else None
    return {
        "n": len(prev), "valid": valid,
        "promote": promote, "broken": broken,
        "promote_rate": round(100.0 * promote / valid, 1) if valid else None,
        "avg_pct": avg,
        "broken_high": sorted(broken_high, key=lambda r: -r["ylbc"])[:8],
        "rows": rows[:cap], "truncated": len(rows) > cap,
    }


def calc_sector(sector, top=10):
    """板指情况 + 板块资金流向（成交额环比口径）。

    sector 由 server 传入：[{name, code, pct, amt_yi, amt_chg, kind}]
      pct     = 板块指数今日涨跌幅
      amt_yi  = 板块今日成交额（亿）
      amt_chg = 今日成交额 / 昨日成交额（放量倍数）
    **注意**：这是量能口径，不是 L2 主力净流入。免费源没有真实净流入，
    报告里必须标清楚，否则会被当成资金流数据误用。
    """
    sector = sector or []
    if not sector:
        return {"top": [], "bot": [], "flow": [], "note": "板块数据缺失（TQ板块日K不可用）"}
    ok = [s for s in sector if s.get("pct") is not None]
    top_list = sorted(ok, key=lambda s: -s["pct"])[:top]
    bot_list = sorted(ok, key=lambda s: s["pct"])[:top]
    # 量价四象限：放量上涨=资金主动进攻；放量下跌=抛压；缩量上涨=无量反弹
    flow = []
    for s in ok:
        chg = s.get("amt_chg")
        pct = s["pct"]
        if chg is None:
            tag = "—"
        elif pct > 0 and chg >= 1.15:
            tag = "放量上涨"
        elif pct > 0:
            tag = "缩量上涨"
        elif pct < 0 and chg >= 1.15:
            tag = "放量下跌"
        else:
            tag = "缩量下跌"
        flow.append({**s, "quad": tag})
    inflow = sorted([f for f in flow if f["quad"] == "放量上涨"],
                    key=lambda s: -(s.get("amt_chg") or 0))[:top]
    outflow = sorted([f for f in flow if f["quad"] == "放量下跌"],
                     key=lambda s: (s.get("pct") or 0))[:top]
    return {"top": top_list, "bot": bot_list, "flow": inflow,
            "outflow": outflow, "n": len(ok),
            "note": "资金流向为成交额环比口径（量能），非 L2 主力净流入"}


def calc_themes(ctx, limit=8):
    """题材线（m25）：涨停家数、最高板、龙头、细分扩散。"""
    cards = (ctx.get("m25") or {}).get("cards") or []
    out = []
    for c in cards[:limit]:
        lead = c.get("leader") or {}
        out.append({"theme": c.get("theme"), "zt_n": c.get("zt_n"),
                    "max_board": c.get("max_board"),
                    "leader": lead.get("name"), "leader_boards": lead.get("boards"),
                    "subs": c.get("subs"), "ladder": c.get("ladder")})
    return out


# ---------------- 淘股吧情绪周期复盘表 ----------------
# 口径来源：资料库《淘股吧高手复盘方法大起底》+《风一样的胖刺猬日更文集》
#   · 上半表：上涨/下跌家数、涨停/跌停家数、成交量、连板溢价、封板率、连板家数
#   · 下半表：涨停第一至第八（最强风口）、破局节点、节点记录（首阴 / 断(1)N）
#   · 情绪数据公式（原文直接照抄）：
#       大幅回撤 =（最高−收盘）/昨收 ≥ 9%
#       大面     =（最高−收盘）/昨收 ≥ 10% 且 今日炸板或昨日涨停
#       大幅回升 =（收盘−最低）/昨收 ≥ 9%
#       大肉     =（收盘−最低）/昨收 ≥ 10% 且 今日涨停
#       涨停潮   = 同板块涨停 ≥5 家（两三家不算）
#       连板形态 = 一字板 / 换手板；强弱看封板时间，下午上板算弱
PHASE_PLAN = {
    "冰点": "只记录不动手，等亏钱效应收窄、涨停家数先抬头",
    "启动期": "积极试错，只做首板与最强主线的低位板",
    "发酵期": "加重仓位，做梯队中位接力，不追高位加速",
    "高潮期": "持有但准备撤退，不追高、不加仓",
    "分歧期": "去弱留强，砍跟风只留最强，仓位减一档",
    "退潮期": "空仓休息，只处理持仓不新开仓",
}


def _q(qq, code, k):
    """从 quotes 里取单字段（无值返回 None）。键统一按字符串比，池里 c 可能是 int。"""
    if not qq:
        return None
    r = qq.get(str(code)) or qq.get(code) or {}
    return _f(r.get(k))


def tgb_phase(lu, mx, ldn, seal, prem, n_boom):
    """周期定位（六档）。跌停家数是亏钱效应的直接读数，比涨停数更早反映退潮，所以先过跌停门。

    为什么不能只看涨停数：今天涨停 55 家 + 封板率 70.5% + 连板溢价 +7.5% 看着像启动期，
    但跌停 38 家、宽度 0.71 —— 这是「涨跌两端都极端」的强分歧，不是启动。
    淘股吧原文的周期表里，跌停一列就是用来卡这个的（启动「极少」/发醇「少」/分歧「开始出现」/退潮「增多」）。
    """
    if ldn >= 30 and ((seal is not None and seal < 65) or (prem is not None and prem < 0)):
        return "退潮期", f"跌停{ldn}家且封板率/溢价同步转弱，亏钱效应主导"
    if ldn >= 20 and (seal is None or seal < 60):
        return "退潮期", f"跌停{ldn}家、封板率{seal if seal is not None else '--'}%，接力意愿流失"
    if ldn >= 16:
        return "分歧期", f"跌停{ldn}家开始扩散（涨停{lu}家、最高{mx}板），强弱两端分化"
    if mx >= 6 or lu >= 80:
        return "高潮期", f"涨停{lu}家、最高{mx}板，情绪已到亢奋区，准备撤退"
    if lu >= 60 and mx >= 4:
        return "发酵期", f"涨停{lu}家、最高{mx}板，赚钱效应在主升途中"
    if lu >= 40 and mx >= 3:
        if n_boom >= 4:
            return "启动期", f"涨停{lu}家、最高{mx}板，8 条主升判据过 {n_boom} 条"
        return "分歧期", f"涨停{lu}家但主升判据只过 {n_boom}/8，属于修复中的分歧"
    if lu >= 40:
        return "分歧期", f"涨停{lu}家、最高仅{mx}板，无高度接力"
    return "冰点", f"涨停仅{lu}家，短线资金几乎停手"


def calc_tgb(ctx, top_n=8):
    """淘股吧「情绪周期复盘表」——收盘复盘要对照的另一套坐标系。

    为什么两套分数不会打架：
    · 本系统六维分（-5~+5）是**同一天不同时点之间的相对变化**，回答「比上午好了还是差了」；
    · 淘股吧表（绝对读数）是把盘面翻译成固定栏目，回答「现在处在周期哪一段、该干什么」。
    所以报告里两者并排给，各标各的口径，不做加权合并——一合并两个坐标都失真。

    数据来源：东财情绪池（涨停/炸板/跌停/昨日涨停）+ 新浪宽度 + 本地 TQ 日K（开高低收昨收）。
    """
    m2 = ctx.get("m2") or {}
    zt = ctx.get("zt") or []
    zb = ctx.get("zb") or []
    dt = ctx.get("dt") or []
    prev = ctx.get("prev") or []
    b = m2.get("breadth") or {}
    # 盘前（9:35 前）m2 不重算，宽度还是上一交易日收盘值 → 别当今日读数写进上半表
    _now = ctx.get("now")
    if _now and (_now.hour * 60 + _now.minute) < 575:
        b = {}
    elif not _breadth_ok(b):     # 采样不完整的宽度是带偏差的假截面，宁缺勿假
        b = {}
    qq = ctx.get("quotes") or {}
    _m1b = ctx.get("m1b") or {}
    amount_cum = _f(_m1b.get("today"))
    amount_est = _f(_m1b.get("forecast"))
    _hm = (_now.hour * 60 + _now.minute) if _now else None
    # 盘中那份报告（10:00/11:00/13:30/14:30）的「成交量」是「到此刻」的累计额。
    # 直接当全天量写出来就是 0.30 万亿「地量」，读者会以为缩量——和同屏模块1b 的
    # 「预估 2.2 万亿 放量」自相矛盾。盘中用全天预估并标注，收盘（>=900）用真实累计。
    amount_intraday = _hm is not None and 570 <= _hm < 900
    amount_yi = amount_est if (amount_intraday and amount_est) else amount_cum

    lu, zbn, ldn = len(zt), len(zb), len(dt)
    # 池子为空的兜底：东财跌停池盘后经常返空（不是真 0 家跌停），直接用会把「退潮期」判成「启动期」。
    # 涨停同理。m2 的这批数字来自新浪全市场扫描 + 等效跌停折算，比空池可信。
    if not lu and m2.get("limit_up") is not None:
        lu = int(m2["limit_up"])
    if not ldn and m2.get("limit_down") is not None:
        ldn = int(m2["limit_down"])
    seal = round(100.0 * lu / (lu + zbn), 1) if (lu + zbn) else None
    zt_codes = {str(p.get("c")) for p in zt}
    zb_codes = {str(p.get("c")) for p in zb}
    prev_codes = {str(p.get("c")) for p in prev}

    def _ylbc(p):
        return int(_f(p.get("ylbc") or p.get("lbc"), 1) or 1)

    # ---- 上半表 ----
    lian_n = sum(1 for p in zt if int(_f(p.get("lbc"), 1) or 1) >= 2)
    prev_n = len(prev)
    prev_lian_n = sum(1 for p in prev if _ylbc(p) >= 2)
    # 连板溢价按「昨日连板（≥2板）」子集算，比「昨日全部涨停」更贴淘股吧口径
    lp = [_f(p.get("zdp")) for p in prev if _ylbc(p) >= 2 and _f(p.get("zdp")) is not None]
    lian_premium = round(sum(lp) / len(lp), 2) if lp else _f(m2.get("premium"))
    table = {
        "up": b.get("up"), "down": b.get("down"), "flat": b.get("flat"),
        "zt": lu, "dt": ldn, "amount_yi": round(amount_yi, 1) if amount_yi else None,
        # 盘中报告：amount_yi 是全天预估，amount_cum 是「截至时点」的真实累计
        "amount_cum": round(amount_cum, 1) if amount_cum else None,
        "amount_intraday": amount_intraday,
        # 跌停=封死口径（通达信一致）；dt_wide=宽口径（跌停附近未封死也算），供前端口径标注
        "dt_wide": m2.get("limit_down_wide"),
        "lian_premium": lian_premium, "seal_rate": seal, "lian_n": lian_n,
        "zt_yest": prev_n, "lian_yest": prev_lian_n,
    }

    # ---- 涨停第一至第八（最强风口，按行业归堆）+ 涨停潮 ----
    ind = {}
    for p in zt:
        k = str(p.get("hybk") or "").strip() or "其他"
        ind.setdefault(k, []).append(p)
    fq = []
    for k, ps in ind.items():
        ps.sort(key=lambda p: (-int(_f(p.get("lbc"), 1) or 1), -(_f(p.get("fund"), 0) or 0)))
        fq.append({"name": k, "zt_n": len(ps),
                   "max_board": int(_f(ps[0].get("lbc"), 1) or 1),
                   "leader": ps[0].get("n")})
    fq.sort(key=lambda r: (-r["zt_n"], -r["max_board"]))
    chao = [r["name"] for r in fq if r["zt_n"] >= 5]

    # ---- 破局节点 / 首阴节点 / 断板梯队 ----
    by = {}
    for p in zt:
        bd = int(_f(p.get("lbc"), 1) or 1)
        by.setdefault(bd, []).append(p)
    mx = max(by) if by else 0
    high_names = [p.get("n") for p in
                  sorted(by.get(mx, []), key=lambda p: -(_f(p.get("fund"), 0) or 0))][:5]
    first_yin, duan = [], {}
    for p in prev:
        y = _ylbc(p)
        pct = _f(p.get("zdp"))
        if pct is None:
            continue
        still = _is_zt({"c": p.get("c"), "n": p.get("n"), "zdp": pct})
        if y >= 3 and pct < 0:
            first_yin.append({"name": p.get("n"), "ylbc": y, "pct": round(pct, 2)})
        if y >= 2 and not still:
            duan.setdefault(f"断(1){y}", []).append(p.get("n"))
    first_yin.sort(key=lambda r: (-r["ylbc"], r["pct"]))
    nodes = {
        # 注意 by 的值是「票的列表」不是家数：直接 by.get(mx, 0) 会把列表当数字塞进报告
        "high": {"board": mx, "n": len(by.get(mx, [])) if mx else 0, "names": high_names},
        "next_break": f"{mx}进{mx + 1}" if mx else "--",
        "first_yin": first_yin[:6],
        "duan": [{"tag": k, "names": v[:6], "n": len(v)}
                 for k, v in sorted(duan.items(), key=lambda kv: -int(kv[0][4]))],
    }

    # ---- 大面 / 大肉 / 大幅回撤 / 大幅回升（需要开高低收，来自 TQ 日K）----
    dist = {"big_drawdown": 0, "big_face": 0, "big_recover": 0, "big_meat": 0,
            "sample": 0}
    for code in zt_codes | zb_codes | prev_codes:
        hi, lo = _q(qq, code, "high"), _q(qq, code, "low")
        cl, pc = _q(qq, code, "price"), _q(qq, code, "last_close")
        if not (hi and lo and cl and pc):
            continue
        dist["sample"] += 1
        drop = (hi - cl) / pc * 100
        rise = (cl - lo) / pc * 100
        if drop >= 9:
            dist["big_drawdown"] += 1
        if drop >= 10 and (code in zb_codes or code in prev_codes):
            dist["big_face"] += 1
        if rise >= 9:
            dist["big_recover"] += 1
        if rise >= 10 and code in zt_codes:
            dist["big_meat"] += 1

    # ---- 连板形态：一字 / 换手；下午上板算弱 ----
    shape = {"yizi": 0, "huanshou": 0, "weak_pm": 0, "weak_names": []}
    for p in zt:
        r = qq.get(str(p.get("c"))) or {}
        op, hi, lo = _f(r.get("open")), _f(r.get("high")), _f(r.get("low"))
        if op and hi and lo and abs(hi - lo) < 1e-9:
            shape["yizi"] += 1
        else:
            shape["huanshou"] += 1
        fb = int(_f(p.get("fbt"), 0) or 0)
        if fb >= 130000:                       # 13:00 之后才封板
            shape["weak_pm"] += 1
            if len(shape["weak_names"]) < 8:
                shape["weak_names"].append(p.get("n"))

    # ---- 情绪主升 7 条判据（原文照抄，能算的都算，算不了的标 None）----
    boom = [
        {"k": "涨停≥60家", "v": f"{lu}家", "ok": lu >= 60},
        {"k": "涨停家数环比增加", "v": f"{lu} vs 昨{prev_n}", "ok": lu > prev_n},
        {"k": "跌停个位数", "v": f"{ldn}家", "ok": ldn <= 9},
        {"k": "连板家数环比增加", "v": f"{lian_n} vs 昨{prev_lian_n}", "ok": lian_n > prev_lian_n},
        {"k": "封板率≥70%", "v": f"{seal}%" if seal is not None else "--",
         "ok": seal is not None and seal >= 70},
        {"k": "连板溢价>+2%", "v": f"{lian_premium:+.2f}%" if lian_premium is not None else "--",
         "ok": lian_premium is not None and lian_premium > 2},
        {"k": "高度突破5板", "v": f"{mx}板", "ok": mx >= 5},
        {"k": "主线涨停≥5家（涨停潮）", "v": "、".join(chao[:3]) or "无",
         "ok": bool(chao)},
    ]
    n_ok = sum(1 for x in boom if x["ok"])
    phase, why = tgb_phase(lu, mx, ldn, seal, lian_premium, n_ok)

    return {
        "table": table,
        "fq": fq[:top_n],
        "chao": chao,
        "nodes": nodes,
        "dist": dist,
        "shape": shape,
        "boom": boom,
        "n_boom": n_ok,
        "phase": phase,
        "phase_why": why,
        "plan": PHASE_PLAN.get(phase, ""),
        "note": "淘股吧情绪周期表口径（胖刺猬）；跌停/涨停池为空时回退 m2 全市场口径；"
                "大面/大肉是「当日理论最大日内空间」=(最高−收盘)/(收盘−最低)，"
                "涨停票天然容易命中大肉，看趋势别看绝对值",
    }


# ---------------- 高手共识 × 今日盘面 ----------------
_PUNCT = set(" 　·、，,.。；;（）()【】[]“”\"'/-+%")


def _kw_hit(word, cands, thr=0.6):
    """名称模糊匹配：去掉标点后按「字符重叠 / 较短串长度」算相似度。

    为什么不用「包含」：高手写「机器人 / 物理AI」，我们的行业叫「人形机器人」，
    字符串包含两边都不成立。取重叠率 ≥0.6 兜住这类同义不同写，
    又不至于把「银行」和「银之杰」判成一回事。
    """
    w = set(str(word or "")) - _PUNCT
    if not w:
        return None
    for name, pct in cands:
        c = set(str(name or "")) - _PUNCT
        if not c:
            continue
        if len(w & c) / min(len(w), len(c)) >= thr:
            return name, pct
    return None


def calc_guest(guest, fq=None, sector=None, themes=None, pool=None):
    """把「淘股吧高手复盘汇总」接到收盘复盘里，并做**兑现对照**。

    语义要点：那份汇总跑在盘前 8:30，覆盖「上一交易日 15:00 至今晨」。所以这里配的
    是「昨天盘后高手的判断 → 今天兑现了没有」，而不是「今天高手怎么说」。报告里必须
    写清窗口，否则会被当成当日观点误用。

    兑现判定只用**名称匹配 + 行业涨跌幅**，不做语义推断：
      · 命中今日风口/题材，且该板块今日上涨 → 兑现
      · 命中但板块下跌 → 反着走
      · 没命中 → 今日盘面无对应板块（可能没轮到，也可能判断错了，不能算兑现）
    """
    g = guest or {}
    if not g.get("items"):
        return {"ok": False, "err": g.get("err") or "暂无高手汇总", "date": g.get("date")}

    cands = []
    for s in (sector or {}).get("top", []) + (sector or {}).get("bot", []):
        if s.get("name"):
            cands.append((s["name"], s.get("pct")))
    for f in fq or []:
        cands.append((f.get("name"), None))
    for t in themes or []:
        cands.append((t.get("theme"), None))

    def judge(word):
        hit = _kw_hit(word, cands)
        if not hit:
            return None, None, "今日无对应板块"
        name, pct = hit
        if pct is None:
            return name, None, "命中今日风口"
        if pct > 0:
            return name, pct, "兑现"
        if pct < 0:
            return name, pct, "反着走"
        return name, pct, "走平"

    # ① 共识看好 / 回避（aggregate 已按人数排过）
    agg = g.get("aggregate") or {}
    bull, bear = [], []
    for r in (agg.get("共识看好") or [])[:8]:
        name, pct, st = judge(r.get("方向"))
        bull.append({"dir": r.get("方向"), "n": r.get("人数"),
                     "authors": (r.get("作者") or [])[:4],
                     "hit": name, "pct": pct, "status": st})
    for r in (agg.get("共识回避") or [])[:6]:
        name, pct, st = judge(r.get("方向"))
        bear.append({"dir": r.get("方向"), "n": r.get("人数"),
                     "authors": (r.get("作者") or [])[:4],
                     "hit": name, "pct": pct, "status": st})

    # ② 主线观点按「主线」归并：几个人提到、代表股
    ml = {}
    for it in g.get("items") or []:
        for ln in it.get("lines") or []:
            k = str(ln.get("主线") or "").strip()
            if not k:
                continue
            e = ml.setdefault(k, {"theme": k, "authors": [], "stocks": [], "logic": ""})
            if it.get("author") and it["author"] not in e["authors"]:
                e["authors"].append(it["author"])
            for s in str(ln.get("代表股") or "").replace("，", ",").split(","):
                s = s.strip()
                if s and s not in e["stocks"]:
                    e["stocks"].append(s)
            if not e["logic"] and ln.get("逻辑"):
                e["logic"] = str(ln["逻辑"])[:60]
    mainlines = []
    for e in ml.values():
        name, pct, st = judge(e["theme"])
        e.update({"n": len(e["authors"]), "authors": e["authors"][:5],
                  "stocks": e["stocks"][:6], "hit": name, "pct": pct, "status": st})
        mainlines.append(e)
    mainlines.sort(key=lambda r: (-r["n"], r["theme"]))

    # ③ 次日计划里点名的标的：只留**今日确实在情绪池里**的
    #    （原始字段里混着「右侧选手」「老龙抱团」这类不是票的描述，不过这一层会把它们滤掉）
    pool = pool if pool is not None else None
    names = set()
    for it in g.get("items") or []:
        for p in it.get("plans") or []:
            v = str(p.get("标的") or "").strip()
            if not v:
                continue
            if pool is None:
                if len(v) <= 6:
                    names.add(v)
            elif v in pool:
                names.add(v)
    planned = sorted(names)[:12]

    n_hit = sum(1 for r in mainlines if r["status"] in ("兑现", "反着走"))
    return {
        "ok": True,
        "date": g.get("date"), "generated_at": g.get("generated_at"),
        "window": g.get("window"), "n_src": g.get("n_src"), "n_ok": g.get("n_ok"),
        "brief": g.get("brief") or [],
        "bull": bull, "bear": bear,
        "conflict": (agg.get("多空分歧") or [])[:5],
        "mainlines": mainlines[:8],
        "n_mainline": len(mainlines), "n_judged": n_hit,
        "planned": planned,
        "md": g.get("md"),
        "note": "高手观点来自淘股吧复盘汇总定时任务（盘前 8:30 生成，覆盖上一交易日盘后至今晨）；"
                "兑现对照按名称匹配+板块涨跌幅判定，非语义推断",
    }


# ---------------- 结论（规则式，不依赖 AI）----------------
def build_concl(env, breadth, ladder, prev, sector, deltas, kind):
    """六维打分 → 一句话结论 + 要点清单 + 与上次的对比。

    刻意不给「买卖建议」，只描述盘面状态与该看的风险——这是复盘报告，
    不是荐股报告。分数只用于横向比较同一天不同时点的变化。
    """
    score, lines = 0, []
    lu = _f(env.get("limit_up"), 0) or 0
    ld = _f(env.get("limit_down"), 0) or 0
    dn5 = _f(env.get("dn5"), 0) or 0
    seal = _f(env.get("seal_rate"))
    prem = _f(env.get("premium"))
    pr = _f((prev or {}).get("promote_rate"))
    ratio = _f((breadth or {}).get("ratio"))

    # ① 涨停规模
    if lu >= 80:
        score += 2; lines.append(f"涨停{lu:.0f}家（强势区），赚钱效应在扩散")
    elif lu >= 60:
        score += 1; lines.append(f"涨停{lu:.0f}家（震荡偏强）")
    elif lu >= 40:
        lines.append(f"涨停{lu:.0f}家（偏冷），只做最强")
    elif lu > 0:
        score -= 2; lines.append(f"涨停仅{lu:.0f}家（冰点区），打板性价比极低")
    # ② 封板质量
    if seal is not None:
        if seal >= 75:
            score += 1; lines.append(f"封板率{seal:.0f}%（封板质量健康）")
        elif seal < 60:
            score -= 1; lines.append(f"封板率{seal:.0f}%（炸板偏多，承接差）")
    # ③ 昨日涨停溢价
    if prem is not None:
        if prem >= 2:
            score += 1; lines.append(f"昨日涨停今日均涨{prem:+.2f}%（接力有肉）")
        elif prem < 0:
            score -= 1; lines.append(f"昨日涨停今日均涨{prem:+.2f}%（接力亏钱）")
    # ④ 晋级率
    if pr is not None:
        if pr >= 30:
            score += 1; lines.append(f"晋级率{pr:.0f}%（{prev.get('promote')}/{prev.get('valid')}），梯队有延续")
        elif pr < 15:
            score -= 1; lines.append(f"晋级率仅{pr:.0f}%，昨日涨停大面积断板")
    # ⑤ 涨跌比
    if ratio is not None:
        if ratio > 1.2:
            score += 1; lines.append(f"涨跌比{ratio:.2f}（{breadth.get('up')}涨/{breadth.get('down')}跌），普涨")
        elif ratio < 0.7:
            score -= 1; lines.append(f"涨跌比{ratio:.2f}，普跌")
    # ⑥ 亏钱效应
    if ld >= 20:
        score -= 2; lines.append(f"跌停{ld:.0f}家（亏钱效应扩散），禁打板/接力")
    elif ld >= 10:
        score -= 1; lines.append(f"跌停{ld:.0f}家，注意补跌")
    if dn5 >= 150:
        score -= 1; lines.append(f"跌超5%达{dn5:.0f}家，系统性杀跌")

    # 梯队
    if ladder:
        lines.append(f"梯队：{ladder.get('verdict')}")
    # 高位断板
    bh = (prev or {}).get("broken_high") or []
    if bh:
        names = "、".join(f"{r['name']}({r['ylbc']}板{r['zdp']:+.1f}%)" for r in bh[:3])
        score -= 1
        lines.append(f"高位断板：{names}" +
                     ("，高标退潮信号" if any((r["zdp"] or 0) <= -5 for r in bh) else "，观察是否修复"))
    # 板块资金
    if sector and sector.get("flow"):
        f3 = "、".join(f"{s['name']}{s['pct']:+.1f}%({s.get('amt_chg') or 0:.2f}倍量)"
                       for s in sector["flow"][:3])
        lines.append(f"放量上涨板块：{f3}")
    if sector and sector.get("outflow"):
        o3 = "、".join(f"{s['name']}{s['pct']:+.1f}%" for s in sector["outflow"][:3])
        lines.append(f"放量下跌板块：{o3}")

    # 与上次对比（复盘的核心价值之一：变化量）
    if deltas:
        d = []
        for k, lab in (("limit_up", "涨停"), ("limit_down", "跌停"), ("temp", "温度")):
            if deltas.get(k) not in (None, 0):
                d.append(f"{lab}{deltas[k]:+.0f}")
        if deltas.get("premium") not in (None, 0):
            d.append(f"溢价{deltas['premium']:+.2f}pt")
        if d:
            lines.append("较上次：" + "、".join(d))

    if score >= 3:
        level, head = "强势", "多头主导，赚钱效应扩散，接力可参与"
    elif score >= 1:
        level, head = "偏强", "结构性机会为主，只做强主线的最强票"
    elif score >= -1:
        level, head = "中性", "分歧市，等梯队与量能同步再动"
    elif score >= -3:
        level, head = "偏弱", "赚钱效应收缩，降低仓位与频率"
    else:
        level, head = "防守", "亏钱效应主导，空仓等右侧信号"
    return {"score": score, "level": level, "head": head, "lines": lines,
            "kind_note": "全面复盘" if kind == "full" else "时点快照"}


def calc_deltas(env, prev_report):
    """与上一份报告的关键指标差值（让「变化」比「绝对值」更显眼）。"""
    if not prev_report:
        return {}
    pe = prev_report.get("env") or {}
    out = {}
    for k in ("limit_up", "limit_down", "temp", "dn5"):
        a, b = _f(env.get(k)), _f(pe.get(k))
        if a is not None and b is not None:
            out[k] = a - b
    a, b = _f(env.get("premium")), _f(pe.get("premium"))
    if a is not None and b is not None:
        out["premium"] = round(a - b, 2)
    return out


# ---------------- 组装 ----------------
def build(session, ctx, prev_report=None):
    """生成一份复盘报告。session 为 SESSIONS 中的一项。

    返回 dict，可直接 json 序列化落盘。所有数值都带时点（gen_hm）与来源（src），
    前端与归档都不需要再回查。
    """
    sid = session["id"]
    kind = session["kind"]
    now = ctx.get("now") or datetime.now()
    env = calc_env(ctx)
    breadth = calc_breadth(ctx)
    ladder = calc_ladder(ctx, limit=10 if kind == "full" else 5)
    prev = calc_prev(ctx.get("prev") or [], cap=60 if kind == "full" else 0)
    sector = calc_sector(ctx.get("sector")) if kind == "full" else None
    deltas = calc_deltas(env, prev_report)
    tgb = calc_tgb(ctx)

    report = {
        "id": sid, "label": session["label"], "hm": session["hm"],
        "kind": kind, "desc": session["desc"],
        "date": now.strftime("%Y%m%d"),
        "gen_hm": now.strftime("%H:%M:%S"),
        "ts": now.timestamp(),
        "env": env,
        "breadth": breadth,
        "ladder": ladder,
        "sub": calc_sub(ctx.get("zt") or [], limit=12 if kind == "full" else 6),
        "stars": calc_stars(ctx)[:12 if kind == "full" else 6],
        "prev": {"n": prev["n"], "valid": prev["valid"], "promote": prev["promote"],
                 "broken": prev["broken"], "promote_rate": prev["promote_rate"],
                 "avg_pct": prev["avg_pct"], "broken_high": prev["broken_high"],
                 "rows": prev["rows"], "truncated": prev["truncated"]},
        "concl": build_concl(env, breadth, ladder, prev, sector, deltas, kind),
        # 淘股吧情绪周期表：两级详略都带（上半表只是 8 个数字，成本极低），
        # 前端 light 只渲染上半表+周期定位，full 才展开风口/节点/大面大肉。
        "tgb": tgb,
        "src": "通达信TQ + 东财情绪池 + 新浪宽度",
        "note": ("资金流向为成交额环比口径（量能），非 L2 主力净流入"
                 if kind == "full" else "时点快照，仅保留核心指标"),
    }
    if kind == "full":
        report["zt"] = calc_zt_detail(ctx.get("zt") or [], cap=80)
        report["sector"] = sector
        report["themes"] = calc_themes(ctx)
        hero = ctx.get("m27") or {}
        # m27 的主线引擎输出是 lines[{theme, level, score...}]，level ∈ 主线/候选/支线/观察；
        # 兼容直接给 main/cand 的旧结构（单测里就是这么喂的）。
        lines = hero.get("lines") or []
        if lines:
            main = [h.get("theme") for h in lines if h.get("level") == "主线"]
            cand = [h.get("theme") for h in lines if h.get("level") == "候选"]
        else:
            main = [h.get("name") for h in (hero.get("main") or [])]
            cand = [h.get("name") for h in (hero.get("cand") or [])]
        report["hero"] = {
            "main": main[:6], "cand": cand[:6],
            "board_list": (ctx.get("m27_board") or hero.get("board_list") or [])[:10],
        }
        # 高手共识 × 今日盘面（只在全面版给：它配的是「盘前汇总 vs 当日兑现」，
        # 盘中快照看这个意义不大，还会把面板撑得很长）
        report["guest"] = calc_guest(
            ctx.get("guest"), fq=tgb.get("fq"), sector=sector, themes=report["themes"],
            pool={str(p.get("n")) for p in
                  (ctx.get("zt") or []) + (ctx.get("zb") or []) + (ctx.get("prev") or [])
                  if p.get("n")})
    else:
        report["zt_n"] = len(ctx.get("zt") or [])
    return report
