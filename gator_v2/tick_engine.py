# -*- coding: utf-8 -*-
"""TICK 引擎：**多池**秒级走势 + 主力行为判定。

不只服务持仓——同一个引擎同时盯四类标的（用户 2026-10-26 提出的扩展）：
  P0 持仓            SQLite position                      —— 有仓位，错了直接亏钱，最高频
  P1 候选池当日买/涨停票  track_item.tag ∈ (当日买,涨停票)   —— 正在决策的买点
  P2 候选池次日买/观察    track_item.tag ∈ (次日买,观察)     —— 备选
  P3 涨停池         东财池（非 P1 部分）                   —— 主线的温度计

—— 为什么能全塞进去（2026-10-26 实测）——
get_market_snapshot 单只中位 8.2ms ≈ 120 只/秒（独占正式版通道）：
    100 只 0.82s ｜ 300 只 2.46s ｜ 500 只 4.10s
所以 3 秒一轮的容量上限约 365 只。当前 持仓3+候选29+涨停55=87 只 → 0.71s，
**全部 3 秒一档，无需分层降频**。清单涨过预算后自动转「P0/P1 必采 + P2/P3 轮转」，
按每只的 last_sample 时间做最久未采优先，保证大池子里也不会饿死任何一只。

—— 为什么跑在辅进程（连正式版）——
get_market_snapshot（内外盘唯一来源）只有正式版客户端有，主服务必须连测试版
（get_pricevol/get_zdt_data），tqcenter 是模块级 dll 单例不能双连。
产出 gator_v2/data/tick_feed.json，主服务各模块只读。

—— 数据口径（2026-10-26 实测确认）——
  get_market_snapshot(stock_code="000858.SZ") 单只字符串；传 list 报
  `'list' object has no attribute 'encode'`，所以必须逐只调用。

  Inside  + Outside == Volume   （实测 4 只全部精确 ratio=1.0000，单位：手）
  · Inside  = 内盘 = **主动卖出**成交量
  · Outside = 外盘 = **主动买入**成交量
  实证：300750 涨 +0.17% 采样 ΔOutside=+276 / ΔInside=0；
        600036 跌 -0.01% 采样 ΔInside=+45 / ΔOutside=+12。

  其它字段：Amount 单位**万元**；Average=均价线；Zangsu=涨速；
  Before5MinNow=5分钟前价（可算5分钟涨速）；NowVol=现量（手）；
  Buyp/Buyv/Sellp/Sellv=买卖五档（**多数票只给第1档，其余为0**，不能强依赖）；
  UpHome/DownHome 个股恒为0（板块用）。

—— 关于「订阅」——
  TQ 没有 get_tick_data 接口（89 个方法里无 tick 直取）。subscribe_hq 的回调只推
  '{"Code":"000858.SZ","ErrorId":"0"}' —— **只是「数据已变」通知，不含行情**。
  TQ 订阅表上限 100 只，所以订阅只给 P0/P1（最需要抢时效的），P2/P3 靠轮询覆盖。
"""
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TICK_PATH = ROOT / "gator_v2" / "data" / "tick_feed.json"
DBAN_PATH = ROOT / "gator_v2" / "data" / "daban_pool.json"
# —— TICK 全量存档（v5.9.5）——
# tick_feed.json 每 3 秒被整份覆盖、内存 seq 只留 240 点（12 分钟），
# 盘中想回看「10:05 那波急拉前后到底怎么成交的」根本没有数据。
# 这里把**每一轮采样**按日追加到 JSONL：一行一只票一个时点，复盘时可直接读。
# 只存 pos/hot/track（决策相关）；zt 涨停池 55 只纯温度计，4 小时能写 26 万行不值。
# 体量：30 只 × 3s × 4h ≈ 14 万行/日 ≈ 14MB，保留 30 天约 420MB。
ARCHIVE_DIR = ROOT / "gator_v2" / "data" / "tick_archive"
ARCH_DAYS = 30        # 存档保留天数（每次开新档时顺手清理过期）
ANALYSIS_DIR = ROOT / "gator_v2" / "data" / "tick_analysis"

TICK_INT = 3.0        # 采样间隔（秒），与 Level1 快照频率对齐
TICK_KEEP = 240       # 单只保留采样条数（240×3s ≈ 12 分钟）
TICK_FAST = 1.2       # 收到订阅通知时的抢采间隔
BUDGET = 340          # 单轮采样只数上限（340×8.2ms≈2.8s，留 3s 周期余量）
SUB_CAP = 100         # TQ 订阅表硬上限

# —— 核心模式（v5.9.5，用户 2026-11-12：持仓股竞价跟踪 + 每分钟 TICK）——
# 全池 130 只 × 3s 在正式版实测把 TdxW 压到 138% 单核，与看盘抢资源
# （v5.9.3 主服务切正式版的同款事故）。持仓跟踪不需要这个密度：
# 砍掉 P3 涨停池（55 只纯温度计）、P2 之外不采，间隔放到 5 秒——
# 每分钟 12 个采样点，足够做「每分钟分析」，也足够画竞价曲线。
# 需要全池时（做打板/涨停温度计）不设 GATOR_TICK_CORE 即回原行为。
CORE_ONLY = os.environ.get("GATOR_TICK_CORE", "") == "1"
CORE_BUDGET = 60      # 核心模式单轮上限
CORE_SUB = 40         # 核心模式订阅上限（持仓+当日买/涨停票，留余量）
CORE_INT = 5.0        # 核心模式采样间隔
WIN_S = (60, 300)     # 分析窗口：1分钟 / 5分钟
ZT_TTL = 60           # 涨停池缓存（外网接口不能 3s 一拉）
DBAN_TTL = 10         # 打板池缓存（主服务 30~60s 刷一次，读太勤没意义）

POOLS = {0: "pos", 1: "hot", 2: "watch", 3: "zt"}

_TK = {
    "seq": {},        # code6 -> [[ts, price, vol, ins, outs, amt, vwap, ...], ...]
    "cum": {},        # code6 -> [[ts, vol, ins, outs, amt, price]] 每60s 全天累计点
    "cum_day": {},    # code6 -> 该 cum 属于哪个交易日（跨日清空）
    "surges": {},     # code6 -> 最近异动列表（急拉/急跌事件）
    "prev": {},       # code6 -> 上一次采样（算增量基线）
    "meta": {},       # code6 -> {last_close, open, high, low}
    "pool": {},       # code6 -> "pos"/"hot"/"watch"/"zt"
    "info": {},       # code6 -> {name, tag, hy, cost...}（清单侧元信息）
    "seen": {},       # code6 -> 上次采样 ts（轮转公平性）
    "sub": set(),     # 已订阅的 TQ 代码
    "evt": threading.Event(),
    "n": 0,           # 累计采样轮次
    "zt_ts": 0,       # 涨停池上次拉取
    "db_ts": 0,       # 打板池（daban_pool.json）上次读取
    "db_pool": {},    # 打板池内容 {"codes":[],"tier":{code:0/1/2}}
    "err": None,
    "ts": 0,
    "cover": {},      # 本轮实际覆盖统计
}
_LOCK = threading.Lock()


def _dstr():
    return datetime.now().strftime("%Y%m%d")


# ---------------- 监控清单（多池合并） ----------------
def _tier_of(it):
    """候选池条目的优先级：正在决策的买点最高，备选次之。"""
    tag = str(it.get("tag") or "")
    if tag == "当日买":
        return 1
    if tag == "涨停票":
        return 1
    if tag == "次日买":
        return 2
    return 3          # 观察档及其他


def _watchlist(server, tq):
    """构建全量监控清单 → {code6: {"tier", "pool", "name", "tag", "hy"}}。
    异常一律降级为空，绝不能因为某个池子读不到就整轮不采。"""
    wl = {}

    def put(code, tier, pool, **info):
        c = str(code).split(".")[0].strip()
        if len(c) != 6 or not c.isdigit():
            return
        old = wl.get(c)
        # 同一只票出现在多个池子时取更高优先级（持仓 > 当日买 > ...）
        if old and old["tier"] <= tier:
            return
        wl[c] = {"tier": tier, "pool": pool, **info}

    # P0 持仓
    try:
        from gator_v2 import store as STORE
        for r in (STORE.pos_list() or []):
            put(r["code"], 0, "pos", name=r.get("name"), hy=r.get("hy"),
                cost=r.get("cost"), cost_low=r.get("cost_low"),
                cost_high=r.get("cost_high"), shares=r.get("shares"))
    except Exception as e:
        _TK["err"] = f"持仓读取: {e}"

    # P1/P2 候选池
    try:
        from gator_v2 import store as STORE
        for r in (STORE.q("SELECT * FROM track_item") or []):
            put(r["code"], _tier_of(r), "track", name=r["name"], tag=r["tag"],
                hy=r["hy"], state=r["state"], pick_price=r["pick_price"],
                pick_low=r["pick_low"], pick_vwap=r["pick_vwap"])
    except Exception as e:
        _TK["err"] = f"候选池读取: {e}"

    # P3 涨停池（外网接口，60s 缓存）——核心模式跳过：
    # 采样本来就不采它（_pick_batch 已按 tier 过滤），清单里留着只会白拉一次外网池子。
    if not CORE_ONLY:
        try:
            now = time.time()
            if now - _TK["zt_ts"] > ZT_TTL:
                from datetime import date as _date
                pool = server._em_pool("ZT", _date.today().strftime("%Y%m%d")) or []
                _TK["zt"] = [(str(p.get("c")), p.get("n")) for p in pool if p.get("c")]
                _TK["zt_ts"] = now
            for c, n in (_TK.get("zt") or []):
                put(c, 3, "zt", name=n, tag="涨停")
        except Exception as e:
            _TK["err"] = f"涨停池读取: {e}"

    # P4 打板池（m32 生成，主服务写文件，本进程只读）
    # 一进二候选优先级最高：二板成败就在开盘 15~30 分钟，采样慢了等于没数据。
    # 只读文件不请求网络——辅进程不能因为外网挂了就丢打板跟踪。
    try:
        import json as _json
        now = time.time()
        if now - _TK.get("db_ts", 0) > DBAN_TTL:
            p = DBAN_PATH
            _TK["db_pool"] = _json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
            _TK["db_ts"] = now
        db = _TK.get("db_pool") or {}
        for c, t in (db.get("tier") or {}).items():
            # m32 的 0/1/2 → TICK 的 1/2/3（0 号位留给持仓，不抢）
            put(c, min(3, int(t) + 1), "daban", tag="打板", name=None)
    except Exception as e:
        _TK["err"] = f"打板池读取: {e}"

    _TK["pool"] = {c: v["pool"] for c, v in wl.items()}
    _TK["info"] = wl
    # 清理已移出清单的标的：候选池每天换、涨停池盘中反复变，
    # 只加不删的话 seq（每只 240 点）会一直堆在内存里。
    keep = set(wl.keys())
    now2 = time.time()
    stale = [c for c in list(_TK["seq"].keys())
             if c not in keep and now2 - _TK["seen"].get(c, 0) > 300]
    for c in stale:
        for k in ("seq", "meta", "seen", "cum", "cum_day", "surges"):
            _TK[k].pop(c, None)
    if stale:
        print(f"[tick] 清理 {len(stale)} 只已移出的标的", flush=True)
    return wl


def _pick_batch(wl, budget=BUDGET):
    """按优先级 + 轮转选本轮要采的代码。
    P0/P1 必采（决策时效最重要）；剩余名额给 P2/P3，最久未采的优先。

    核心模式：只采 tier<=2（持仓 / 当日买·涨停票 / 次日买·观察），
    砍掉 P3 涨停池——那是「主线温度计」，持仓跟踪用不上，却占了 55 只的名额。"""
    if CORE_ONLY:
        budget = min(budget, CORE_BUDGET)
        wl = {c: v for c, v in wl.items() if v["tier"] <= 2}
    hard = [c for c, v in wl.items() if v["tier"] <= 1]
    soft = [c for c, v in wl.items() if v["tier"] > 1]
    if len(wl) <= budget:
        return list(wl.keys()), False
    seen = _TK["seen"]
    soft.sort(key=lambda c: (wl[c]["tier"], seen.get(c, 0)))
    room = max(0, budget - len(hard))
    return hard + soft[:room], True


# ---------------- 订阅：回调只置标记，绝不做重活 ----------------
def _on_notify(payload):
    """C 层线程回调。只有一个参数有效（双参数/CFUNCTYPE 全报 ValueError）。
    payload 形如 '{"Code":"000858.SZ","ErrorId":"0"}\n'。"""
    try:
        if payload and '"Code"' in str(payload):
            _TK["evt"].set()
    except Exception:
        pass


def _subscribe(tq, tqc_list, wl):
    """订阅只给 P0/P1，且不超过 SUB_CAP（TQ 订阅表上限 100）。
    核心模式把上限收到 CORE_SUB——订阅表满 100 只时客户端要为每只维护推送通道，
    这是正式版 TdxW 负载的主要来源之一。"""
    cap = CORE_SUB if CORE_ONLY else SUB_CAP
    pri = [t for c, t in ((c, _tqc_of(c)) for c in wl
                          if wl[c]["tier"] <= 1) if t]
    want = set(pri[:cap])
    add = want - _TK["sub"]
    if add:
        try:
            tq.subscribe_hq(list(add), callback=_on_notify)
            _TK["sub"] |= add
            print(f"[tick] 订阅 {len(add)} 只（累计 {len(_TK['sub'])}/{SUB_CAP}）", flush=True)
        except Exception as e:
            print(f"[tick] 订阅失败: {type(e).__name__} {e}", flush=True)
    # 已跌出 P0/P1 的票退订，否则订阅表只增不减
    drop = _TK["sub"] - want
    if drop:
        try:
            tq.unsubscribe_hq(list(drop))
        except Exception:
            pass
        _TK["sub"] -= drop


def _tqc_of(code6):
    """6 位 → TQ 代码（与 server._tqc 同口径，避免循环依赖时也要能用）。"""
    c = str(code6).split(".")[0].strip()
    if len(c) != 6:
        return ""
    if c.startswith(("6", "9")):
        return c + ".SH"
    if c.startswith(("0", "2", "3")):
        return c + ".SZ"
    if c.startswith(("4", "8")):
        return c + ".BJ"
    return c + ".SH"


# ---------------- 采样 ----------------
def _snap_one(tq, tqc):
    """单只 Level1 快照 → dict。正式版 stock_code 只吃单只字符串。"""
    try:
        r = tq.get_market_snapshot(stock_code=tqc)
    except Exception:
        return None
    if isinstance(r, dict) and "Now" in r:
        return r
    if isinstance(r, list) and r and isinstance(r[0], dict):
        return r[0]
    return None


def _f(d, k, dflt=0.0):
    try:
        v = d.get(k)
        if v is None or v == "" or v == "--":
            return dflt
        return float(v)
    except Exception:
        return dflt


def _lvl1(v):
    """五档字段可能是 list 也可能是字符串；取第 1 档（买一/卖一挂单量）。"""
    try:
        if isinstance(v, (list, tuple)):
            return float(v[0]) if v else 0.0
        if isinstance(v, str):
            v = v.strip("[]").replace("'", "").replace('"', "")
            parts = [p.strip() for p in v.split(",") if p.strip()]
            return float(parts[0]) if parts else 0.0
    except Exception:
        pass
    return 0.0


def _buy1(s):
    """买一挂单量（手）。封板票的封单就是它。"""
    return _lvl1(s.get("Buyv"))


def _sell1(s):
    return _lvl1(s.get("Sellv"))


def _sample(tq, codes6, to_tqc):
    """对本轮选中的代码采一轮。返回 {code6: 采样行}。"""
    now = time.time()
    out = {}
    for c6 in codes6:
        s = _snap_one(tq, to_tqc(c6))
        if not s:
            continue
        price = _f(s, "Now")
        vol = _f(s, "Volume")
        if price <= 0 or vol < 0:
            continue
        ins = _f(s, "Inside")
        outs = _f(s, "Outside")
        amt = _f(s, "Amount") * 1e4          # 万元 → 元
        vwap = amt / (vol * 100) if vol > 0 else price
        # 均价与现价偏离超过 50% 视作脏数据（停牌复牌/字段异常）
        if vwap > 0 and abs(vwap / price - 1) > 0.5:
            vwap = price
        row = [now, price, vol, ins, outs, amt,
               round(vwap, 3),
               _f(s, "Zangsu"), _f(s, "Average"), _f(s, "Before5MinNow"),
               _f(s, "NowVol"), _f(s, "LastClose"),
               _f(s, "Open"), _f(s, "Max"), _f(s, "Min"),
               _buy1(s), _sell1(s)]
        out[c6] = row
        _TK["seen"][c6] = now
        _TK["meta"][c6] = {
            "last_close": _f(s, "LastClose"), "open": _f(s, "Open"),
            "high": _f(s, "Max"), "low": _f(s, "Min"),
        }
        seq = _TK["seq"].setdefault(c6, [])
        # 跨日/数据重置：累计量回退就重开序列，否则增量会算出负数
        if seq and vol < seq[-1][2]:
            del seq[:]
            _TK["cum_day"][c6] = None
        seq.append(row)
        if len(seq) > TICK_KEEP:
            del seq[:len(seq) - TICK_KEEP]
        # —— 全天累计曲线：每 60 秒一个点 ——
        # 为什么单独存：seq 只留 240 点（12 分钟），画不出「开盘至今」的累计净流入走势。
        # 而 Volume/Inside/Outside 本身是当日累计值，所以每个点都是绝对累计量，直接可用。
        # 4 小时 = 240 个点，开销可忽略。
        day = _dstr()
        if _TK["cum_day"].get(c6) != day:
            _TK["cum_day"][c6] = day
            _TK["cum"][c6] = []
        cm = _TK["cum"].setdefault(c6, [])
        if not cm or now - cm[-1][0] >= 60:
            cm.append([now, vol, ins, outs, amt, price])
    return out


# ---------------- 分析 ----------------
def _win(seq, sec):
    """最近 sec 秒的增量汇总。seq 是累计量序列，必须用「末-首」算增量。"""
    if len(seq) < 2:
        return None
    t1 = seq[-1][0]
    base = None
    for r in reversed(seq):
        if t1 - r[0] > sec:
            base = r
            break
    if base is None:
        base = seq[0]
    if base is seq[-1]:
        return None
    dv = seq[-1][2] - base[2]
    di = seq[-1][3] - base[3]
    do = seq[-1][4] - base[4]
    dp = seq[-1][1] - base[1]
    dur = seq[-1][0] - base[0]
    if dv < 0 or di < 0 or do < 0:      # 跨日/数据重置
        return None
    tot = di + do
    # 振幅（窗口内最高-最低）——判「量堆价不动」必须用它，不能用首尾涨幅：
    # 10 元票跳一档就是 0.1%，首尾差阈值会整体失效。
    rows = [r for r in seq if r[0] >= base[0]] or [seq[-1]]
    ps = [r[1] for r in rows]
    amp = round((max(ps) - min(ps)) / base[1] * 100, 3) if base[1] else 0
    return {
        "dv": round(dv, 0), "di": round(di, 0), "do": round(do, 0),
        "dp": round(dp, 3), "dur": round(dur, 1),
        # n 必须是**窗口内**的采样条数：下游拿它算「均笔量」，
        # 若用整条序列长度，短窗口会被算成极小均笔，大单判定全失真。
        "n": max(1, len(rows) - 1),
        "pct": round(dp / base[1] * 100, 3) if base[1] else 0,
        "amp": amp,
        "buy_ratio": round(do / tot, 4) if tot > 0 else None,
        "net": round(do - di, 0),
    }


def _cumul(code6, seq):
    """**全天累计口径**（开盘至今），与 _win 的窗口增量互补。

    —— 为什么不需要重建历史 ——
    TQ 的 Volume / Inside / Outside 本身就是**当日累计值**（开盘至今），
    所以最新采样点直接就是累计读数，不必累加序列。
    seq / _TK["cum"] 只用来画曲线。

    —— 累计 vs 窗口 的背离才是最有价值的信号 ——
    累计买占比 60% + 近1分钟 30% → 全天一直在买、刚转为卖（出货可能刚开始）
    累计买占比 40% + 近1分钟 80% → 全天一直在卖、刚转为抢（拉抬/自救，可持续性存疑）
    只看窗口会被一根大单带偏，只看累计会漏掉正在发生的转向。
    """
    seq = [r for r in seq if len(r) > 4]
    if not seq:
        return None
    last = seq[-1]
    vol, ins, outs, amt, price = last[2], last[3], last[4], last[5], last[1]
    tot = ins + outs
    if tot <= 0:
        return None
    ratio = round(outs / tot, 4)
    net = outs - ins
    # 每笔平均量（判断是散户碎单还是大单在推）
    cm = _TK["cum"].get(code6) or []
    span_min = round((last[0] - cm[0][0]) / 60, 1) if len(cm) >= 2 else None
    # 累计净主动买曲线（用于前端画「全天资金流」）。
    # 直接用**绝对值** c[3]-c[2]，不用「相对首点增量」：
    # 引擎盘中才启动时首个采样点已带一段累计净流入，用增量会把它抹掉，
    # 曲线起点就永远从 0 开始，看不出「开盘就在买」。
    curve = []
    if len(cm) >= 2:
        curve = [[round(c[0], 1), round(c[3] - c[2], 0)] for c in cm[-240:]]
    # —— 累计占比的近期趋势 ——
    # 理想基线是「最近 30 分钟 vs 之前」（cm 每 60s 一个点，所以往回 30 个点）。
    # 但引擎常常是盘中才启动、或开盘没多久，累计点只有 2~5 个，早先的 `len(cm)>=6`
    # 直接把 trend 判成 None，前端那一行「近期趋势」在最需要看方向的早盘时段反而空着。
    # 现改为**降级不缺席**：点不足就用「最新点 vs 最早点」，同时把 baseline 实际跨度
    # 一起吐出去（ratio_base 分钟数），前端照实标「+2.1pt/8分钟」——
    # 样本短就说短，不假装自己是一条 30 分钟趋势。ratio_base<10 时前端标灰提示。
    ratio_trend = None
    ratio_base = None
    if len(cm) >= 2:
        def r_at(idx):
            c = cm[idx]
            t = c[2] + c[3]
            return (c[3] / t) if t > 0 else None
        oi = max(0, len(cm) - 31)          # 30 分钟前；点不够自然退到 0
        now_r, old_r = r_at(-1), r_at(oi)
        if now_r is not None and old_r is not None:
            ratio_trend = round((now_r - old_r) * 100, 1)
            # 跨度至少记 1 分钟：两个点挨着采到同一分钟时别显示「/0分钟」
            ratio_base = max(1, int(round((cm[-1][0] - cm[oi][0]) / 60)))
    return {
        "vol": round(vol, 0), "vol_wan": round(vol / 1e4, 2),
        "ins": round(ins, 0), "outs": round(outs, 0),
        "net": round(net, 0), "ratio": ratio,
        "amt_yi": round(amt / 1e8, 2),
        "vwap": round(amt / (vol * 100), 3) if vol > 0 else None,
        "span_min": span_min,
        "curve": curve,
        "ratio_trend": ratio_trend,
        "ratio_base": ratio_base,
        "note": (f"全天主动买占比{ratio*100:.0f}%，净"
                 f"{'流入' if net >= 0 else '流出'}{abs(net)/1e4:.2f}万手"),
    }


def _diverge(cum, w1):
    """累计 vs 窗口 背离 → 主力行为转向信号。

    这是把「全天」和「刚才」两个口径串起来的地方，单独看不出来的东西：
      · 全天买、刚才卖 → 派发开始（最该警惕的转向）
      · 全天卖、刚才买 → 拉抬/自救（能持续多久存疑，别追高）
    """
    if not cum or not w1 or w1.get("buy_ratio") is None:
        return None
    cr, wr = cum.get("ratio"), w1["buy_ratio"]
    if cr is None:
        return None
    d = (wr - cr) * 100            # 窗口比累计高/低多少个百分点
    if cr >= 0.55 and wr <= 0.38:
        return {"tag": "全天买·刚转卖", "lvl": "warn", "gap": round(d, 1),
                "note": f"累计买{cr*100:.0f}%但近1分钟只有{wr*100:.0f}%，派发可能刚开始"}
    if cr <= 0.45 and wr >= 0.65:
        return {"tag": "全天卖·刚转抢", "lvl": "warn", "gap": round(d, 1),
                "note": f"累计买仅{cr*100:.0f}%而近1分钟{wr*100:.0f}%，拉抬/自救，持续性存疑"}
    if cr >= 0.55 and wr >= 0.55:
        return {"tag": "持续买入", "lvl": "good", "gap": round(d, 1),
                "note": f"累计{cr*100:.0f}%、近1分钟{wr*100:.0f}%，资金全天在买"}
    if cr <= 0.45 and wr <= 0.45:
        return {"tag": "持续卖出", "lvl": "high", "gap": round(d, 1),
                "note": f"累计{cr*100:.0f}%、近1分钟{wr*100:.0f}%，全天在卖"}
    return None


def _surge(seq, lookback=180):
    """异动检测：急拉 / 急跌。

    **判据核心是「速度」（%/分钟），不是涨幅**：
    涨 1% 花了 5 分钟是正常爬升，花 20 秒就是急拉——两者涨幅一样，含义完全不同。
    所以扫最近 lookback 秒内所有采样点对，找斜率最陡的一段。

    **必须配量能确认**：
    只看斜率会把冷门票的正常抖动当异动——5 元票跳一档就 0.2%，
    30 秒跳 5 档看着像「急拉 1%」，实际可能只有几手成交，毫无意义。
    """
    seq = [r for r in seq if len(r) > 4]
    if len(seq) < 4:
        return None
    t1 = seq[-1][0]
    rows = [r for r in seq if t1 - r[0] <= lookback] or seq[-4:]
    # 限制参与扫描的档数：O(n²) 双循环，订阅抢采时采样间隔会压到 1.2 秒，
    # 180 秒窗口能有 150 档，全配对就是 1.1 万次×80 只，白烧 CPU。
    rows = rows[-100:]
    if len(rows) < 4:
        return None
    span_vol = rows[-1][2] - rows[0][2]
    n_pairs = max(1, len(rows) - 1)
    avg_tick = span_vol / n_pairs          # 整体均笔量（每档）
    cands = []
    for i in range(len(rows)):
        for j in range(i + 2, len(rows)):
            dur = rows[j][0] - rows[i][0]
            # **最小持续用绝对秒数，不能用档数**：订阅抢采时间隔会从 3 秒压到 1.2 秒，
            # 「跨 2 档」就只有 2.4 秒——一笔跳档会被算成「14%/分钟的急拉」（实测踩过）。
            # 9 秒是下限：低于这个时长只能叫价差抖动，不是异动。
            if dur < 9 or dur > 120:        # 单段 9 秒 ~ 2 分钟
                continue
            p0, p1 = rows[i][1], rows[j][1]
            if not p0 or not p1:
                continue
            chg = (p1 / p0 - 1) * 100
            speed = abs(chg) / (dur / 60)   # %/分钟
            dv = rows[j][2] - rows[i][2]
            # 用**实际档数**算段内均笔量，不能写死 dur/3——
            # 订阅抢采时档距是 1.2 秒，按 3 秒折算会把均笔量算大 2.5 倍、量比整体偏低。
            seg_avg = dv / max(1, j - i)
            cands.append({
                "_sp": speed,
                "chg": round(chg, 2), "dur": round(dur, 1),
                "speed": round(speed, 2),
                "from": p0, "to": p1,
                "dv": round(dv, 0),
                "do": round(rows[j][4] - rows[i][4], 0),
                "di": round(rows[j][3] - rows[i][3], 0),
                "vol_ratio": round(seg_avg / avg_tick, 1) if avg_tick else None,
                "ts": rows[i][0],
                "hm": datetime.fromtimestamp(rows[i][0]).strftime("%H:%M:%S"),
            })
    if not cands:
        return None
    # 选段逻辑分两关，缺一不可：
    #  ① 速度关：异动的本质是「价格快速变动」，先筛出够快的段。
    #  ② 量能关：在够快的段里优先选放量的——真异动一定伴随成交放大。
    # 不能直接「取幅度最大的段」：那样会选中把清淡前段也包进去的整段，
    # 量比被稀释成 1.0，放量急跌会被误判成「无量假异动」（实测踩过）。
    fast = [c for c in cands if c["_sp"] >= 0.8] or cands
    heavy = [c for c in fast if (c["vol_ratio"] or 0) >= 1.5]
    pool = heavy or fast
    # 速度差 10% 以内视为同一档，再在档内取幅度最大的：
    # 均匀涨跌时四舍五入会让「2 档 6 秒」的 speed 略高于整段（3.08 vs 3.00），
    # 不加这一层就会只抓到 0.31% 的抖动、把整段 3% 的真实异动丢掉。
    mx = max(c["_sp"] for c in pool)
    near = [c for c in pool if c["_sp"] >= mx * 0.9]
    best = max(near, key=lambda c: abs(c["chg"]))
    best.pop("_sp", None)
    a = abs(best["chg"])
    # 绝对幅度下限 0.4%：防一次跳档抖动被当成异动
    if a < 0.4:
        return None
    # 速度下限 0.8%/分钟：慢爬升不叫异动。
    # 一只票 5 分钟涨 1% 是正常走势，哪怕总幅度 1%，速度只有 0.2%/分。
    if best["speed"] < 0.8:
        return None
    up = best["chg"] > 0
    sp = best["speed"]
    if sp >= 3.0:
        tag = "急拉" if up else "急跌"
    elif sp >= 1.5:
        tag = "快速拉升" if up else "快速跳水"
    else:
        tag = "脉冲上冲" if up else "脉冲下杀"
    # 量能确认：不足 1.5 倍标「无量」（多半是挂单稀疏造成的假异动）
    heavy = best["vol_ratio"] is not None and best["vol_ratio"] >= 1.5
    lvl = ("good" if up else "high") if heavy else "warn"
    best["tag"] = tag
    best["lvl"] = lvl
    best["heavy"] = heavy
    best["note"] = (
        f"{tag} {best['dur']:.0f}秒 {best['chg']:+.2f}%"
        f"（{best['speed']:.1f}%/分钟）"
        + (f"，量能{best['vol_ratio']:.1f}倍" if best["vol_ratio"] else "")
        + ("" if heavy else "，但量能不足，可能是挂单稀疏造成的假异动")
    )
    return best


def _burst(seq):
    """单次采样最大增量 —— 抓「大单突袭」。返回 (max_dv, max_do, dir)。"""
    best = (0, 0, 0)
    for i in range(1, len(seq)):
        dv = seq[i][2] - seq[i - 1][2]
        do = seq[i][4] - seq[i - 1][4]
        di = seq[i][3] - seq[i - 1][3]
        if dv > best[0]:
            best = (dv, do, 1 if do >= di else -1)
    return {"max_dv": round(best[0], 0), "max_do": round(best[1], 0), "dir": best[2]}


def _seal(seq, sec=60):
    """封单变化 → 区分「死封 / 撤单 / 被砸」。

    **撤单 vs 被砸 的判别是封板研判的核心**（用户 2026-10-26 提的口径）：
      封单减少，但主动卖增量很小  → 主力自己把大单撤了（主动放弃，最危险）
      封单减少，且主动卖增量相当  → 被真实抛压砸掉（正常换手，尚可）
    两者在盘口上都是「封单变少」，只看封单量根本分不出来，必须对照**内盘增量**。
    强势封板是「大单在前死封」；若大单反复撤、让排队小单吃货，封板质量存疑。

    —— 阈值来自 2026-10-26 真实盘口标定 ——
    7 只封板票连采 60 秒，封单波动率 min 0.0% / **中位 0.2%** / max 3.4%。
    强封板是真的纹丝不动（兰生股份 122389 手 20 轮一个数都没变），
    所以「稳定」阈值必须收到 **5%**，用 15% 等于没有区分力。
    同理「撤离」用 **-20%** 而不是 -40%：正常抖动最多 3.4%，-20% 已是显著异常。
    物理校验：大丰实业封单 -1468 手 / 成交 1249 手，差额 219 手——
    封单减少量 ≈ 被砸成交量，印证了这套对照逻辑成立。

    seq 行 row[15] = 买一挂单量（封单，手）。
    """
    # 老格式（无买一挂单列）直接放弃：宁可判不出，也不能拿错列当封单
    seq = [r for r in seq if len(r) > 15]
    if len(seq) < 3:
        return None
    t1 = seq[-1][0]
    rows = [r for r in seq if t1 - r[0] <= sec]
    if len(rows) < 3:
        rows = seq[-3:]
    b0, b1 = rows[0][15], rows[-1][15]
    dv = rows[-1][2] - rows[0][2]      # 成交量增量
    din = rows[-1][3] - rows[0][3]     # 主动卖增量（砸单）
    bmax = max(r[15] for r in rows)
    bmin = min(r[15] for r in rows)
    chg = round((b1 - b0) / b0 * 100, 1) if b0 > 0 else None
    if dv < 0 or din < 0:              # 跨日/重置
        return None
    # 封单能吃多久：封单量 / 窗口成交量 → 换算成「还能撑几分钟」。
    # 必须封顶：成交极小的时候（封板票常见 1~2 手）会算出 7000+ 分钟这种荒谬数字，
    # 那其实说明「封单极厚、按当前成交速度吃不完」，给个 999 的象征上限就够。
    cover = round(b1 / dv, 1) if dv > 0 else None
    hold_min = None
    if cover is not None and sec == 60:
        hold_min = min(round(cover * sec / 60, 1), 999.0)
    # 均笔成交量：判「小单吃货」还是「大单砸盘」
    n_pairs = max(1, len(rows) - 1)
    avg_tick = round(dv / n_pairs, 1)
    # 封单稳定性
    fluct = round((bmax - bmin) / bmax, 3) if bmax > 0 else None

    lost = max(0.0, b0 - b1)
    if b1 <= 0 and b0 > 0:
        v, lvl = "封单撤空", "high"
        n = f"封单从{b0:.0f}手归零，板已开"
    elif chg is not None and chg <= -20:
        if lost > 0 and din >= lost * 0.4:
            v, lvl = "封单被砸", "warn"
            n = (f"封单{b0:.0f}→{b1:.0f}手（{chg:+.0f}%），主动卖增{din:.0f}手/均笔{avg_tick:.0f}手，"
                 f"属真实抛压")
        else:
            v, lvl = "封单撤离", "high"
            n = (f"封单{b0:.0f}→{b1:.0f}手（{chg:+.0f}%）但主动卖仅增{din:.0f}手，"
                 f"是大单自己撤走、不是被砸")
    elif chg is not None and chg >= 10:
        v, lvl = "封单加强", "good"
        n = f"封单{b0:.0f}→{b1:.0f}手（{chg:+.0f}%），有资金加封"
    elif fluct is not None and fluct < 0.05:
        v, lvl = "死封稳定", "good"
        n = f"封单{b1:.0f}手，波动仅{fluct*100:.1f}%，大单压着不动"
        if hold_min is not None:
            if hold_min >= 120:
                n += "，按当前成交速度吃不完"
            elif hold_min >= 20:
                n += f"，可撑{hold_min:.0f}分钟以上"
    else:
        v, lvl = "封单波动", "info"
        n = f"封单{b0:.0f}→{b1:.0f}手（{(chg or 0):+.0f}%）来回变动，均笔{avg_tick:.0f}手"

    return {"verdict": v, "lvl": lvl, "note": n, "seal": b1, "seal_base": b0,
            "seal_max": bmax, "seal_min": bmin, "chg": chg,
            "dvol": round(dv, 0), "dsell": round(din, 0), "avg_tick": avg_tick,
            "cover": cover, "hold_min": hold_min, "fluct": fluct,
            "series": [[round(r[0], 1), round(r[15], 0)] for r in rows[-60:]]}


def _flow_sealed(seq, buy1, pct, limit, open_pct=None):
    """封板票专用判定。

    **为什么不能沿用内外盘**：一只票封在涨停后，所有成交都是「卖方砸给排队买单」，
    交易所一律记为 Inside（主动卖）。所以封板票的「主动卖占比 100%」不是出货，
    恰恰是「有多少抛压都被买盘吃掉了」——用通用口径会把它判成「惜售抗跌/主动砸盘」，
    方向完全反了（2026-10-26 实测：大业股份 +10.03% 买占比 0%，被判「惜售抗跌」）。

    封板强度只能看**封单量**（买一挂单）及其**变化方向**——
    绝对值只说明「现在多厚」，变化才说明「主力还在不在场」。
    """
    sf = _seal(seq)
    # 基础档：按封单绝对手数。- 2000 手是「有量」门槛，8000 手是「厚板」门槛
    # （针对中小盘；大盘股封单动辄十几万手，note 里直接给数，人眼可判）
    if buy1 >= 8000:
        tag, lvl = "封板牢固", "good"
        note = f"封单{buy1:.0f}手，抛压被全数承接"
    elif buy1 >= 2000:
        tag, lvl = "封板一般", "info"
        note = f"封单{buy1:.0f}手，强度中等"
    elif buy1 > 0:
        tag, lvl = "封板偏弱", "warn"
        note = f"封单仅{buy1:.0f}手，一笔大卖就可能开板"
    else:
        tag, lvl = "封单缺失", "info"
        note = "买一无挂单（可能已开板或数据未刷新）"

    # 变化方向优先：撤单/被砸 比「现在多厚」重要得多
    if sf and sf["verdict"] in ("封单撤离", "封单撤空", "封单被砸", "封单加强"):
        tag, lvl = sf["verdict"], sf["lvl"]
        note = sf["note"]
    elif sf and sf["verdict"] == "死封稳定" and buy1 >= 2000:
        tag, lvl = "死封稳定", "good"
        note = sf["note"]

    # 曾触板但已回落 = 开板
    if open_pct is not None and limit and open_pct >= limit - 0.3 and pct < limit - 1:
        tag, lvl = "已开板", "warn"
        note = f"曾触板{open_pct:+.2f}%后回落至{pct:+.2f}%，封单{buy1:.0f}手"
    elif open_pct is not None and limit and open_pct >= limit - 0.3 and pct >= limit - 0.3:
        note += "｜回封过" if buy1 > 0 else ""
    return {"tag": tag, "lvl": lvl, "note": note, "ratio": None,
            "big": False, "boost": {"max_dv": 0, "max_do": 0, "dir": 0},
            "above_vwap": None, "sealed": True, "seal_vol": buy1,
            # 封单变化明细（前端画封单曲线 + 显示撤单/被砸）
            "seal": sf}


def _flow(w1, w5, seq, price, vwap, pct, sealed=False, buy1=0.0,
          limit=None, open_pct=None):
    """主力行为判定。核心是**主动买占比 buy_ratio** + 价格响应。

    判定的关键洞察：单看买盘占比没有意义，必须配价格反应。
      · 高买盘 + 价涨 = 真扫货（主力主动买）
      · 高买盘 + 价不涨 = 承接盘被砸（有人在上面挂大卖单派发）
      · 低买盘 + 价涨 = 惜售（没人卖，不需要主动买也涨）
      · 低买盘 + 价跌 = 主动砸盘（主力出货）

    封板票走 _flow_sealed（内外盘口径在封板后失效，见该函数注释）。
    """
    if sealed:
        return _flow_sealed(seq, buy1, pct, limit, open_pct)
    # —— 开板：曾触板但已回落到板下 >1% ——
    # 这是打板/接力最致命的一幕（封单被砸穿），优先级高于任何量价细节，
    # 所以放在通用判定之前单独短路。
    if open_pct is not None and limit and pct is not None \
            and open_pct >= limit - 0.3 and pct < limit - 1:
        return {"tag": "已开板", "lvl": "warn",
                "note": f"曾触板{open_pct:+.2f}%后回落至{pct:+.2f}%，封单被砸穿",
                "ratio": (w1 or {}).get("buy_ratio"), "big": False,
                "boost": {"max_dv": 0, "max_do": 0, "dir": 0},
                "above_vwap": None, "sealed": False, "open_pct": open_pct}
    if not w1 or w1["buy_ratio"] is None:
        return {"tag": "无量", "lvl": "info", "note": "采样不足，等待数据", "ratio": None}
    # 采样跨度太短时「无量」是假象——刚启动/轮转回来只有几个点，不能下结论
    if w1.get("dur", 0) < 25:
        return {"tag": "采样中", "lvl": "info",
                "note": f"窗口仅{w1['dur']:.0f}秒，样本不足不判定",
                "ratio": w1["buy_ratio"]}
    # 量太小：几笔成交算出的占比是纯噪声。
    # 实测踩过：广州酒家/凌云股份窗口内只有个位数手成交，算出买占比 0%，
    # 被判「主动砸盘」——几手成交根本代表不了主力。
    if (w1.get("dv") or 0) < 50:
        return {"tag": "量太小", "lvl": "info",
                "note": f"窗口成交仅{w1['dv']:.0f}手（<50手），占比无统计意义",
                "ratio": w1["buy_ratio"]}
    br = w1["buy_ratio"]
    p5 = (w5 or {}).get("pct", w1["pct"])
    amp = w1.get("amp") or 0
    boost = _burst(seq)

    # 相对均价的位置：站上均价 = 多方控盘
    above = None
    if vwap and price:
        above = round((price / vwap - 1) * 100, 2)

    # 量能突增：本轮最大单笔 > 5分钟均笔的 4 倍
    avg_dv = (w5["dv"] / max(1, w5["n"])) if w5 and w5["dv"] else 0
    big = bool(avg_dv and boost["max_dv"] >= avg_dv * 4 and boost["max_dv"] >= 500)

    if br >= 0.65 and p5 > 0.05:
        tag, lvl = "主力扫货", "good"
        note = f"主动买占比{br*100:.0f}%且5分钟涨{p5:+.2f}%，资金主动进场"
    elif br >= 0.65 and p5 <= 0.05:
        tag, lvl = "承接受阻", "warn"
        note = f"主动买占比{br*100:.0f}%但价格不涨，上方有大卖单压着，警惕派发"
    elif br <= 0.35 and p5 < -0.05:
        tag, lvl = "主动砸盘", "high"
        note = f"主动卖占比{(1-br)*100:.0f}%且5分钟跌{p5:+.2f}%，主力出货"
    elif br <= 0.35 and p5 >= -0.05:
        tag, lvl = "惜售抗跌", "info"
        note = f"主动卖占比{(1-br)*100:.0f}%但价格没跌，抛压被吸收"
    elif 0.45 <= br <= 0.57 and w1["dv"] > 0 and amp <= 0.15 and w1["dv"] > avg_dv * 1.5:
        tag, lvl = "对倒换手", "warn"
        note = f"多空对{br*100:.0f}%/{100-br*100:.0f}%且量堆{amp:.2f}%振幅不动，疑似对倒"
    elif w1["dv"] <= 0:
        tag, lvl = "无量", "info"
        note = "1分钟内几乎无成交，无人关注"
    else:
        tag, lvl = "多空均衡", "info"
        note = f"主动买占比{br*100:.0f}%，方向不明"

    if big and tag in ("主力扫货", "多空均衡", "惜售抗跌"):
        note += f"｜出现单笔{boost['max_dv']:.0f}手大单（{boost['max_do']:.0f}手为主动买）"

    return {"tag": tag, "lvl": lvl, "note": note, "ratio": br,
            "big": big, "boost": boost, "above_vwap": above}


def _auction(seq, meta, prev_vol_yi=None):
    """竞价期（9:15-9:25）读数。此时是虚拟撮合：9:20 前可撤单，
    9:20-9:25 不可撤 → 只有 9:20 后的量才算真金白银。"""
    if not seq:
        return None
    last = seq[-1]
    price = last[1]
    lc = meta.get("last_close") or last[11] or 0
    vol = last[2]
    gap = round((price / lc - 1) * 100, 2) if lc else None
    hm = datetime.now().hour * 100 + datetime.now().minute
    fake = hm < 920
    return {"price": price, "gap": gap, "vol": vol,
            "phase": "可撤单期" if fake else "锁定撮合期", "fake": fake}


def _limit_pct(code6, name=""):
    """涨跌停幅度：北交所30 / 创业板·科创20 / ST 5 / 主板10。"""
    if "ST" in str(name or "").upper():
        return 5.0
    c = str(code6)
    if c.startswith(("8", "4")):
        return 30.0
    if c.startswith(("30", "688")):
        return 20.0
    return 10.0


def build(codes6, to_tqc, name_of):
    """组装对外产出。所有池子共用一份 items，按 code 查即可。"""
    now = time.time()
    items = {}
    for c6 in codes6:
        seq = _TK["seq"].get(c6) or []
        if not seq:
            continue
        last = seq[-1]
        price, vol = last[1], last[2]
        vwap = last[6]
        info = _TK["info"].get(c6) or {}
        meta = _TK["meta"].get(c6) or {}
        lc = meta.get("last_close") or last[11]
        pct = round((price / lc - 1) * 100, 2) if lc else None
        nm = info.get("name") or name_of(c6)
        lp = _limit_pct(c6, nm)
        hi = meta.get("high") or 0
        open_pct = round((hi / lc - 1) * 100, 2) if (hi and lc) else None
        # 封板判定：距涨停价 <0.3% 视为封住（涨停价通常按昨收四舍五入到分，
        # 所以实际涨幅可能 10.03% > 名义 10%，不能用等号）
        sealed = bool(pct is not None and pct >= lp - 0.3)
        buy1 = last[15] if len(last) > 15 else 0.0
        w1 = _win(seq, WIN_S[0])
        w5 = _win(seq, WIN_S[1])
        fl = _flow(w1, w5, seq, price, vwap, pct, sealed=sealed, buy1=buy1,
                   limit=lp, open_pct=open_pct)
        # —— 累计口径 / 背离 / 异动 ——
        cum = _cumul(c6, seq)
        dvr = _diverge(cum, w1)
        sur = _surge(seq)
        # 异动入队（同类 3 分钟内不重复记，避免一次拉升刷出十几条）
        if sur:
            sl = _TK["surges"].setdefault(c6, [])
            dup = bool(sl) and sl[-1]["tag"] == sur["tag"] \
                and sur["ts"] - sl[-1]["ts"] < 180
            if not dup:
                sl.append({k: sur.get(k) for k in
                           ("tag", "ts", "hm", "chg", "dur", "speed",
                            "vol_ratio", "heavy")})
                if len(sl) > 12:
                    del sl[:len(sl) - 12]
        opened = bool(not sealed and open_pct is not None
                      and open_pct >= lp - 0.3 and pct is not None and pct < lp - 1)
        items[c6] = {
            "code": c6, "name": nm,
            "pool": _TK["pool"].get(c6) or "?",
            "tier": (info.get("tier") if info.get("tier") is not None else None),
            "tag": info.get("tag"), "hy": info.get("hy"),
            "price": price, "pct": pct, "vol": vol,
            "vwap": round(vwap, 3),
            "zangsu": last[7], "now_vol": last[10],
            "w1": w1, "w5": w5,
            "flow": fl,
            # 全天累计（开盘至今）+ 累计vs窗口背离 + 异动
            "cumul": cum,
            "diverge": dvr,
            "surge": sur,
            "surges": (_TK["surges"].get(c6) or [])[-6:],
            "limit_pct": lp, "sealed": sealed, "opened": opened,
            # 封单量（买一挂单手数）——封板票的唯一有效强度指标
            "seal_vol": buy1,
            # 封单变化明细：撤单 / 被砸 / 死封 / 加强 + 封单曲线
            "seal": fl.get("seal"),
            # 候选池专用：与入选价/买点区的关系（判断买点是否还成立）
            "pick_price": info.get("pick_price"),
            "vs_pick": (round((price / info["pick_price"] - 1) * 100, 2)
                        if info.get("pick_price") else None),
            "pick_low": info.get("pick_low"),
            "state": info.get("state"),
            # 分时序列（前端画 TICK 曲线）
            "seq": [[round(r[0], 1), round(r[1], 3), round(r[2], 0)] for r in seq[-180:]],
            "ts": last[0],
        }
    cov = {}
    for it in items.values():
        cov[it["pool"]] = cov.get(it["pool"], 0) + 1
    _TK["cover"] = cov
    return {"ts": now, "n": _TK["n"], "items": items,
            "cover": cov, "total": len(_TK["pool"]),
            # 一轮覆盖不全时前端要能看出来（大池子轮转时正常）
            "partial": len(items) < len(_TK["pool"]),
            "err": _TK["err"], "channel": "prod-snapshot",
            "note": "内外盘来源 TQ get_market_snapshot（Outside=主动买/Inside=主动卖）"}


# ---------------- 全量存档（v5.9.5） ----------------
# 一次采样一行、按日一个文件。写失败只记错，绝不影响采样主循环——
# 存档是「复盘用」，不能因为磁盘被占就让盘中的实时分析停摆。
_ARCH = {"day": None, "fh": None, "rows": 0}
_ARCH_LOCK = threading.Lock()
_ANA = {"day": None, "fh": None, "rows": 0}
_ANA_LOCK = threading.Lock()


def _open_day(dirpath, day, state, lock):
    """按日开档（调用方持 lock）。日切时关旧档，并顺手清理过期文件。"""
    p = dirpath / f"{day}.jsonl"
    if state["day"] == day and state["fh"] is not None:
        return state["fh"]
    try:
        if state["fh"]:
            state["fh"].close()
    except Exception:
        pass
    dirpath.mkdir(parents=True, exist_ok=True)
    state["fh"] = open(p, "a", encoding="utf-8")
    state["day"] = day
    # 过期清理：只在日切时做一次，文件名即日期，比 stat 更省
    try:
        import re as _re
        from datetime import datetime as _dt, timedelta as _td
        cut = (_dt.now() - _td(days=ARCH_DAYS)).strftime("%Y%m%d")
        for f in dirpath.glob("*.jsonl"):
            if _re.fullmatch(r"\d{8}", f.stem) and f.stem < cut:
                f.unlink(missing_ok=True)
    except Exception:
        pass
    return state["fh"]


def _arch_sample(out, wl):
    """本轮采样 → 当日存档。只存 pos/hot/track（zt 是温度计，不值得 26 万行/日）。

    行格式用短键（体积能省 40%）：t 时间戳 / c 代码 / p 价 / v 量 / i 内盘 / o 外盘
    / a 成交额（元）/ b 买一挂单 / s 卖一挂单 / w 均价。
    """
    rows = []
    for c6, r in out.items():
        info = wl.get(c6) or {}
        if info.get("pool") not in ("pos", "hot", "track"):
            continue
        rows.append({
            "t": round(r[0], 1), "c": c6, "p": r[1],
            "v": round(r[2], 0), "i": round(r[3], 0), "o": round(r[4], 0),
            "a": round(r[5], 0), "b": round(r[15], 0) if len(r) > 15 else 0,
            "s": round(r[16], 0) if len(r) > 16 else 0, "w": r[6],
        })
    if not rows:
        return
    try:
        day = datetime.now().strftime("%Y%m%d")
        with _ARCH_LOCK:
            fh = _open_day(ARCHIVE_DIR, day, _ARCH, _ARCH_LOCK)
            fh.write("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows))
            fh.flush()                 # 3 秒一轮，flush 保证异常退出也不丢已采数据
            _ARCH["rows"] += len(rows)
    except Exception as e:
        _TK["err"] = f"存档: {type(e).__name__} {e}"


def _ana_snapshot(data):
    """每分钟一条**分析快照**存档：复盘时不用重算判定，直接看当时的结论。

    与 tick_log（SQLite）的分工：tick_log 存指标原值给统计，
    这里存「判定 + 理由」，人复盘时读的是这一段。
    """
    rows = []
    for c6, it in (data.get("items") or {}).items():
        if it.get("pool") not in ("pos", "hot", "track"):
            continue
        f = it.get("flow") or {}
        w1 = it.get("w1") or {}
        rows.append({
            "t": round(it.get("ts") or 0, 1), "c": c6, "n": it.get("name"),
            "pool": it.get("pool"), "p": it.get("price"), "pct": it.get("pct"),
            "r1": w1.get("buy_ratio"), "net1": w1.get("net"),
            "tag": f.get("tag"), "lvl": f.get("lvl"), "note": f.get("note"),
            "dv1": w1.get("dv"), "amp": w1.get("amp"),
            "cum_r": (it.get("cumul") or {}).get("ratio"),
            "div": (it.get("diverge") or {}).get("tag"),
            "surge": (it.get("surge") or {}).get("tag"),
            "above_vwap": f.get("above_vwap"),
        })
    if not rows:
        return
    try:
        day = datetime.now().strftime("%Y%m%d")
        with _ANA_LOCK:
            fh = _open_day(ANALYSIS_DIR, day, _ANA, _ANA_LOCK)
            fh.write("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows))
            fh.flush()
            _ANA["rows"] += len(rows)
    except Exception as e:
        _TK["err"] = f"分析存档: {type(e).__name__} {e}"


# ---------------- 主循环 ----------------
def _atomic_write(path, obj, retry=6):
    """原子落盘。二次写重试是**必须的**，不是保险：

    Windows 上 os.replace 走 MoveFileEx，只要目标文件被任何进程以
    默认共享模式（FILE_SHARE_READ|WRITE，无 DELETE）打开着，就会直接
    WinError 5 拒绝访问。而主服务 server._pos_tick_read() 每 40s 就会
    open 一次这个文件、前端一刷新也会读——采样 3s 一轮必然撞上。
    读方持锁只有几毫秒，所以退让重试即可；不重试就会整轮丢快照，
    表现为「盘中偶尔一轮没数据」，而且日志里只有一行异常，极易被忽略。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    last = None
    for i in range(retry):
        try:
            tmp.replace(path)
            return True
        except PermissionError as e:      # 读方短暂持锁，退让一下再来
            last = e
            time.sleep(0.03 * (i + 1))
    print(f"[tick] 落盘失败({retry}次): {type(last).__name__} {last}", flush=True)
    return False


def run(tq, server, interval=TICK_INT):
    """采集主循环。线程入口，由 prod_worker.main() 启动。"""
    if CORE_ONLY:
        interval = max(interval, CORE_INT)
    print(f"[tick] 引擎启动 · 间隔{interval}s · 预算{CORE_BUDGET if CORE_ONLY else BUDGET}只/轮 · "
          f"订阅上限{CORE_SUB if CORE_ONLY else SUB_CAP} · "
          f"{'核心模式(持仓/候选池)' if CORE_ONLY else '全池模式'} · 产出 {TICK_PATH.name}", flush=True)
    last_auction_log = 0
    wl_ts = 0
    while True:
        t0 = time.time()
        try:
            # 清单 15s 重建一次（候选池随 m27 扫描变动、涨停池会开板/新封）
            if t0 - wl_ts > 15 or not _TK["info"]:
                _watchlist(server, tq)
                wl_ts = t0
            wl = _TK["info"] or {}
            if not wl:
                time.sleep(10)
                continue
            codes, partial = _pick_batch(wl)
            _subscribe(tq, None, wl)
            out = _sample(tq, codes, server._tqc)
            _arch_sample(out, wl)          # 全量存档：本轮每个采样点都落盘
            _TK["n"] += 1
            _TK["ts"] = time.time()
            # 注意：build 遍历**全量清单**而不是本轮 codes——
            # 大池子轮转时，未采的票要沿用上一轮的序列继续展示，否则前端会闪空。
            data = build(list(wl.keys()), server._tqc,
                         lambda c: (_TK["info"].get(c) or {}).get("name") or c)
            data["round"] = {"picked": len(codes), "budget": BUDGET,
                             "partial": partial, "elapsed": round(time.time() - t0, 2)}
            # 竞价期附读数（9:15-9:25 对候选池/涨停池尤其关键：打板/接力就在这几分钟）
            hm = datetime.now().hour * 100 + datetime.now().minute
            if 915 <= hm <= 925:
                for c6, it in data["items"].items():
                    it["auction"] = _auction(_TK["seq"].get(c6) or [],
                                             _TK["meta"].get(c6) or {})
                if time.time() - last_auction_log > 60:
                    _auction_report(data)
                    last_auction_log = time.time()
            _atomic_write(TICK_PATH, data)
            if _persist(server, data):        # True = 本轮确实到了 60s 节流点
                _ana_snapshot(data)
            # 大池子轮转时打条日志，方便确认没饿死
            if partial and _TK["n"] % 40 == 1:
                print(f"[tick] 轮转中 {len(codes)}/{len(wl)} 只 "
                      f"({data['round']['elapsed']}s) 覆盖 {data['cover']}", flush=True)
        except Exception as e:
            _TK["err"] = f"{type(e).__name__}: {e}"
            print(f"[tick] 本轮异常: {_TK['err']}", flush=True)
            time.sleep(5)
            continue
        # 订阅有通知 → 提前抢采；否则按固定间隔
        wait = TICK_FAST if _TK["evt"].is_set() else interval
        _TK["evt"].clear()
        el = time.time() - t0
        time.sleep(max(0.2, wait - el))


def _name_of(server, c6):
    """名称兜底（清单里通常已有 name，这里只在缺失时用）。"""
    try:
        from gator_v2 import store as STORE
        for r in (STORE.pos_list() or []):
            if str(r["code"]) == str(c6):
                return r.get("name") or c6
    except Exception:
        pass
    return str(c6)


def _auction_report(data):
    """竞价期每分钟落一条日志（方便看抢筹节奏）。"""
    parts = []
    for c6, it in sorted(data["items"].items(),
                         key=lambda kv: -(kv[1].get("auction") or {}).get("gap") or 0):
        a = it.get("auction") or {}
        if not a:
            continue
        parts.append(f"{it['name']}{a.get('gap'):+.2f}%({a.get('vol'):.0f}手)")
    if parts:
        print(f"[tick][竞价] {' | '.join(parts[:10])}", flush=True)


def _persist(server, data):
    """每 60 秒落一条聚合 tick 到 SQLite。
    逐笔存没意义（10只×3s×4h≈4.8万行/日且难解读），60s 聚合足够盘后复盘主力行为演变。
    只存 pos/hot（决策相关），涨停池 55 只×全时段太占地方且盘后意义有限。

    **节流键必须独立**：v5.9.5 前这里用 `_TK["db_ts"]`，与 _watchlist 的打板池
    10s 缓存共用同一个 key——那边每 10 秒刷成 now，这边「60 秒没到就 return」
    于是几乎永远 return，每分钟分析基本没落过库里。同名字段承载两种语义的
    老坑，单独给 log_ts。"""
    try:
        now = time.time()
        if now - _TK.get("log_ts", 0) < 60:
            return False
        from gator_v2 import store as STORE
        rows = []
        for c6, it in data["items"].items():
            if it.get("pool") not in ("pos", "hot", "track"):
                continue
            f = it.get("flow") or {}
            rows.append({
                "code": c6, "pool": it.get("pool"),
                "price": it.get("price"), "pct": it.get("pct"),
                "ratio": f.get("ratio"),
                "net": (it.get("w1") or {}).get("net"),
                "tag": f.get("tag"), "note": f.get("note"),
            })
        if rows:
            STORE.tick_log(rows)
            _TK["log_ts"] = now
            return True
    except Exception:
        pass
    return False
