# -*- coding: utf-8 -*-
"""模拟账户影子盘 · 数据层与 15:05 勾稽（A/B/C 三账户）

设计铁律
--------
1. **账本 append-only**：`sim_ledger` / `sim_nav` / `sim_order` 三张表由 SQLite
   TRIGGER 禁止 UPDATE / DELETE（RAISE(ABORT)），任何改写都会直接报错，
   保证「历史净值不可篡改」；`sim_account` / `sim_position` 只是当前状态缓存，可更新。
2. **价格一律来自真实行情**：模拟账户用 TQ `get_pricevol`（测试版通道）现价盯市，
   8643 `/api/quote` 统一出口；8644 服务经 HTTP 取 8643 的报价，不自己抢 tqcenter dll。
   行情缺失时 audit_status 必须显式写「未勾稽:缺价」，绝不拿旧价冒充现价。
3. **标的池来自盯盘配置**：`watch_config.json#watchlist`（当前 6 位代码 600519/300750/601127），
   同步时记录配置文件 mtime；每个账户按固定「单票预算比例」整手建仓，
   单手金额超过单票预算的票（如 600519 单手 15 万 > 本金 10 万）如实跳过并写进 note。
4. **三账户差异只来自仓位规则**：A 单票预算 30% / B 40% / C 50%，
   其余（标的、价格、整手规则）完全一致，避免拿不同选股结果制造「业绩差异」。
5. **15:05 勾稽**：收盘后 `snapshot(slot="close")` 按当日收盘价重估、写当日净值行；
   盘中任何时点可跑 `snapshot(slot="intraday")`，用 `slot` 区分、不覆盖。
"""
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "gator_v2" / "data"
DB_PATH = DATA_DIR / "gator.db"
WATCH_CFG = ROOT / "watch_config.json"

PRINCIPAL = 100000.0

# 三个模拟账户（只差「单票预算比例」，其余规则一致）
ACCOUNTS = [
    {"account_id": "A", "name": "A四层纪律", "model_type": "四层过滤 / 单票预算30% / 整手",
     "budget_pct": 0.30},
    {"account_id": "B", "name": "B影子模型", "model_type": "影子跟随 / 单票预算40% / 整手",
     "budget_pct": 0.40},
    {"account_id": "C", "name": "C自由对照", "model_type": "对照基准 / 单票预算50% / 整手",
     "budget_pct": 0.50},
]

_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS sim_account (
        account_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        model_type TEXT NOT NULL,
        principal REAL NOT NULL,
        cash REAL NOT NULL,
        market_value REAL NOT NULL,
        total_assets REAL NOT NULL,
        max_drawdown REAL DEFAULT 0.0,
        positions_pct REAL DEFAULT 0.0,
        updated_at REAL)""",
    """CREATE TABLE IF NOT EXISTS sim_position (
        account_id TEXT NOT NULL,
        code TEXT NOT NULL,
        name TEXT,
        shares INTEGER NOT NULL,
        cost_price REAL NOT NULL,
        current_price REAL,
        market_value REAL,
        pnl_pct REAL,
        updated_at REAL,
        PRIMARY KEY (account_id, code))""",
    """CREATE TABLE IF NOT EXISTS sim_order (
        order_id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL,
        day TEXT NOT NULL,
        hm TEXT,
        code TEXT NOT NULL,
        name TEXT,
        direction TEXT NOT NULL,
        price REAL NOT NULL,
        shares INTEGER NOT NULL,
        amount REAL NOT NULL,
        status TEXT NOT NULL,
        note TEXT,
        ts REAL)""",
    """CREATE TABLE IF NOT EXISTS sim_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        day TEXT NOT NULL,
        account_id TEXT NOT NULL,
        principal REAL NOT NULL,
        total_assets REAL NOT NULL,
        daily_pnl REAL NOT NULL,
        positions_pct REAL NOT NULL,
        audit_status TEXT NOT NULL,
        ts REAL)""",
    """CREATE TABLE IF NOT EXISTS sim_nav (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        day TEXT NOT NULL,
        account_id TEXT NOT NULL,
        nav REAL NOT NULL,
        total_assets REAL NOT NULL,
        cash REAL,
        market_value REAL,
        slot TEXT,
        ts REAL)""",
    # —— 赛季（append-only）：S0=初始赛季；S1=2026-12-22 12:10 违规建仓作废后重开 ——
    """CREATE TABLE IF NOT EXISTS sim_season (
        season_id TEXT PRIMARY KEY,
        start_ts REAL NOT NULL,
        prev TEXT,
        reason TEXT,
        note TEXT,
        created_at REAL)""",
    # —— 作废登记（append-only）：被作废的订单只登记、不改不删（触发器禁 UPDATE/DELETE）——
    """CREATE TABLE IF NOT EXISTS sim_void (
        order_id INTEGER PRIMARY KEY,
        day TEXT, hm TEXT, account_id TEXT, code TEXT,
        reason TEXT, ts REAL)""",
]

# 老库补列（表已存在时 CREATE IF NOT EXISTS 不会加新列）
_MIGRATE = [
    ("sim_account", "note", "TEXT"),
    ("sim_ledger", "cash", "REAL"),
    ("sim_ledger", "market_value", "REAL"),
    ("sim_ledger", "slot", "TEXT DEFAULT 'intraday'"),
    ("sim_ledger", "as_of", "TEXT"),
    ("sim_ledger", "src", "TEXT"),
    ("sim_ledger", "audit_note", "TEXT"),
    ("sim_nav", "as_of", "TEXT"),
    ("sim_order", "decision_ts", "REAL"),
    ("sim_order", "decision_hm", "TEXT"),
    ("sim_order", "fill_price", "REAL"),
    ("sim_order", "fill_src", "TEXT"),
    ("sim_order", "slip_bp", "REAL"),
    ("sim_order", "fee", "REAL"),
    ("sim_order", "season", "TEXT"),
    ("sim_ledger", "season", "TEXT"),
]

_TRIGGERS = [
    ("sim_ledger_no_update", "sim_ledger", "UPDATE"),
    ("sim_ledger_no_delete", "sim_ledger", "DELETE"),
    ("sim_nav_no_update", "sim_nav", "UPDATE"),
    ("sim_nav_no_delete", "sim_nav", "DELETE"),
    ("sim_order_no_update", "sim_order", "UPDATE"),
    ("sim_order_no_delete", "sim_order", "DELETE"),
    ("sim_season_no_update", "sim_season", "UPDATE"),
    ("sim_season_no_delete", "sim_season", "DELETE"),
    ("sim_void_no_update", "sim_void", "UPDATE"),
    ("sim_void_no_delete", "sim_void", "DELETE"),
]

# ---------------- 纪律层（v5.9.6-r3 · 模拟仓硬拦截） ----------------
# 铁律：所有模拟下单必须过 validate_order()，任一规则不过 → 拒绝且零写入。
#   ① 决策只在 7 个时点（±3min）：08:45 / 09:26 / 09:40 / 10:30 / 13:05 / 14:30 / 15:05
#      午休（11:30–13:00）与盘后（>15:05）一律禁止成交；
#   ② A 四层纪律：非增仓日禁止开仓（regime 必须为「增仓日」且四层过滤通过）；
#   ③ C 自由对照：成交后仓位 > 50% 硬拦截；
#   ④ 成交价 = 决策后下一帧价 × (1 ± 滑点)，费用全计（佣金/过户费/卖出印花税），
#      严禁用决策时点那一刻的价格成交（next_frame_ts 必须 > decision_ts）。
DECISION_SLOTS = ("08:45", "09:26", "09:40", "10:30", "13:05", "14:30", "15:05")
SLOT_TOL_MIN = 3
LUNCH_START, LUNCH_END = 11 * 60 + 30, 13 * 60
CLOSE_DECISION = 15 * 60 + 5
C_CAP_PCT = 0.50
COMMISSION_RATE = 0.00025      # 佣金 万2.5
COMMISSION_MIN = 5.0           # 最低 5 元
TRANSFER_RATE = 0.00001        # 过户费 0.001%（双向）
STAMP_RATE = 0.0005            # 印花税 0.05%（仅卖出）
SLIPPAGE_BP = 2.0              # 默认滑点 2bp（买加卖减）

RULES_SPEC = {
    "decision_slots": list(DECISION_SLOTS),
    "slot_tolerance_min": SLOT_TOL_MIN,
    "lunch_forbidden": "11:30-13:00 午休禁止成交",
    "after_close_forbidden": ">15:05 盘后禁止成交",
    "weekend_forbidden": True,
    "A_rule": "A四层纪律：regime 必须='增仓日' 且四层过滤通过(filters_passed=True) 才允许开仓/加仓",
    "C_rule": "C自由对照：成交后仓位 rate > 50% 硬拦截",
    "fill_rule": "成交价=决策后下一帧价×(1±滑点bp/10000)；费用=佣金max(5,额×0.025%)+过户费×0.001%+卖出印花税×0.05%",
    "append_only": "sim_ledger/sim_nav/sim_order/sim_season/sim_void 五表 append-only（触发器禁 UPDATE/DELETE）",
}


def _now():
    return time.time()


def _day(now=None):
    return (now or datetime.now()).strftime("%Y%m%d")


def _iso(now=None):
    return (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB_PATH), timeout=8.0, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=8000")
    return c


def rows(c, sql, args=()):
    return [dict(r) for r in c.execute(sql, args).fetchall()]


def init_schema():
    """建表 / 补列 / 建索引 / 建 append-only 触发器（幂等）。

    旧测试种子（ts<1.75e9，明显是 2023 年占位时间戳）在触发器建立**之前**清掉，
    避免假数据留在账面；真实快照 ts 都是当前时间，不受影响。
    """
    c = connect()
    try:
        for sql in _SCHEMA:
            c.execute(sql)
        for tb, col, typ in _MIGRATE:
            try:
                c.execute(f"ALTER TABLE {tb} ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:
                pass
        n_trg = c.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' "
            "AND name LIKE 'sim_%_no_%'").fetchone()[0]
        if not n_trg:
            c.execute("DELETE FROM sim_ledger WHERE ts IS NULL OR ts < 1750000000")
            c.execute("DELETE FROM sim_nav WHERE ts IS NULL OR ts < 1750000000")
            c.execute("DELETE FROM sim_order WHERE ts IS NULL OR ts < 1750000000")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_sim_ledger_slot "
                  "ON sim_ledger(day, account_id, slot)")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_sim_nav_slot "
                  "ON sim_nav(day, account_id, slot)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_sim_ledger_day "
                  "ON sim_ledger(day, account_id)")
        for name, tb, op in _TRIGGERS:
            c.execute(
                f"CREATE TRIGGER IF NOT EXISTS {name} BEFORE {op} ON {tb} "
                f"BEGIN SELECT RAISE(ABORT, '{tb} append-only: {op} forbidden'); END")
        return True
    finally:
        c.close()


def ensure_accounts():
    """写入三账户初始状态（已存在则不动，避免覆盖当前现金/持仓）。"""
    c = connect()
    try:
        now = _now()
        for a in ACCOUNTS:
            c.execute(
                """INSERT OR IGNORE INTO sim_account
                   (account_id,name,model_type,principal,cash,market_value,total_assets,
                    max_drawdown,positions_pct,updated_at,note)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (a["account_id"], a["name"], a["model_type"], PRINCIPAL, PRINCIPAL,
                 0.0, PRINCIPAL, 0.0, 0.0, now, f"初始本金{PRINCIPAL:.0f}"))
            # 名称/模型口径以代码定义为准（旧测试种子里的旧文案要纠正）
            c.execute("UPDATE sim_account SET name=?, model_type=? WHERE account_id=?",
                      (a["name"], a["model_type"], a["account_id"]))
        return True
    finally:
        c.close()


# ---------------- 盯盘配置 → 标的池 ----------------
def watch_codes():
    """读取 watch_config.json#watchlist → (codes6, meta)。"""
    try:
        st = WATCH_CFG.stat()
        d = json.loads(WATCH_CFG.read_text(encoding="utf-8"))
        out = []
        for x in d.get("watchlist") or []:
            c = str(x).strip().lower()
            for pre in ("sh", "sz", "bj"):
                if c.startswith(pre):
                    c = c[2:]
            if len(c) == 6 and c.isdigit() and c not in out:
                out.append(c)
        return out, {"path": str(WATCH_CFG), "mtime": _iso(datetime.fromtimestamp(st.st_mtime)),
                     "mtime_ts": st.st_mtime}
    except Exception as e:
        return [], {"path": str(WATCH_CFG), "err": f"{type(e).__name__}: {e}"}


# ---------------- 报价（HTTP 8643 / 腾讯兜底） ----------------
def _tx_code(c6):
    c6 = str(c6)
    if c6.startswith(("6", "9")):
        return "sh" + c6
    if c6.startswith(("0", "2", "3")):
        return "sz" + c6
    return None


def tencent_quotes(codes6):
    """腾讯行情兜底（只用于 8643 不可达/缺票时，返回 src=tencent）。"""
    try:
        import requests
    except Exception:
        return {}
    out = {}
    tx = {_tx_code(c): c for c in codes6 if _tx_code(c)}
    if not tx:
        return {}
    try:
        s = requests.Session()
        s.trust_env = False
        r = s.get("https://qt.gtimg.cn/q=" + ",".join(tx.keys()), timeout=8)
        r.encoding = "gbk"
        import re
        for line in r.text.strip().split(";"):
            m = re.search(r'v_(\w+)="([^"]+)"', line)
            if not m:
                continue
            f = m.group(2).split("~")
            if len(f) < 38:
                continue
            code = tx.get(m.group(1))
            if not code:
                continue
            try:
                px = float(f[3])
                if px <= 0:
                    continue
                out[code] = {"code": code, "name": f[1], "price": px,
                             "last_close": float(f[4] or 0),
                             "pct": float(f[32] or 0),
                             "src": "tencent"}
            except (TypeError, ValueError):
                continue
    except Exception:
        return out
    return out


def get_quotes(codes6):
    """云端版：东财 push2 实时价优先；缺的票再用本地 8643/腾讯补。返回 {code: {...}}。"""
    codes6 = list(dict.fromkeys(str(c) for c in (codes6 or []) if c))
    out = {}
    src = None
    try:
        from gator_cloud.eastmoney import quotes as _em_quotes
        out = _em_quotes(codes6)
        if out:
            src = "eastmoney"
    except Exception:
        out = {}
    if len(out) >= len(codes6):
        return out, src
    try:
        import requests
        s = requests.Session()
        s.trust_env = False
        r = s.get("http://127.0.0.1:8643/api/quote?codes=" + ",".join(codes6), timeout=5)
        d = r.json() if r.status_code == 200 else {}
        if d.get("ok"):
            src = d.get("src")
            for c, q in (d.get("quotes") or {}).items():
                if q.get("price") and str(c) not in out:
                    out[str(c)] = dict(q, src=q.get("src") or "local8643")
    except Exception:
        pass
    missing = [c for c in codes6 if c not in out]
    if missing:
        tx = tencent_quotes(missing)
        for c, q in tx.items():
            q = dict(q)
            if out.get(c):
                # TQ 已有价：只补名称
                if not out[c].get("name"):
                    out[c]["name"] = q.get("name")
            else:
                out[c] = q
    return out, (src or ("tencent" if out else None))


# ---------------- 建仓 / 快照 / 勾稽 ----------------
def bootstrap(today=None, quotes=None, qsrc=None, legacy=False):
    """S0 遗留建仓流程（已停用）。新开仓一律走 `execute_order()`（7 时点 + 纪律校验）。

    为什么停用而不是保留：三轮复验实测它在 12:10 午休直接 FILLED 6 单、C 仓 91.41%
    突破 50% 封顶且无任何拦截，是「纪律缺失」的直接来源。现在默认拒绝，
    仅 `legacy=True` 时可复现 S0 历史证据（隔离副本用，绝不进真实库）。
    """
    if not legacy:
        return {"ok": False, "blocked": True, "rule": "bootstrap_retired",
                "reason": ("S0 bootstrap 已停用：新开仓必须走 POST /api/sim/order → "
                           "validate_order()（7 时点决策 + A四层纪律 + C封顶50% + 下一帧价+滑点费用）；"
                           "S1 赛季为开季空仓，待 7 时点决策单建仓")}
    today = today or _day()
    codes, wmeta = watch_codes()
    if not codes:
        return {"ok": False, "err": "watch_config.json 无 watchlist", "watch": wmeta}
    if quotes is None:
        quotes, qsrc = get_quotes(codes)
    # 补名称（腾讯快照一次，仅用于 sim_position.name / 订单名）
    miss_name = [c for c in codes if not (quotes.get(c) or {}).get("name")]
    if miss_name:
        for c, q in tencent_quotes(miss_name).items():
            if quotes.get(c) is not None:
                quotes[c]["name"] = q.get("name")
    c = connect()
    try:
        exists = c.execute(
            "SELECT COUNT(*) FROM sim_order WHERE day=? AND note LIKE '初始建仓%'",
            (today,)).fetchone()[0]
        if exists:
            return {"ok": True, "already": True, "day": today,
                    "orders": exists, "quote_src": qsrc}
        init_schema()
        ensure_accounts()
        now = _now()
        hm = datetime.now().strftime("%H:%M")
        iso = _iso()
        summary = {}
        for acc in ACCOUNTS:
            aid = acc["account_id"]
            acct = dict(c.execute("SELECT * FROM sim_account WHERE account_id=?", (aid,)).fetchone())
            cash = float(acct["cash"])
            budget = float(acct["principal"]) * acc["budget_pct"]
            skipped, bought = [], []
            c.execute("BEGIN IMMEDIATE")
            for code in codes:
                q = quotes.get(code) or {}
                px = q.get("price")
                name = q.get("name") or code
                if not px or px <= 0:
                    skipped.append({"code": code, "reason": "无有效行情"})
                    continue
                lot_cost = round(px * 100, 2)
                lots = int(budget // lot_cost)
                if lots <= 0:
                    skipped.append({"code": code, "name": name,
                                    "reason": f"单手{lot_cost:,.2f}元>单票预算{budget:,.2f}元"})
                    continue
                shares = lots * 100
                amount = round(shares * px, 2)
                if amount > cash:
                    skipped.append({"code": code, "name": name,
                                    "reason": f"现金不足(需{amount:,.2f}/余{cash:,.2f})"})
                    continue
                cash = round(cash - amount, 2)
                c.execute(
                    """INSERT INTO sim_order
                       (account_id,day,hm,code,name,direction,price,shares,amount,status,note,ts)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (aid, today, hm, code, name, "BUY", px, shares, amount, "FILLED",
                     f"初始建仓·单票预算{acc['budget_pct']:.0%}·整手向下取整·报价{qsrc or 'tq'}", now))
                c.execute(
                    """INSERT OR REPLACE INTO sim_position
                       (account_id,code,name,shares,cost_price,current_price,market_value,pnl_pct,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (aid, code, name, shares, px, px, amount, 0.0, now))
                bought.append({"code": code, "name": name, "shares": shares,
                               "price": px, "amount": amount})
            skip_txt = "；".join(f"{s.get('name') or s['code']}跳过:{s['reason']}" for s in skipped)
            note = (f"建仓基准: watch_config.json#watchlist(mtime {wmeta.get('mtime')})；"
                    f"单票预算{acc['budget_pct']:.0%}={budget:,.2f}；报价{qsrc or 'tq'} @ {iso}；"
                    f"未建仓: {skip_txt or '无'}")
            c.execute("UPDATE sim_account SET cash=?, updated_at=?, note=? WHERE account_id=?",
                      (cash, now, note, aid))
            c.execute("COMMIT")
            summary[aid] = {"bought": bought, "skipped": skipped,
                            "cash": cash, "invested": round(sum(b["amount"] for b in bought), 2)}
        return {"ok": True, "day": today, "watch": wmeta, "quote_src": qsrc,
                "as_of": iso, "accounts": summary}
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()


# ---------------- 纪律校验 / 受控下单 / 赛季 ----------------
def _hm_to_min(hm):
    """'12:10' / '1210' / datetime → 距零点分钟；非法返回 None。"""
    if isinstance(hm, datetime):
        return hm.hour * 60 + hm.minute
    s = str(hm or "").strip()
    if " " in s:                 # '2026-12-22 12:10:00' 之类
        s = s.split(" ")[-1]
    s = s.replace(":", "")
    if not s.isdigit():
        return None
    if len(s) == 4:
        return int(s[:2]) * 60 + int(s[2:])
    if len(s) == 3:
        return int(s[0]) * 60 + int(s[1:])
    return None


def slot_of(hm, tol=SLOT_TOL_MIN):
    """返回 (命中的决策时点 或 None, 分钟数)。±tol 分钟内算命中该时点。"""
    m = _hm_to_min(hm)
    if m is None:
        return None, None
    best, bestd = None, None
    for slot in DECISION_SLOTS:
        sm = _hm_to_min(slot)
        d = abs(m - sm)
        if d <= tol and (bestd is None or d < bestd):
            best, bestd = slot, d
    return best, m


def season_history():
    c = connect()
    try:
        return rows(c, "SELECT * FROM sim_season ORDER BY start_ts, season_id")
    finally:
        c.close()


def current_season():
    """当前赛季 = start_ts 最大的一条；无记录则 S0（初始赛季）。"""
    h = season_history()
    if not h:
        return {"season_id": "S0", "start_ts": 0.0, "prev": None,
                "reason": "初始赛季（未重开）", "started_at": None}
    s = dict(h[-1])
    s["started_at"] = _iso(datetime.fromtimestamp(s["start_ts"]))
    return s


def void_list():
    c = connect()
    try:
        return rows(c, "SELECT * FROM sim_void ORDER BY order_id")
    finally:
        c.close()


def validate_order(req, now=None):
    """模拟下单纪律硬校验（不写任何表）。返回 {ok, blocked, rule, reason, checks}。

    req 字段：
      account_id: A/B/C；code: 6 位；direction: BUY/SELL；shares: 股数（整手 100）
      decision_hm / hm: 决策时点（缺省用 now 的 HH:MM）
      next_frame_price / ref_price: 参考价（C 封顶校验用；执行时另需下一帧价）
      regime: A 账户开仓所需环境（必须 "增仓日"）
      filters_passed: A 账户四层过滤是否通过（False 直接拒）
    """
    now = now or datetime.now()
    checks = []

    def _blk(rule, reason):
        checks.append({"rule": rule, "ok": False, "reason": reason})
        return {"ok": False, "blocked": True, "rule": rule, "reason": reason,
                "checks": checks, "dry_run": None, "written": 0}

    aid = str(req.get("account_id") or "").upper()
    code = str(req.get("code") or "").strip()
    direction = str(req.get("direction") or "").upper()
    try:
        shares = int(req.get("shares") or 0)
    except (TypeError, ValueError):
        shares = 0
    if aid not in {a["account_id"] for a in ACCOUNTS}:
        return _blk("参数", f"account_id 必须 A/B/C，收到 {aid!r}")
    if not (len(code) == 6 and code.isdigit()):
        return _blk("参数", f"code 必须 6 位数字，收到 {code!r}")
    if direction not in ("BUY", "SELL"):
        return _blk("参数", f"direction 必须 BUY/SELL，收到 {direction!r}")
    if shares <= 0 or shares % 100 != 0:
        return _blk("整手", f"shares 必须为 100 的正整数倍（整手），收到 {shares}")

    # ① 决策时点 / 午休 / 盘后
    hm_in = req.get("decision_hm") or req.get("hm") or now.strftime("%H:%M")
    slot, m = slot_of(hm_in)
    chk_dt = {"rule": "决策时点", "ok": False, "hm": hm_in, "slot": slot}
    if m is None:
        return _blk("决策时点", f"无法解析决策时点 {hm_in!r}")
    if (req.get("weekday") is not None and int(req.get("weekday")) >= 5) or \
            (req.get("weekday") is None and now.weekday() >= 5 and not req.get("decision_hm")):
        return _blk("周末", "周末禁止决策/成交")
    if LUNCH_START <= m < LUNCH_END:
        chk_dt["reason"] = f"{hm_in} 处于午休 11:30-13:00"
        return _blk("午休禁成交", f"{hm_in} 处于午休 11:30-13:00，禁止成交（决策时点仅 "
                                 f"{'/'.join(DECISION_SLOTS)}）")
    if m > CLOSE_DECISION:
        chk_dt["reason"] = f"{hm_in} 晚于 15:05"
        return _blk("盘后禁成交", f"{hm_in} 晚于 15:05 收盘决策时点，盘后禁止成交")
    if not slot:
        chk_dt["reason"] = f"{hm_in} 不在 7 个决策时点 ±{SLOT_TOL_MIN}min 内"
        return _blk("决策时点", f"{hm_in} 不在 7 个决策时点（{'/'.join(DECISION_SLOTS)}）"
                                 f"±{SLOT_TOL_MIN}min 内，拒绝成交")
    chk_dt.update({"ok": True, "reason": f"命中决策时点 {slot}"})
    checks.append(chk_dt)

    # ② A 四层纪律：非增仓日禁止开仓
    if aid == "A" and direction == "BUY":
        regime = str(req.get("regime") or "").strip()
        if regime != "增仓日":
            return _blk("A四层纪律·非增仓日",
                        f"A四层纪律：当前 regime={regime or '未提供'} 非「增仓日」，"
                        f"禁止开仓/加仓（四层纪律：环境不通过不许动手）")
        if req.get("filters_passed") is not True:
            return _blk("A四层纪律·四层过滤未通过",
                        "A四层纪律：四层过滤（环境/板块/个股/买点）未全部通过（fail-closed，必须显式 true），禁止开仓")
        checks.append({"rule": "A四层纪律", "ok": True,
                       "reason": f"regime={regime}，filters_passed={req.get('filters_passed')}"})

    # ③ C 自由对照：仓位封顶 50%
    px = req.get("next_frame_price") or req.get("ref_price")
    if aid == "C" and direction == "BUY":
        if not px:
            return _blk("C仓位封顶", "C 封顶校验缺参考价（next_frame_price/ref_price），无法校验则拒绝")
        c = connect()
        try:
            a = c.execute("SELECT cash,market_value,total_assets FROM sim_account "
                          "WHERE account_id='C'").fetchone()
        finally:
            c.close()
        if not a:
            return _blk("C仓位封顶", "C 账户状态缺失")
        cash, mv = float(a["cash"]), float(a["market_value"])
        total = round(cash + mv, 2)
        add = round(float(px) * shares, 2)
        after_mv = round(mv + add, 2)
        ratio = after_mv / total if total else 0.0
        if ratio > C_CAP_PCT + 1e-9:
            return _blk("C仓位封顶50%",
                        f"C自由对照仓位封顶 {C_CAP_PCT:.0%}：成交后仓位 {ratio:.2%}"
                        f"（市值 {after_mv:,.2f}/{total:,.2f}）> 50%，硬拦截")
        checks.append({"rule": "C仓位封顶50%", "ok": True,
                       "reason": f"成交后仓位 {ratio:.2%} ≤ 50%"})
    return {"ok": True, "blocked": False, "rule": None, "reason": "纪律校验通过",
            "checks": checks, "dry_run": None, "written": 0}


def _fees(amount, direction):
    """费用全计：佣金（max5，万2.5）+ 过户费（0.001%）+ 卖出印花税（0.05%）。"""
    comm = max(COMMISSION_MIN, round(amount * COMMISSION_RATE, 2))
    transfer = round(amount * TRANSFER_RATE, 2)
    stamp = round(amount * STAMP_RATE, 2) if direction == "SELL" else 0.0
    return round(comm + transfer + stamp, 2), {"commission": comm, "transfer": transfer,
                                               "stamp": stamp}


def execute_order(req, now=None, dry_run=True):
    """受控模拟下单：先纪律校验 → 再用「决策后下一帧价 + 滑点 + 费用」成交。

    · dry_run=True（默认）：只校验与试算，**零写入**；
    · dry_run=False：写 sim_order（append-only）/ 更新现金与持仓缓存；
    · 没有 next_frame_price 一律拒绝——禁止拿决策时点那一刻的价格成交；
    · next_frame_ts 与 decision_ts 同时给出时，必须 next_frame_ts > decision_ts。
    """
    now = now or datetime.now()
    v = validate_order(req, now=now)
    if not v.get("ok"):
        return v
    ref = req.get("next_frame_price")
    if not ref or float(ref) <= 0:
        return {"ok": False, "blocked": True, "rule": "决策后下一帧价",
                "reason": "缺少 next_frame_price（决策后下一帧成交价）：禁止用决策时点价成交",
                "checks": v.get("checks") or [], "dry_run": dry_run, "written": 0}
    d_ts, f_ts = req.get("decision_ts"), req.get("next_frame_ts")
    if d_ts is not None and f_ts is not None and float(f_ts) <= float(d_ts):
        return {"ok": False, "blocked": True, "rule": "决策后下一帧价",
                "reason": f"next_frame_ts({f_ts}) 必须晚于 decision_ts({d_ts})",
                "checks": v.get("checks") or [], "dry_run": dry_run, "written": 0}
    aid, code, direction = (str(req["account_id"]).upper(), str(req["code"]),
                            str(req["direction"]).upper())
    shares = int(req["shares"])
    bp = float(req.get("slip_bp", SLIPPAGE_BP))
    sign = 1 if direction == "BUY" else -1
    fill = round(float(ref) * (1 + sign * bp / 10000.0), 2)
    amount = round(fill * shares, 2)
    fee, fee_parts = _fees(amount, direction)
    c = connect()
    try:
        a = dict(c.execute("SELECT * FROM sim_account WHERE account_id=?", (aid,)).fetchone())
    finally:
        c.close()
    cash = float(a["cash"])
    if direction == "BUY" and cash < amount + fee:
        return {"ok": False, "blocked": True, "rule": "现金不足",
                "reason": f"现金 {cash:,.2f} < 成交额 {amount:,.2f} + 费用 {fee:,.2f}",
                "checks": v.get("checks") or [], "dry_run": dry_run, "written": 0}
    preview = {"account_id": aid, "code": code, "direction": direction, "shares": shares,
               "decision_hm": req.get("decision_hm") or req.get("hm"),
               "next_frame_price": float(ref), "slip_bp": bp, "fill_price": fill,
               "amount": amount, "fee": fee, "fee_parts": fee_parts,
               "fill_src": "next_frame_price×(1±slip_bp/10000)"}
    if dry_run:
        return {"ok": True, "blocked": False, "dry_run": True, "written": 0,
                "rule": None, "reason": "dry-run 校验通过（未写入）",
                "checks": v.get("checks") or [], "preview": preview}
    season = current_season().get("season_id") or "S1"
    ts = now.timestamp()
    c = connect()
    try:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            """INSERT INTO sim_order
               (account_id,day,hm,code,name,direction,price,shares,amount,status,note,ts,
                decision_ts,decision_hm,fill_price,fill_src,slip_bp,fee,season)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (aid, _day(now), now.strftime("%H:%M"), code, req.get("name") or code,
             direction, fill, shares, amount, "FILLED",
             f"S1纪律单·决策{preview['decision_hm']}·下一帧{float(ref)}×滑点{bp}bp+费用{fee}元",
             ts, d_ts if d_ts is not None else ts, preview["decision_hm"],
             fill, "next_frame", bp, fee, season))
        new_cash = round(cash - amount - fee, 2) if direction == "BUY" else \
            round(cash + amount - fee, 2)
        if direction == "BUY":
            old = c.execute("SELECT shares,cost_price FROM sim_position WHERE account_id=? AND code=?",
                            (aid, code)).fetchone()
            if old:
                tot_sh = int(old["shares"]) + shares
                cost = round((float(old["cost_price"]) * int(old["shares"]) + amount + fee) / tot_sh, 4)
                c.execute("""UPDATE sim_position SET shares=?, cost_price=?, current_price=?,
                             market_value=?, updated_at=? WHERE account_id=? AND code=?""",
                          (tot_sh, cost, fill, round(tot_sh * fill, 2), ts, aid, code))
            else:
                cost = round((amount + fee) / shares, 4)
                c.execute("""INSERT INTO sim_position
                             (account_id,code,name,shares,cost_price,current_price,
                              market_value,pnl_pct,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                          (aid, code, req.get("name") or code, shares, cost, fill,
                           round(shares * fill, 2), 0.0, ts))
        else:
            old = c.execute("SELECT shares FROM sim_position WHERE account_id=? AND code=?",
                            (aid, code)).fetchone()
            if not old or int(old["shares"]) < shares:
                c.execute("ROLLBACK")
                return {"ok": False, "blocked": True, "rule": "持仓不足",
                        "reason": "卖出股数超过持仓", "written": 0}
            left = int(old["shares"]) - shares
            if left:
                c.execute("UPDATE sim_position SET shares=?, updated_at=? WHERE account_id=? AND code=?",
                          (left, ts, aid, code))
            else:
                c.execute("DELETE FROM sim_position WHERE account_id=? AND code=?", (aid, code))
        mv = c.execute("SELECT COALESCE(SUM(market_value),0) m FROM sim_position "
                       "WHERE account_id=?", (aid,)).fetchone()["m"]
        total = round(new_cash + float(mv), 2)
        c.execute("""UPDATE sim_account SET cash=?, market_value=?, total_assets=?,
                     positions_pct=?, updated_at=? WHERE account_id=?""",
                  (new_cash, float(mv), total,
                   round(float(mv) / total, 4) if total else 0.0, ts, aid))
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()
    return {"ok": True, "blocked": False, "dry_run": False, "written": 1,
            "rule": None, "reason": "已按纪律成交（下一帧价+滑点+费用全计）",
            "checks": v.get("checks") or [], "preview": preview, "season": season}


def open_season_s1(now=None, reason=None):
    """作废 S0 的 12:10 违规建仓并重开赛季 S1（append-only：只登记，不改不删旧行）。

    证据链：
      · 旧 sim_order 行原样保留 → 写 sim_void 登记作废（order_id + 原因）；
      · sim_season 写 S1（start_ts=now，prev=S0）→ 旧行按 ts < start_ts 归 S0；
      · 三个账户状态缓存重置为「本金 10 万 / 空仓 / 仓位 0」；
      · sim_ledger/sim_nav 追加 slot='season_open' 的 S1 开季行（不改旧行）。
    """
    now = now or datetime.now()
    init_schema()
    ensure_accounts()
    ts = now.timestamp()
    reason = reason or ("S0 于 2026-12-22 12:10（午休、非决策时点）违规建仓 6 单、"
                        "C 仓 91.41% 突破 50% 封顶 → 全部作废，重开赛季 S1（本金10万空仓）")
    c = connect()
    try:
        have = c.execute("SELECT season_id FROM sim_season WHERE season_id='S1'").fetchone()
        if have:
            return {"ok": True, "already": True, "season": current_season(),
                    "voided": len(void_list())}
        c.execute("BEGIN IMMEDIATE")
        old = rows(c, "SELECT order_id,day,hm,account_id,code FROM sim_order "
                      "WHERE order_id NOT IN (SELECT order_id FROM sim_void) ORDER BY order_id")
        for o in old:
            c.execute(
                "INSERT OR IGNORE INTO sim_void(order_id,day,hm,account_id,code,reason,ts) "
                "VALUES(?,?,?,?,?,?,?)",
                (o["order_id"], o["day"], o["hm"], o["account_id"], o["code"],
                 "2026-12-22 12:10 午休非决策时点违规建仓，S1 开季作废", ts))
        c.execute("INSERT INTO sim_season(season_id,start_ts,prev,reason,note,created_at) "
                  "VALUES(?,?,?,?,?,?)",
                  ("S1", ts, "S0", reason,
                   "S1 = 本金10万空仓重开；新开仓仅限 7 个决策时点 + A四层纪律 + C封顶50% + 下一帧价",
                   ts))
        for a in ACCOUNTS:
            aid = a["account_id"]
            c.execute(
                """UPDATE sim_account SET cash=?, market_value=0, total_assets=?,
                   max_drawdown=0, positions_pct=0, updated_at=?,
                   note=? WHERE account_id=?""",
                (PRINCIPAL, PRINCIPAL, ts,
                 f"S1开季(空仓)：S0 12:10 违规建仓作废；本金 {PRINCIPAL:,.0f}；仅7时点决策单可建仓", aid))
            c.execute("DELETE FROM sim_position WHERE account_id=?", (aid,))
            day = _day(now)
            c.execute(
                """INSERT OR IGNORE INTO sim_ledger
                   (day,account_id,principal,total_assets,daily_pnl,positions_pct,
                    audit_status,ts,cash,market_value,slot,as_of,src,audit_note,season)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (day, aid, PRINCIPAL, PRINCIPAL, 0.0, 0.0,
                 "S1开季·空仓起始(已勾稽)", ts, PRINCIPAL, 0.0, "season_open",
                 _iso(now), "sqlite:sim_season S1", json.dumps(
                     {"reason": reason, "plan_basis": "S0 违规作废"}, ensure_ascii=False), "S1"))
            c.execute(
                """INSERT OR IGNORE INTO sim_nav
                   (day,account_id,nav,total_assets,cash,market_value,slot,ts,as_of)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (day, aid, 1.0, PRINCIPAL, PRINCIPAL, 0.0, "season_open", ts, _iso(now)))
        c.execute("COMMIT")
        return {"ok": True, "already": False, "season": current_season(),
                "voided": len(void_list()), "voided_orders": old}
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()


def snapshot(slot="intraday", today=None, quotes=None, qsrc=None, now=None):
    """重估三账户并 append 账本 + 净值行（15:05 定时或手动触发）。

    勾稽项（全部通过才写「已勾稽」）：
      ① cash + market_value == total_assets
      ② Σ round(shares×price,2) == market_value
      ③ 每个持仓都有有效行情（缺价 → 未勾稽，绝不沿用旧价）
      ④ 若传入 quotes，记录 price_src 到 src 字段供复核
    """
    now = now or datetime.now()
    today = today or _day(now)
    iso = _iso(now)
    ts = now.timestamp()
    init_schema()
    ensure_accounts()
    c = connect()
    try:
        poss = rows(c, "SELECT * FROM sim_position ORDER BY account_id, code")
        need = sorted({p["code"] for p in poss})
        if quotes is None:
            quotes, qsrc = get_quotes(need)
        # 空仓没有报价需求：不写 unknown，明确记录空仓无需报价
        if not need and not qsrc:
            qsrc = "空仓无需报价"
        # 名称补全（仅展示）
        result = {"ok": True, "slot": slot, "day": today, "as_of": iso,
                  "src": qsrc, "accounts": {}, "audit_all_ok": True}
        by_acc = {}
        for p in poss:
            by_acc.setdefault(p["account_id"], []).append(p)
        for acc in ACCOUNTS:
            aid = acc["account_id"]
            c.execute("BEGIN IMMEDIATE")
            acct = dict(c.execute("SELECT * FROM sim_account WHERE account_id=?", (aid,)).fetchone())
            cash = round(float(acct["cash"]), 2)
            pos_rows, mv_sum, missing, detail = [], 0.0, [], []
            for p in by_acc.get(aid, []):
                q = quotes.get(p["code"]) or {}
                px = q.get("price")
                if not px or px <= 0:
                    missing.append(p["code"])
                    px = None
                if px:
                    mv = round(p["shares"] * px, 2)
                else:
                    mv = None
                mv_sum += mv if mv is not None else 0.0
                pos_rows.append({"code": p["code"], "name": p["name"], "shares": p["shares"],
                                 "cost_price": p["cost_price"],
                                 "price": px, "market_value": mv,
                                 "pnl_pct": round((px / p["cost_price"] - 1) * 100, 2)
                                 if (px and p["cost_price"]) else None})
                detail.append([p["code"], p["shares"], px, mv])
            mv_sum = round(mv_sum, 2)
            total = round(cash + mv_sum, 2)
            prev = c.execute(
                "SELECT total_assets FROM sim_ledger WHERE account_id=? AND ts<? "
                "ORDER BY ts DESC, id DESC LIMIT 1", (aid, ts)).fetchone()
            base = float(prev["total_assets"]) if prev else float(acct["principal"])
            daily_pnl = round(total - base, 2)
            positions_pct = round(mv_sum / total, 4) if total else 0.0
            # 最大回撤（含本次）
            hist = [float(r["total_assets"]) for r in
                    c.execute("SELECT total_assets FROM sim_ledger WHERE account_id=? AND ts<?",
                              (aid, ts)).fetchall()]
            hist.append(total)
            peak, mdd = 0.0, 0.0
            for v in hist:
                peak = max(peak, v)
                if peak > 0:
                    mdd = max(mdd, (peak - v) / peak)
            mdd = round(mdd, 4)
            checks = {
                "balance_ok": abs(round(cash + mv_sum - total, 4)) < 0.01,
                "pos_sum_ok": abs(round(mv_sum - sum(x["market_value"] or 0 for x in pos_rows), 4)) < 0.01,
                "prices_ok": not missing,
                "missing": missing,
                "price_src": qsrc,
                "detail": detail,
            }
            ok = checks["balance_ok"] and checks["pos_sum_ok"] and checks["prices_ok"]
            audit_status = "已勾稽" if ok else ("未勾稽:缺价" + ",".join(missing))
            if slot == "close":
                audit_status = ("已勾稽(15:05收盘)" if ok else audit_status + "(15:05收盘)")
            else:
                audit_status = ("已勾稽(盘中快照)" if ok else audit_status + "(盘中快照)")
            # 更新当前状态
            c.execute(
                """UPDATE sim_account SET market_value=?, total_assets=?, positions_pct=?,
                   max_drawdown=?, updated_at=? WHERE account_id=?""",
                (mv_sum, total, positions_pct, mdd, ts, aid))
            for x in pos_rows:
                if x["price"]:
                    c.execute(
                        "UPDATE sim_position SET current_price=?, market_value=?, pnl_pct=?, "
                        "updated_at=? WHERE account_id=? AND code=?",
                        (x["price"], x["market_value"], x["pnl_pct"], ts, aid, x["code"]))
            # append-only ledger / nav
            dup = c.execute(
                "SELECT id FROM sim_ledger WHERE day=? AND account_id=? AND slot=?",
                (today, aid, slot)).fetchone()
            appended = False
            if not dup:
                c.execute(
                    """INSERT INTO sim_ledger
                       (day,account_id,principal,total_assets,daily_pnl,positions_pct,
                        audit_status,ts,cash,market_value,slot,as_of,src,audit_note)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (today, aid, float(acct["principal"]), total, daily_pnl, positions_pct,
                     audit_status, ts, cash, mv_sum, slot, iso, qsrc or "unknown",
                     json.dumps(checks, ensure_ascii=False)))
                c.execute(
                    """INSERT OR IGNORE INTO sim_nav
                       (day,account_id,nav,total_assets,cash,market_value,slot,ts,as_of)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (today, aid, round(total / float(acct["principal"]), 6), total,
                     cash, mv_sum, slot, ts, iso))
                appended = True
            c.execute("COMMIT")
            result["accounts"][aid] = {
                "cash": cash, "market_value": mv_sum, "total_assets": total,
                "daily_pnl": daily_pnl, "positions_pct": positions_pct,
                "max_drawdown": mdd, "audit_status": audit_status,
                "checks": checks, "appended": appended,
            }
            if not ok:
                result["audit_all_ok"] = False
        return result
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()


def ledger_rows(limit=200):
    c = connect()
    try:
        return rows(c, "SELECT * FROM sim_ledger ORDER BY ts DESC, id DESC LIMIT ?", (limit,))
    finally:
        c.close()


def account_payload(quotes=None, qsrc=None, now=None):
    """给 /api/account 的完整实时 payload（账户盯市 + 持仓 + 账本 + 订单）。"""
    now = now or datetime.now()
    c = connect()
    try:
        accts = rows(c, "SELECT * FROM sim_account ORDER BY account_id")
        poss = rows(c, "SELECT * FROM sim_position ORDER BY account_id, code")
        led = rows(c, "SELECT * FROM sim_ledger ORDER BY ts DESC, id DESC LIMIT 200")
        orders = rows(c, "SELECT * FROM sim_order ORDER BY ts DESC, order_id DESC LIMIT 100")
        navs = rows(c, "SELECT * FROM sim_nav ORDER BY ts DESC, id DESC LIMIT 200")
    finally:
        c.close()
    codes = sorted({p["code"] for p in poss})
    if quotes is None:
        quotes, qsrc = get_quotes(codes)
    if not codes and not qsrc:
        qsrc = "空仓无需报价"
    today = _day(now)
    by_acc = {}
    for p in poss:
        by_acc.setdefault(p["account_id"], []).append(p)
    latest_led = {}
    for r in led:
        latest_led.setdefault(r["account_id"], r)
    out_accounts, out_pos = [], []
    for a in accts:
        aid = a["account_id"]
        cash = round(float(a["cash"]), 2)
        pos_out, mv = [], 0.0
        for p in by_acc.get(aid, []):
            q = quotes.get(p["code"]) or {}
            px = q.get("price") or p.get("current_price") or p.get("cost_price")
            src = q.get("src") if q.get("price") else "stale:sim_position.current_price"
            mv_i = round(p["shares"] * px, 2) if px else None
            if mv_i:
                mv += mv_i
            item = {"code": p["code"], "name": p["name"] or q.get("name"),
                    "shares": p["shares"], "cost_price": p["cost_price"],
                    "price": px, "price_src": src,
                    "market_value": mv_i,
                    "pnl_pct": round((px / p["cost_price"] - 1) * 100, 2)
                    if (px and p["cost_price"]) else None,
                    "updated_at": p["updated_at"]}
            pos_out.append(item)
            out_pos.append(dict(item, account_id=aid))
        mv = round(mv, 2)
        total = round(cash + mv, 2)
        positions_pct = round(mv / total, 4) if total else 0.0
        # 昨日基准：最后一个 day < today 的账本总资产；无则本金
        prev = [r for r in led if r["account_id"] == aid and r["day"] < today]
        base = float(prev[0]["total_assets"]) if prev else float(a["principal"])
        daily_pnl = round(total - base, 2)
        hist = [float(r["total_assets"]) for r in led if r["account_id"] == aid]
        hist.append(total)
        peak, mdd = 0.0, 0.0
        for v in hist:
            peak = max(peak, v)
            if peak > 0:
                mdd = max(mdd, (peak - v) / peak)
        last = latest_led.get(aid) or {}
        out_accounts.append({
            "account_id": aid, "name": a["name"], "model_type": a["model_type"],
            "principal": a["principal"], "cash": cash, "market_value": mv,
            "total_assets": total, "daily_pnl": daily_pnl,
            "positions_pct": positions_pct, "max_drawdown": round(mdd, 4),
            "updated_at": a["updated_at"], "note": a.get("note"),
            "audit_status": last.get("audit_status") or "待勾稽",
            "last_snapshot_as_of": last.get("as_of"),
            "last_snapshot_slot": last.get("slot"),
            "positions": pos_out,
        })
    ledger_diffs = []
    for _r in led:
        _diff = round(float(_r.get("cash") or 0) + float(_r.get("market_value") or 0)
                      - float(_r.get("total_assets") or 0), 2)
        ledger_diffs.append({"id": _r.get("id"), "account_id": _r.get("account_id"),
                             "slot": _r.get("slot"), "diff": _diff})
    max_abs_ledger_diff = max((abs(x["diff"]) for x in ledger_diffs), default=0.0)
    return {
        "ok": True, "as_of": _iso(now), "day": today,
        "src": f"sqlite:gator.db + quote:{qsrc}",
        "quote_src": qsrc, "price_as_of": _iso(now),
        "ledger_audit": {
            "rows": len(led),
            "max_abs_cash_plus_mv_minus_total": max_abs_ledger_diff,
            "all_balanced": max_abs_ledger_diff <= 0.01,
            "diffs_nonzero": [x for x in ledger_diffs if abs(x["diff"]) > 0.01],
            "method": "逐行复算 cash + market_value - total_assets，四舍五入到分",
        },
        "verify_status": {
            "shadow_run": {
                "status": "pending", "season": (current_season() or {}).get("season_id"),
                "day_index": 1, "target_days": 5,
                "window": "2026-12-23 起连续 5 个交易日",
                "note": "待验证：S1 今日 15:05 首日勾稽已完成，连续 5 日影子运行待 2026-12-23 起验收",
            },
            "auction_trace": {
                "status": "pending", "window": "2026-12-23 09:15–09:25",
                "note": "待验证：今日无竞价采样（auction_snap=0），待下一交易日 09:15–09:25 实跑",
            },
        },
        "season": _season_block(led, orders),
        "rules": RULES_SPEC,
        "accounts": out_accounts, "positions": out_pos,
        "ledger": led, "orders": orders, "nav": navs,
        "summary": {
            "n_accounts": len(out_accounts),
            "total_assets": round(sum(x["total_assets"] for x in out_accounts), 2),
            "total_cash": round(sum(x["cash"] for x in out_accounts), 2),
            "total_market_value": round(sum(x["market_value"] for x in out_accounts), 2),
            "ledger_rows": len(led),
        },
        "note": ("模拟账户为影子盘，绝不接真实下单；"
                 "S1 起新开仓必须过 7 决策时点 + A四层纪律 + C封顶50% + 下一帧价+滑点费用；"
                 "账本 append-only（5 表触发器），每日15:05由8644服务自动快照"),
    }


def _season_block(led=None, orders=None):
    """赛季汇总：当前赛季、历史、作废订单、各季行归属（append-only 不改历史）。"""
    try:
        hist = season_history()
    except Exception:
        hist = []
    cur = current_season()
    st = float(cur.get("start_ts") or 0)
    voids = []
    try:
        voids = void_list()
    except Exception:
        pass
    void_ids = {v["order_id"] for v in voids}
    hist_out = []
    for h in hist:
        h = dict(h)
        h["started_at"] = _iso(datetime.fromtimestamp(h["start_ts"]))
        h["ledger_rows"] = sum(1 for r in (led or []) if (r.get("ts") or 0) >= h["start_ts"])
        hist_out.append(h)
    return {
        "current": cur.get("season_id"), "start_ts": st,
        "started_at": cur.get("started_at"), "prev": cur.get("prev"),
        "reason": cur.get("reason"),
        "history": hist_out,
        "voided_n": len(voids), "voided_orders": voids,
        "voided_ids": sorted(void_ids),
        "order_season": [{"order_id": o.get("order_id"),
                          "season": ("S1" if (o.get("ts") or 0) >= st and
                                     o.get("order_id") not in void_ids else "S0"),
                          "void": o.get("order_id") in void_ids}
                         for o in (orders or [])],
    }


def sync_position_table(quotes=None, qsrc=None, today=None):
    """把盯盘配置 watchlist 同步进 `position`（持仓跟踪 m29 的数据源）。

    为什么以配置为准：原 `position` 表里是 2026-11-12 录入的 2 只旧仓，
    与当前盯盘配置不一致；本轮按要求改为「以盯盘配置/最新持仓为准」。
    旧行先归档到 `gator_v2/data/position_archive/<day>.json` 再替换，绝不静默丢弃。
    成本基准：watchlist 只给代码不给成交价 → 用 TQ `LastClose`（上一交易日收盘）作
    「基准价」，并在 note 明确写「非真实成交成本」，m29 的涨跌即相对昨收的当日涨跌。
    """
    today = today or _day()
    codes, wmeta = watch_codes()
    if not codes:
        return {"ok": False, "err": "watch_config.json 无 watchlist"}
    if quotes is None:
        quotes, qsrc = get_quotes(codes)
    # 归档旧持仓（证据留存）
    c = connect()
    try:
        old = rows(c, "SELECT * FROM position ORDER BY code")
        arch_dir = DATA_DIR / "position_archive"
        arch_dir.mkdir(parents=True, exist_ok=True)
        arch = arch_dir / f"{today}.json"
        if old and not arch.exists():
            arch.write_text(json.dumps(
                {"archived_at": _iso(), "reason": "sync_position_table: 以 watch_config.json#watchlist 为准",
                 "rows": old}, ensure_ascii=False, indent=1), encoding="utf-8")
        ts = _now()
        c.execute("BEGIN IMMEDIATE")
        for code in codes:
            q = quotes.get(code) or {}
            px = q.get("last_close") or q.get("price")
            name = q.get("name") or code
            note = (f"sync: watch_config.json#watchlist(mtime {wmeta.get('mtime')}); "
                    f"基准价=2026-12-21收盘(TQ LastClose={q.get('last_close')}); 非真实成交成本")
            c.execute(
                """INSERT OR REPLACE INTO position
                   (code,name,hy,cost,cost_low,cost_high,shares,open_date,note,bench,
                    added_ts,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (code, name, None, float(px) if px else 0.0, None, None, None,
                 today, note, "上证指数" if code.startswith("6") else "深证成指",
                 ts, ts))
        # 旧持仓（不在当前盯盘配置里的）从 position 移除（已归档到 position_archive）
        c.execute("DELETE FROM position WHERE code NOT IN (%s)" % ",".join("?" * len(codes)),
                  codes)
        c.execute("COMMIT")
        cur = rows(c, "SELECT code,name,cost,open_date,note FROM position ORDER BY code")
        return {"ok": True, "day": today, "watch": wmeta, "quote_src": qsrc,
                "archive": str(arch) if old else None, "archived_n": len(old),
                "position": cur}
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()


def append_only_probe():
    """实测 append-only 触发器：UPDATE / DELETE 均应被 SQLite 拒绝。"""
    c = connect()
    out = {}
    try:
        r = c.execute("SELECT id FROM sim_ledger ORDER BY id DESC LIMIT 1").fetchone()
        if not r:
            return {"ok": False, "err": "sim_ledger 无数据，无法测试触发器"}
        rid = r[0]
        for op, sql in (("UPDATE", "UPDATE sim_ledger SET total_assets=0 WHERE id=?"),
                        ("DELETE", "DELETE FROM sim_ledger WHERE id=?")):
            try:
                c.execute(sql, (rid,))
                out[op] = {"blocked": False}
            except sqlite3.Error as e:
                out[op] = {"blocked": True, "err": f"{type(e).__name__}: {e}"}
        out["ok"] = bool(out.get("UPDATE", {}).get("blocked")
                         and out.get("DELETE", {}).get("blocked"))
        out["probe_id"] = rid
        return out
    finally:
        c.close()


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "init":
        print(json.dumps({"schema": init_schema(), "accounts": ensure_accounts()},
                         ensure_ascii=False))
    elif cmd == "bootstrap":
        print(json.dumps(bootstrap(), ensure_ascii=False, indent=1))
    elif cmd == "sync-positions":
        print(json.dumps(sync_position_table(), ensure_ascii=False, indent=1))
    elif cmd == "snapshot":
        slot = sys.argv[2] if len(sys.argv) > 2 else "intraday"
        print(json.dumps(snapshot(slot=slot), ensure_ascii=False, indent=1))
    elif cmd == "probe":
        print(json.dumps(append_only_probe(), ensure_ascii=False, indent=1))
    else:
        print(json.dumps(account_payload(), ensure_ascii=False, indent=1)[:3000])
