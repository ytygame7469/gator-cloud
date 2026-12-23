# -*- coding: utf-8 -*-
"""gator_v2 统一数据层 · SQLite (WAL)

为什么是 SQLite 而不是 PostgreSQL/MySQL：
· 单机盯盘只有 2~3 个写进程，SQLite 的 WAL 模式完全够用（多读 + 单写自动串行化）；
· 零安装零运维：不用配服务、密码、开机自启，不占端口，不会和通达信/8643 抢资源；
· 单文件 gator.db，拷走即备份；标准 SQL，将来要换 PG 只需换连接层。

设计铁律：
1. **内存负责实时，库负责历史**——API 读的仍是 STATE 里的内存快照，不查库，
   不给实时路径添任何延迟。库只做留痕，供回看/复盘/AI 训练。
2. **DB 出错绝不能影响主服务**——所有写操作内部 try/except 吞异常并打日志，
   策略：宁可丢一条历史，不可让盯盘线程挂掉。
3. 每个线程一条连接（sqlite3 连接不可跨线程），短事务，busy_timeout 防锁冲突。
"""
import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "data" / "gator.db"

_LOCAL = threading.local()
_INIT_LOCK = threading.Lock()
_READY = False
_FAILS = {"n": 0, "last": 0.0}


def _now():
    return time.time()


def _day():
    return datetime.now().strftime("%Y%m%d")


def _hm():
    return datetime.now().strftime("%H:%M:%S")


def conn():
    """取当前线程的连接（懒建）。失败返回 None，调用方需判空。"""
    c = getattr(_LOCAL, "c", None)
    if c is not None:
        return c
    try:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(DB_PATH), timeout=8.0, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")       # 多进程并发读 + 单写
        c.execute("PRAGMA synchronous=NORMAL")     # WAL 下足够安全且快
        c.execute("PRAGMA busy_timeout=8000")      # 锁等待 8s 而非立刻报错
        c.execute("PRAGMA temp_store=MEMORY")
        _LOCAL.c = c
        return c
    except Exception as e:
        print(f"[store] 连接失败: {e}", flush=True)
        return None


SCHEMA = [
    # —— 候选池：每票一行，存最新状态（历史在 track_snap / track_event）——
    """CREATE TABLE IF NOT EXISTS track_item (
        code TEXT PRIMARY KEY, name TEXT, hy TEXT, tag TEXT, score REAL,
        pick_date TEXT, pick_ts REAL, pick_price REAL, pick_pct REAL,
        pos60 REAL, vs_ma5 REAL, vr REAL, amt_yi REAL,
        pick_low REAL, pick_vwap REAL, buy_rule TEXT,
        state TEXT, state_note TEXT, state_ts REAL, updated_at REAL)""",
    # —— 跟踪快照（时序）：5 分钟一条/票，用于画盘中走势、复盘"什么时候变坏的" ——
    """CREATE TABLE IF NOT EXISTS track_snap (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL, day TEXT NOT NULL, ts REAL NOT NULL, hm TEXT,
        price REAL, pct REAL, high REAL, low REAL,
        vwap REAL, vr REAL, amt_yi REAL, turnover REAL, state TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_snap_code_day ON track_snap(code, day)",
    "CREATE INDEX IF NOT EXISTS ix_snap_day ON track_snap(day, ts)",
    # —— 状态变更事件：谁在什么时间因为什么变了（复盘问责用）——
    """CREATE TABLE IF NOT EXISTS track_event (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL, day TEXT NOT NULL, ts REAL NOT NULL, hm TEXT,
        from_state TEXT, to_state TEXT, note TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_evt_day ON track_event(day, ts)",
    # —— 14:30 定点信号（每日一条，payload 存完整快照）——
    """CREATE TABLE IF NOT EXISTS signal (
        day TEXT PRIMARY KEY, ts REAL, hm TEXT,
        env_temp REAL, env_ld INTEGER, env_dn5 INTEGER, env_vol_ratio REAL,
        env_block TEXT, verdict TEXT,
        n_confirmed INTEGER, n_degraded INTEGER, n_failed INTEGER,
        payload TEXT)""",
    # —— 竞价快照（9:15-9:25，每票多次，看撤单落差）——
    """CREATE TABLE IF NOT EXISTS auction_snap (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL, day TEXT NOT NULL, ts REAL, hm TEXT,
        gap REAL, amt_yi REAL, grade TEXT, fake INTEGER, note TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_auc_day ON auction_snap(day, code, ts)",
    # —— AI 盯盘（预留，模块开发时直接用）——
    """CREATE TABLE IF NOT EXISTS ai_session (
        id TEXT PRIMARY KEY, ts REAL, kind TEXT, title TEXT, day TEXT, meta TEXT)""",
    """CREATE TABLE IF NOT EXISTS ai_msg (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL, ts REAL, role TEXT, content TEXT, meta TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_msg_session ON ai_msg(session_id, ts)",
    # —— 每日复盘存档 ——
    """CREATE TABLE IF NOT EXISTS daily_review (
        day TEXT PRIMARY KEY, ts REAL, kind TEXT, payload TEXT)""",
    # —— 日K（未来回测/形态验证用，暂由离线脚本写入）——
    """CREATE TABLE IF NOT EXISTS bar_daily (
        code TEXT NOT NULL, day TEXT NOT NULL,
        open REAL, high REAL, low REAL, close REAL, vol REAL, amount REAL,
        PRIMARY KEY (code, day))""",
    # —— 键值 ——
    """CREATE TABLE IF NOT EXISTS meta (
        k TEXT PRIMARY KEY, v TEXT, updated_at REAL)""",
    # —— 持仓股（人工增删，成本区）——
    """CREATE TABLE IF NOT EXISTS position (
        code TEXT PRIMARY KEY, name TEXT, hy TEXT,
        cost REAL NOT NULL, cost_low REAL, cost_high REAL,
        shares INTEGER, open_date TEXT, note TEXT,
        bench TEXT, added_ts REAL, updated_at REAL)""",
    # —— 持仓快照（时序：盈亏/超额走势）——
    """CREATE TABLE IF NOT EXISTS position_snap (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL, day TEXT NOT NULL, ts REAL, hm TEXT,
        price REAL, pct REAL, pnl_pct REAL, excess_mkt REAL, excess_sec REAL,
        state TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_posnap ON position_snap(day, code, ts)",
    # —— TICK 聚合（每 60s 一条，覆盖 持仓/候选池/涨停池）——
    # 逐笔 tick 存储性价比低（10只×3s×4h≈4.8万行/日且难解读），60s 聚合足够盘后复盘。
    """CREATE TABLE IF NOT EXISTS tick_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL, day TEXT NOT NULL, ts REAL, hm TEXT,
        pool TEXT,               -- pos 持仓 / hot 当日买·涨停票 / watch 次日买·观察 / track 其他
        price REAL, pct REAL,
        buy_ratio REAL,          -- 主动买占比（Outside/(Inside+Outside)）
        net INTEGER,             -- 净主动买量（手，正=买入占优）
        tag TEXT, note TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_ticklog ON tick_log(day, pool, code, ts)",
    # —— 市场复盘报告（m30）：一天多份，每个时点一份，生成即冻结 ——
    # 为什么主键是 (day, sid) 而不是 day：daily_review 一天只能存一条，
    # 但复盘要 7 个时点各存一份（竞价/10:00/11:00/11:32/13:30/14:30/15:30），
    # 而且事后要能逐份回看「当时看到的是什么」。payload 存整份报告 JSON。
    """CREATE TABLE IF NOT EXISTS review_report (
        day TEXT NOT NULL, sid TEXT NOT NULL, label TEXT, kind TEXT,
        hm TEXT, gen_ts REAL, score INTEGER, level TEXT, payload TEXT,
        PRIMARY KEY (day, sid))""",
    # —— 打板专项（m32）——
    # 为什么要落库而不是只放内存：①首板跟踪是**跨 20 个交易日**的序列，
    # 内存里只有今天；②次日建议必须能回查「昨天是怎么说的」，
    # 否则永远无法验证这套纪律到底有没有用；③一天多轮采样，用 (day,code) 覆盖。
    """CREATE TABLE IF NOT EXISTS daban_first_board (
        day TEXT NOT NULL, code TEXT NOT NULL, name TEXT, hy TEXT,
        score REAL, band TEXT, veto TEXT, amount REAL, amount_est REAL,
        fund REAL, ltsz REAL, hs REAL, zbc INTEGER, fbt TEXT,
        pct REAL, one_word INTEGER, updated_at REAL,
        PRIMARY KEY (day, code))""",
    """CREATE TABLE IF NOT EXISTS daban_next (
        day TEXT NOT NULL, code TEXT NOT NULL, name TEXT, hy TEXT,
        fb_day TEXT,            -- 首板日（前一交易日）
        case_id TEXT, case_name TEXT, label TEXT, why TEXT,
        pct REAL, open_pct REAL, ts REAL,
        PRIMARY KEY (day, code))""",
    """CREATE TABLE IF NOT EXISTS daban_track (
        day TEXT NOT NULL, code TEXT NOT NULL, name TEXT, hy TEXT,
        d_fb TEXT, bars INTEGER, fb_close REAL,
        t1 REAL, t3 REAL, t5 REAL, t10 REAL, t20 REAL,
        max_up REAL, max_dd REAL, pb_ok INTEGER, pb_n INTEGER, dd REAL,
        ts REAL, PRIMARY KEY (day, code))""",
    """CREATE TABLE IF NOT EXISTS daban_advice (
        day TEXT NOT NULL, code TEXT NOT NULL, name TEXT, hy TEXT,
        grade TEXT, close REAL, limit_px REAL, band TEXT, score REAL,
        plan TEXT, risk TEXT, key_px TEXT, ts REAL,
        PRIMARY KEY (day, code))""",
    # —— 盘中异动预警（m3）——
    # 主键带 kind：同一秒一只票可以同时是「急拉」和「巨量」，那是两条不同的事实，
    # 用 (day,hm,code) 会把其中一条覆盖掉。
    # 落库的理由与 m30 复盘一致：**预警的价值在事后验证**——
    # 攒两三周才能回看「哪些异动后面真走了、哪些是噪音」，否则阈值永远只能拍脑袋。
    """CREATE TABLE IF NOT EXISTS alert (
        day TEXT NOT NULL, hm TEXT NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL,
        name TEXT, level TEXT, xver TEXT, kind_cn TEXT,
        px REAL, chg REAL, d_pct REAL, vpm REAL, tpm REAL, d_amt REAL,
        x_ratio REAL, note TEXT, ts REAL,
        PRIMARY KEY (day, hm, code, kind))""",
    # —— ETF 监测快照（m5/m33）——
    # 只落关注池+核心宽基（≤48 行/分钟，一天约 1.1 万行）。amount 是**亿元**（今日累计）。
    # 用途：①量比基准（近 5 日均额）重启后可从本地库复原，减少东财日K请求；
    #      ②盘后折溢价(盘后)的今收盘价来源（收盘轮落库）。
    """CREATE TABLE IF NOT EXISTS etf_snap (
        day TEXT NOT NULL, hm TEXT NOT NULL, code TEXT NOT NULL,
        name TEXT, pct REAL, amount REAL,
        px REAL,                 -- 场内价（收盘轮=今收盘，盘后折溢价的分子）
        ratio REAL, prem_open REAL, prem_close REAL,
        ts REAL, PRIMARY KEY (day, hm, code))""",
]

# 兼容旧库：给已存在的 position 表补列（ALTER 失败属正常，忽略即可）
_MIGRATE = [
    ("position", "bench", "TEXT"),
    ("position", "shares", "INTEGER"),
]


def init(force=False):
    """建表（幂等）。返回是否就绪。"""
    global _READY
    if _READY and not force:
        return True
    with _INIT_LOCK:
        c = conn()
        if c is None:
            return False
        try:
            for sql in SCHEMA:
                c.execute(sql)
            # 老库补列（表已存在时 CREATE IF NOT EXISTS 不会加新列）
            for tb, col, typ in _MIGRATE:
                try:
                    c.execute(f"ALTER TABLE {tb} ADD COLUMN {col} {typ}")
                except Exception:
                    pass
            c.execute("INSERT OR REPLACE INTO meta(k,v,updated_at) VALUES(?,?,?)",
                      ("schema_ver", "2", _now()))
            _READY = True
            return True
        except Exception as e:
            print(f"[store] 建表失败: {e}", flush=True)
            return False


def _safe(fn):
    """统一兜底：DB 异常绝不外抛（盯盘线程优先）。"""
    try:
        if not _READY and not init():
            return None
        return fn()
    except Exception as e:
        _FAILS["n"] += 1
        _FAILS["last"] = _now()
        if _FAILS["n"] <= 5 or _FAILS["n"] % 100 == 0:
            print(f"[store] 写失败(累计{_FAILS['n']}): {e}", flush=True)
        return None


# ---------------- 写入 ----------------
def upsert_item(it: dict):
    """候选池当前状态（一票一行）。"""
    def f():
        c = conn()
        c.execute("""INSERT INTO track_item
            (code,name,hy,tag,score,pick_date,pick_ts,pick_price,pick_pct,pos60,vs_ma5,vr,amt_yi,
             pick_low,pick_vwap,buy_rule,state,state_note,state_ts,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(code) DO UPDATE SET
             name=excluded.name, hy=excluded.hy, tag=excluded.tag, score=excluded.score,
             pick_price=excluded.pick_price, pick_pct=excluded.pick_pct,
             pick_low=COALESCE(track_item.pick_low, excluded.pick_low),
             pick_vwap=COALESCE(track_item.pick_vwap, excluded.pick_vwap),
             state=excluded.state, state_note=excluded.state_note,
             state_ts=excluded.state_ts, updated_at=excluded.updated_at""",
                  (it.get("code"), it.get("name"), it.get("hy"), it.get("tag"), it.get("score"),
                   it.get("pick_date"), it.get("pick_ts"), it.get("pick_price"), it.get("pick_pct"),
                   it.get("pos60"), it.get("vs_ma5"), it.get("vr"), it.get("amt_yi"),
                   it.get("pick_low"), it.get("pick_vwap"), it.get("buy_rule"),
                   it.get("state"), it.get("state_note"), it.get("state_ts"), _now()))
    return _safe(f)


def log_snap(rows: list):
    """批量写跟踪快照（时序）。rows = [{code, price, pct, ...}]"""
    if not rows:
        return None
    def f():
        c = conn()
        d, hm, ts = _day(), _hm(), _now()
        c.executemany("""INSERT INTO track_snap
            (code,day,ts,hm,price,pct,high,low,vwap,vr,amt_yi,turnover,state)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      [(r.get("code"), d, ts, hm, r.get("price"), r.get("pct"),
                        r.get("high"), r.get("low"), r.get("vwap"), r.get("vr"),
                        r.get("amt_yi"), r.get("turnover"), r.get("state")) for r in rows])
    return _safe(f)


def log_event(code, from_state, to_state, note):
    def f():
        c = conn()
        c.execute("""INSERT INTO track_event(code,day,ts,hm,from_state,to_state,note)
                     VALUES(?,?,?,?,?,?,?)""",
                  (code, _day(), _now(), _hm(), from_state, to_state, note))
    return _safe(f)


def log_auction(rows: list):
    """竞价快照。rows = [{code, gap, amt_yi, grade, fake, note}]"""
    if not rows:
        return None
    def f():
        c = conn()
        d, ts, hm = _day(), _now(), _hm()
        c.executemany("""INSERT INTO auction_snap
            (code,day,ts,hm,gap,amt_yi,grade,fake,note) VALUES(?,?,?,?,?,?,?,?,?)""",
                      [(r.get("code"), d, ts, hm, r.get("gap"), r.get("amt_yi"),
                        r.get("grade"), 1 if r.get("fake") else 0, r.get("note")) for r in rows])
    return _safe(f)


def log_signal(sig: dict):
    """14:30 信号落库（每日一条）。"""
    def f():
        e = sig.get("env") or {}
        c = conn()
        c.execute("""INSERT OR REPLACE INTO signal
            (day,ts,hm,env_temp,env_ld,env_dn5,env_vol_ratio,env_block,verdict,
             n_confirmed,n_degraded,n_failed,payload)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (sig.get("date") or _day(), sig.get("ts") or _now(), sig.get("hm"),
                   e.get("temp"), e.get("ld"), e.get("dn5"), e.get("vol_ratio"),
                   sig.get("env_block"), sig.get("verdict"),
                   len(sig.get("confirmed") or []), len(sig.get("degraded") or []),
                   len(sig.get("failed") or []),
                   json.dumps(sig, ensure_ascii=False)))
    return _safe(f)


def log_review(day, payload, kind="daily"):
    def f():
        c = conn()
        c.execute("INSERT OR REPLACE INTO daily_review(day,ts,kind,payload) VALUES(?,?,?,?)",
                  (day, _now(), kind, json.dumps(payload, ensure_ascii=False)))
    return _safe(f)


# ---------------- 市场复盘报告（m30）----------------
def log_review_report(rep: dict):
    """落一份时点复盘报告。同一 (day, sid) 重复生成会覆盖（rebuild 语义）。"""
    def f():
        c = conn()
        concl = rep.get("concl") or {}
        c.execute(
            "INSERT OR REPLACE INTO review_report"
            "(day,sid,label,kind,hm,gen_ts,score,level,payload) VALUES(?,?,?,?,?,?,?,?,?)",
            (rep.get("date"), rep.get("id"), rep.get("label"), rep.get("kind"),
             rep.get("hm"), rep.get("ts"), concl.get("score"), concl.get("level"),
             json.dumps(rep, ensure_ascii=False)))
    return _safe(f)


def reviews_of(day=None):
    """某日全部复盘报告 → [{sid,label,kind,hm,gen_ts,score,level,report(dict)}]，按生成时间排序。

    注意 `q()` 已经把行转成 dict，取列必须用列名——用 r[0] 会 KeyError，
    再被这里兜底吞成 []，表现就是「库里明明有、接口永远空」（踩过）。
    """
    out = []
    try:
        rows = q("SELECT sid,label,kind,hm,gen_ts,score,level,payload FROM review_report"
                 " WHERE day=? ORDER BY gen_ts", (_day() if day is None else day,)) or []
        for r in rows:
            try:
                payload = json.loads(r.get("payload") or "{}")
            except Exception:
                payload = {}
            out.append({"sid": r.get("sid"), "label": r.get("label"), "kind": r.get("kind"),
                        "hm": r.get("hm"), "gen_ts": r.get("gen_ts"), "score": r.get("score"),
                        "level": r.get("level"), "report": payload})
    except Exception as e:
        print(f"[store] reviews_of 失败: {e}", flush=True)
        return []
    return out


def review_days(limit=20):
    """有复盘报告的交易日列表（新→旧）。"""
    try:
        rows = q("SELECT day, COUNT(*) AS n FROM review_report GROUP BY day"
                 " ORDER BY day DESC LIMIT ?", (limit,)) or []
        return [{"day": r.get("day"), "n": r.get("n")} for r in rows]
    except Exception as e:
        print(f"[store] review_days 失败: {e}", flush=True)
        return []


# ---------------- 打板专项（m32）----------------
def log_daban(day: str, out: dict):
    """落 m32 一轮结果（四张表）。同一 (day, code) 覆盖，多次调用幂等。

    只落"有决策价值"的字段，不落整份 payload：
    首板池 80 行 × 每分钟一轮 × 240 分钟 = 1.9 万行/日，整份 JSON 会把库撑爆，
    而真正要回查的是「当时怎么判的」，逐行字段已经够用。
    """
    ts = _now()
    fb = (out.get("first_board") or {}).get("rows") or []
    nx = (out.get("next") or {}).get("rows") or []
    w30 = (out.get("watch30") or {}).get("rows") or []
    adv = (out.get("advice") or {}).get("rows") or []
    res = {"fb": 0, "next": 0, "track": 0, "advice": 0, "err": []}

    def f():
        c = conn()
        # 每张表各自兜底：一张表写失败不能把其余三张一起丢掉
        # （踩过：首板表某行字段异常 → 整轮 upsert 中断 → 表永远是空的，还看不出来）
        for r in fb:
            try:
                c.execute(
                    "INSERT OR REPLACE INTO daban_first_board"
                    "(day,code,name,hy,score,band,veto,amount,amount_est,fund,ltsz,hs,zbc,fbt,"
                    "pct,one_word,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (day, r.get("code"), r.get("name"), r.get("hy"), r.get("score"),
                     r.get("band"), ",".join(r.get("veto") or []), r.get("amount_yi"),
                     r.get("amount_est_yi"), r.get("fund_yi"), r.get("ltsz_yi"),
                     r.get("hs"), r.get("zbc"), r.get("fbt_hm"), r.get("pct"),
                     1 if r.get("one_word") else 0, ts))
                res["fb"] += 1
            except Exception as e:
                res["err"].append(f"fb:{r.get('code')}:{e}")
        for r in nx:
            try:
                c.execute(
                    "INSERT OR REPLACE INTO daban_next"
                    "(day,code,name,hy,fb_day,case_id,case_name,label,why,pct,open_pct,ts)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (day, r.get("code"), r.get("name"), r.get("hy"), r.get("fb_day"),
                     r.get("case"), r.get("case_name"), r.get("label"), r.get("why"),
                     r.get("pct"), r.get("open_pct"), ts))
                res["next"] += 1
            except Exception as e:
                res["err"].append(f"next:{r.get('code')}:{e}")
        for r in w30:
            try:
                n = r.get("node") or {}
                c.execute(
                    "INSERT OR REPLACE INTO daban_track"
                    "(day,code,name,hy,d_fb,bars,fb_close,t1,t3,t5,t10,t20,max_up,max_dd,"
                    "pb_ok,pb_n,dd,ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (day, r.get("code"), r.get("name"), r.get("hy"), r.get("d_fb"),
                     r.get("bars"), r.get("fb_close"), n.get("t1"), n.get("t3"), n.get("t5"),
                     n.get("t10"), n.get("t20"), r.get("max_up"), r.get("max_dd"),
                     1 if r.get("pb_ok") else 0, r.get("pb_n"), r.get("dd"), ts))
                res["track"] += 1
            except Exception as e:
                res["err"].append(f"track:{r.get('code')}:{e}")
        for r in adv:
            try:
                c.execute(
                    "INSERT OR REPLACE INTO daban_advice"
                    "(day,code,name,hy,grade,close,limit_px,band,score,plan,risk,key_px,ts)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (day, r.get("code"), r.get("name"), r.get("hy"), r.get("grade"),
                     r.get("close"), r.get("limit_px"), r.get("band"), r.get("score"),
                     " | ".join(r.get("plan") or []), " | ".join(r.get("risk") or []),
                     json.dumps(r.get("key_px") or {}, ensure_ascii=False), ts))
                res["advice"] += 1
            except Exception as e:
                res["err"].append(f"adv:{r.get('code')}:{e}")
        return res

    return _safe(f)


def daban_advice_of(day=None):
    """某日的次日建议（回查「昨天是怎么说的」）。"""
    try:
        rows = q("SELECT * FROM daban_advice WHERE day=? ORDER BY rowid",
                 (_day() if day is None else day,)) or []
        return rows
    except Exception as e:
        print(f"[store] daban_advice_of 失败: {e}", flush=True)
        return []


def daban_track_of(code, limit=30):
    """某只票的首板跟踪历史（跨日，用于看 T+1/3/5/10/20 实际兑现）。"""
    try:
        return q("SELECT day,d_fb,bars,t1,t3,t5,t10,t20,max_up,max_dd,pb_ok,pb_n,dd"
                 " FROM daban_track WHERE code=? ORDER BY day DESC LIMIT ?",
                 (code, limit)) or []
    except Exception as e:
        print(f"[store] daban_track_of 失败: {e}", flush=True)
        return []


# ---------------- 盘中异动预警（m3） ----------------
def alert_add(rows):
    """批量写入预警（幂等：同日同秒同票同 kind 只留一条）。返回写入条数。

    **这里不做去重判断**——去重是 alert.Dedup 的职责（按 (kind,code) 冷却）。
    库层只负责「同一秒的同一件事不要写两次」（主键冲突即忽略），
    两层职责分开，出问题时能立刻定位是「判据太松」还是「冷却失效」。
    """
    if not rows:
        return 0
    def f():
        c = conn()
        n = 0
        for r in rows:
            c.execute(
                "INSERT OR REPLACE INTO alert"
                " (day,hm,code,kind,name,level,xver,kind_cn,px,chg,d_pct,vpm,tpm,"
                "  d_amt,x_ratio,note,ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r.get("day"), r.get("hm"), str(r.get("code")), r.get("kind"),
                 r.get("name"), r.get("level"), r.get("xver"), r.get("kind_cn"),
                 r.get("px"), r.get("chg"), r.get("d_pct"), r.get("vpm"),
                 r.get("tpm"), r.get("d_amt"), r.get("x_ratio"),
                 r.get("note") or r.get("_note"), _now()))
            n += 1
        return n
    return _safe(f) or 0


def alerts_of(day=None, limit=300, level=None, kind=None):
    """某日预警流（时间倒序）。版本回查「今天都报过什么」。"""
    day = day or _day()
    sql = ("SELECT day,hm,code,kind,name,level,xver,kind_cn,px,chg,d_pct,vpm,tpm,"
           " d_amt,x_ratio,note FROM alert WHERE day=?")
    args = [day]
    if level:
        sql += " AND level=?"
        args.append(level)
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    sql += " ORDER BY hm DESC LIMIT ?"
    args.append(limit)
    try:
        return q(sql, tuple(args)) or []
    except Exception as e:
        print(f"[store] alerts_of 失败: {e}", flush=True)
        return []


def alert_stat(day=None):
    """某日各 kind / level 计数（用于「异动密度」与阈值标定）。"""
    day = day or _day()
    try:
        return {
            "kind": q("SELECT kind, COUNT(*) AS n FROM alert WHERE day=? GROUP BY kind", (day,)),
            "level": q("SELECT level, COUNT(*) AS n FROM alert WHERE day=? GROUP BY level", (day,)),
        }
    except Exception as e:
        print(f"[store] alert_stat 失败: {e}", flush=True)
        return {"kind": [], "level": []}



def ai_session(sid, title, kind="watch", meta=None):
    def f():
        c = conn()
        c.execute("INSERT OR REPLACE INTO ai_session(id,ts,kind,title,day,meta) VALUES(?,?,?,?,?,?)",
                  (sid, _now(), kind, title, _day(),
                   json.dumps(meta or {}, ensure_ascii=False)))
    return _safe(f)


def ai_msg(sid, role, content, meta=None):
    def f():
        c = conn()
        c.execute("INSERT INTO ai_msg(session_id,ts,role,content,meta) VALUES(?,?,?,?,?)",
                  (sid, _now(), role, content,
                   json.dumps(meta or {}, ensure_ascii=False)))
    return _safe(f)


# ---------------- 查询 ----------------
def q(sql, args=()):
    def f():
        c = conn()
        return [dict(r) for r in c.execute(sql, args).fetchall()]
    return _safe(f) or []


def one(sql, args=()):
    r = q(sql, args)
    return r[0] if r else None


def stats():
    """各表行数，用于健康检查。"""
    out = {}
    for t in ("track_item", "track_snap", "track_event", "signal",
              "auction_snap", "ai_session", "ai_msg", "daily_review", "bar_daily",
              "position", "position_snap", "tick_log"):
        r = one(f"SELECT COUNT(*) AS n FROM {t}")
        out[t] = r["n"] if r else None
    try:
        out["_db_mb"] = round(DB_PATH.stat().st_size / 1e6, 2) if DB_PATH.exists() else 0
    except Exception:
        out["_db_mb"] = None
    return out


def recent_events(day=None, limit=30):
    return q("""SELECT * FROM track_event WHERE day=? ORDER BY ts DESC LIMIT ?""",
             (day or _day(), limit))


# ---------------- 持仓（m29） ----------------
def pos_add(d: dict):
    """新增/更新持仓。code 主键，重复提交按更新处理（改成本/股数/备注）。"""
    def f():
        c = conn()
        c.execute("""INSERT INTO position
            (code,name,hy,cost,cost_low,cost_high,shares,open_date,note,bench,added_ts,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
             ON CONFLICT(code) DO UPDATE SET
             name=COALESCE(excluded.name, position.name),
             hy=COALESCE(excluded.hy, position.hy),
             cost=excluded.cost,
             cost_low=COALESCE(excluded.cost_low, position.cost_low),
             cost_high=COALESCE(excluded.cost_high, position.cost_high),
             shares=COALESCE(excluded.shares, position.shares),
             open_date=COALESCE(excluded.open_date, position.open_date),
             note=COALESCE(excluded.note, position.note),
             bench=COALESCE(excluded.bench, position.bench),
             updated_at=excluded.updated_at""",
                  (d.get("code"), d.get("name"), d.get("hy"), d.get("cost"),
                   d.get("cost_low"), d.get("cost_high"), d.get("shares"),
                   d.get("open_date"), d.get("note"), d.get("bench"),
                   _now(), _now()))
    return _safe(f)


def pos_del(code):
    def f():
        c = conn()
        c.execute("DELETE FROM position WHERE code=?", (code,))
    return _safe(f)


def pos_list():
    return q("SELECT * FROM position ORDER BY added_ts")


def pos_set_hy(code, hy=None, name=None, bench=None):
    """回填行业/名称/基准（接口查到的，不必每次重查）。"""
    def f():
        c = conn()
        c.execute("""UPDATE position SET hy=COALESCE(?,hy), name=COALESCE(?,name),
                     bench=COALESCE(?,bench), updated_at=? WHERE code=?""",
                  (hy, name, bench, _now(), code))
    return _safe(f)


def pos_log_snap(rows: list):
    if not rows:
        return None
    def f():
        c = conn()
        d, ts, hm = _day(), _now(), _hm()
        c.executemany("""INSERT INTO position_snap
            (code,day,ts,hm,price,pct,pnl_pct,excess_mkt,excess_sec,state)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
                      [(r.get("code"), d, ts, hm, r.get("price"), r.get("pct"),
                        r.get("pnl_pct"), r.get("excess_mkt"), r.get("excess_sec"),
                        r.get("state")) for r in rows])
    return _safe(f)


def tick_log(rows: list):
    """TICK 聚合落库（60s 一条，调用方负责节流）。覆盖持仓/候选池/涨停池。"""
    if not rows:
        return None
    def f():
        c = conn()
        d, ts, hm = _day(), _now(), _hm()
        c.executemany("""INSERT INTO tick_log
            (code,day,ts,hm,pool,price,pct,buy_ratio,net,tag,note)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                      [(r.get("code"), d, ts, hm, r.get("pool"),
                        r.get("price"), r.get("pct"), r.get("ratio"),
                        r.get("net"), r.get("tag"), r.get("note")) for r in rows])
    return _safe(f)


def ticks_of(code, day=None):
    """某只标的当日 TICK 聚合序列（盘后复盘主力行为演变）。"""
    return q("""SELECT * FROM tick_log WHERE code=? AND day=? ORDER BY ts""",
             (code, day or _day()))


def tick_pool_of(pool, day=None, limit=500):
    """某类池子当日最新 TICK 记录（按 code 取最后一条），用于盘后横向对比。"""
    return q("""SELECT t.* FROM tick_log t
                JOIN (SELECT code, MAX(ts) AS mts FROM tick_log
                      WHERE day=? AND pool=? GROUP BY code) x
                  ON t.code=x.code AND t.ts=x.mts
                WHERE t.day=? AND t.pool=? ORDER BY t.buy_ratio DESC LIMIT ?""",
             (day or _day(), pool, day or _day(), pool, limit))


def snaps_of(code, day=None):
    return q("""SELECT * FROM track_snap WHERE code=? AND day=? ORDER BY ts""",
             (code, day or _day()))


# ---------------- ETF 监测（m5/m33） ----------------
def etf_snap_add(rows):
    """关注池 ETF 快照批量落库（INSERT OR REPLACE，主键 day+hm+code）。"""
    if not rows:
        return None
    d, ts, hm = _day(), _now(), _hm()
    def f():
        c = conn()
        c.executemany("""INSERT OR REPLACE INTO etf_snap
            (day,hm,code,name,pct,amount,px,ratio,prem_open,prem_close,ts)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                      [(d, r.get("hm") or hm, r.get("code"), r.get("name"),
                        r.get("pct"), r.get("amount"), r.get("px"),
                        r.get("ratio"), r.get("prem_open"), r.get("prem_close"), ts)
                       for r in rows])
    return _safe(f)


def etf_base5(code, before_day=None):
    """近 5 个完整交易日的日均成交额（亿元），量比基准的本地复原口。

    每个 day 只取当日**最后一条**快照（收盘轮的 amount=全天额）；
    before_day 之后的不算——当日累计额混进基准会把量比压低（踩过 _CURVE 同型坑）。
    快照不是每天都收满（服务停机），宁缺勿错：不足 5 日返回实际均额并带 n。
    """
    day = before_day or _day()
    rows = q("""SELECT day, amount FROM etf_snap
                WHERE code=? AND day<? AND amount IS NOT NULL
                ORDER BY day DESC, hm DESC LIMIT 80""", (code, day))
    if not rows:
        return None
    per_day, seen = [], set()
    for r in rows:
        # 已按 day DESC, hm DESC 排序，第一次见到的 day 就是该日最后一条
        if r["day"] not in seen:
            seen.add(r["day"])
            per_day.append(float(r["amount"]))
        if len(per_day) >= 5:
            break
    if not per_day:
        return None
    return {"avg": round(sum(per_day) / len(per_day), 4),
            "n": len(per_day)}


def etf_last_day_of(code, day=None):
    """该 ETF 当日最后一条快照（收盘价/全天额，盘后折溢价用）。"""
    return one("""SELECT * FROM etf_snap WHERE code=? AND day=?
                  ORDER BY hm DESC LIMIT 1""", (code, day or _day()))


if __name__ == "__main__":
    ok = init(force=True)
    print(f"DB: {DB_PATH}")
    print(f"初始化: {'OK' if ok else 'FAIL'}")
    print("表统计:", json.dumps(stats(), ensure_ascii=False, indent=1))
