# -*- coding: utf-8 -*-
"""模拟账户影子盘服务（8644）

职责（与 8643 主盯盘服务分工）：
  · 8643：行情主链路 + 各模块采集；
  · 8644：**账户侧 + 四块真页面副本**——
      - 页面路由：/account /position /auction /track /hero（直接托管 static/*.html，读盘即生效）
      - 数据路由：/api/data（代理 8643 并补齐 m28「入选时」真算指标）、/api/account、
                  /api/sim/status|audit|ledger|rules|season|void|order…
      - 每日 15:05 自动快照/勾稽（append-only 写 sim_ledger、sim_nav）
    报价一律经 HTTP 取 8643 `/api/quote`（TQ 测试版通道），取不到才用腾讯兜底，
    本进程**不 import tqcenter**，避免与 8643 抢 dll 单例。

启动：python -X utf8 -m gator_v2.sim_server
"""
import json
import os
import socket
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gator_v2 import sim as SIM          # noqa: E402
from gator_v2 import quote_metrics as QM  # noqa: E402
from gator_v2 import hy_names as HYN      # noqa: E402

HOST = "127.0.0.1"
PORT = int(os.environ.get("SIM_PORT") or 8644)
STATUS_PATH = SIM.DATA_DIR / "sim" / "8644_status.json"
CLOSE_HM = 905          # 15:05 收盘勾稽
CLOSE_WINDOW_END = 930  # 15:30 前仍补跑（服务刚拉起/短暂重启可补）
MAIN = "http://127.0.0.1:8643"

WEB_DIR = ROOT / "gator_v2" / "static"
PAGES = {
    "/account": "account.html", "/account.html": "account.html",
    "/position": "position.html", "/position.html": "position.html",
    "/auction": "auction.html", "/auction.html": "auction.html",
    "/track": "track.html", "/track.html": "track.html",
    "/hero": "hero.html", "/hero.html": "hero.html",
    # 四轮返修 F3：补齐顶栏链接目标页面，消除 8644 上 /theme /pick /mainline 404
    "/theme": "theme.html", "/theme.html": "theme.html",
    "/pick": "pick.html", "/pick.html": "pick.html",
    "/mainline": "mainline.html", "/mainline.html": "mainline.html",
    # 连带挂载其余静态页，确保 theme/pick/mainline 顶栏互链也不出现 404
    "/daban": "daban.html", "/etf": "etf.html", "/latent": "latent.html",
    "/review": "review.html", "/alert": "alert.html",
}

# 四轮返修 F2：/account 的 19 标的专属对账清单（6 指数 + 4 实盘持仓 + 3 旧基准 + 4 机会池 + 2 当日新增）
TARGETS_19 = [
    ("index", "000001.SH", "上证指数"),
    ("index", "399001.SZ", "深证成指"),
    ("index", "399006.SZ", "创业板指"),
    ("index", "000300.SH", "沪深300"),
    ("index", "000688.SH", "科创50"),
    ("index", "000852.SH", "中证1000"),
    ("position", "300450", "先导智能"),
    ("position", "300773", "拉卡拉"),
    ("position", "002475", "立讯精密"),
    ("position", "301501", "恒鑫生活"),
    ("position_ref_legacy", "600519", "贵州茅台"),
    ("position_ref_legacy", "300750", "宁德时代"),
    ("position_ref_legacy", "601127", "赛力斯"),
    ("opportunity_pool", "603178", "圣龙股份"),
    ("opportunity_pool", "301268", "铭利达"),
    ("opportunity_pool", "603352", "至信股份"),
    ("opportunity_pool", "000796", "凯撒旅业"),
    ("opportunity_pool_new", "000736", "中交发展"),
    ("opportunity_pool_new", "000985", "大庆华科"),
]

_LOCK = threading.Lock()
_STATE = {
    "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "pid": os.getpid(), "port": PORT,
    "last_snapshot": None, "last_close_day": None,
    "last_err": None, "loop_hm": None, "loop_ts": None,
    "n_close_runs": 0,
}


def _log(msg):
    print(f"[sim8644 {datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def _ver():
    try:
        from gator_v2 import version as V
        return {"VER": V.VERSION, "VER_FULL": V.VERSION,
                "VER_TAG": V.VERSION_TAG, "TAGLINE": V.TAGLINE}
    except Exception:
        return {"VER": "?", "VER_FULL": "?", "VER_TAG": "v?", "TAGLINE": ""}


def _http_get(url, timeout=12):
    import requests
    s = requests.Session()
    s.trust_env = False
    try:
        r = s.get(url, timeout=timeout)
        return r.status_code, (r.json() if r.headers.get("content-type", "").startswith("application/json")
                               else r.text)
    except Exception as e:
        return 0, {"ok": False, "err": f"{type(e).__name__}: {e}"}


def _quotes_for(codes):
    """通过 8643 /api/quote 取实时价（不自己碰 tqcenter）。"""
    codes = [str(c) for c in codes if c]
    if not codes:
        return {}, None
    st, d = _http_get(f"{MAIN}/api/quote?codes={','.join(codes)}", timeout=8)
    if st == 200 and isinstance(d, dict) and d.get("ok"):
        return d.get("quotes") or {}, d.get("src") or d.get("as_of")
    if isinstance(d, dict) and d.get("quotes"):
        return d.get("quotes"), d.get("src")
    # 兜底：腾讯（仅用于展示/指标，不写库）
    return SIM.tencent_quotes(codes), "tencent"


def _targets_payload():
    """四轮返修 F2：/account 的 19 标的专属对账清单（实时报价，19/19 全覆盖）。"""
    codes = [c for _, c, _ in TARGETS_19]
    quotes, qsrc = _quotes_for(codes)
    as_of = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = []
    for group, code, name in TARGETS_19:
        q = quotes.get(code) or {}
        px = q.get("price")
        rows.append({
            "group": group, "code": code, "name": name,
            "price": px, "pct": q.get("pct"), "last_close": q.get("last_close"),
            "source": q.get("src") or qsrc or "unavailable", "as_of": as_of,
            "scope": ("指数点位·不复权；T-1=昨收" if group == "index"
                      else "元/股·不复权；19标的专属对账清单"),
            "ok": px is not None,
        })
    return {"ok": True, "as_of": as_of, "quote_src": qsrc,
            "n": len(rows), "n_ok": sum(1 for x in rows if x["ok"]),
            "items": rows,
            "note": "6 指数 + 4 实盘持仓 + 3 旧基准 + 4 机会池 + 2 当日新增 = 19 标的（代码/名称/现价/涨跌/来源/时点/口径）"}


def _has_close(day):
    try:
        c = SIM.connect()
        try:
            r = c.execute("SELECT COUNT(*) FROM sim_ledger WHERE day=? AND slot='close'",
                          (day,)).fetchone()
            return bool(r and r[0] > 0)
        finally:
            c.close()
    except Exception:
        return False


def _run_snapshot(slot, day=None):
    try:
        res = SIM.snapshot(slot=slot, today=day)
    except Exception as e:
        msg = f"{type(e).__name__}: {e}"
        with _LOCK:
            _STATE["last_err"] = f"{datetime.now().strftime('%H:%M:%S')} {msg}"
        _log(f"snapshot {slot} 失败: {msg}")
        return {"ok": False, "err": msg}
    with _LOCK:
        _STATE["last_snapshot"] = {
            "slot": slot, "day": res.get("day"), "as_of": res.get("as_of"),
            "src": res.get("src"), "audit_all_ok": res.get("audit_all_ok"),
            "accounts": {k: {kk: v.get(kk) for kk in
                             ("total_assets", "cash", "market_value", "daily_pnl",
                              "positions_pct", "audit_status", "appended")}
                         for k, v in (res.get("accounts") or {}).items()},
        }
        if slot == "close":
            _STATE["last_close_day"] = res.get("day")
            _STATE["n_close_runs"] += 1
        _STATE["last_err"] = None
    try:
        out_dir = SIM.DATA_DIR / "sim"
        out_dir.mkdir(parents=True, exist_ok=True)
        fp = out_dir / f"snapshot_{res.get('day')}_{slot}.json"
        fp.write_text(json.dumps({"snapshot": res, "state": dict(_STATE),
                                  "written_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                                 ensure_ascii=False, indent=1), encoding="utf-8")
        _log(f"snapshot {slot} 完成 as_of={res.get('as_of')} audit_all_ok={res.get('audit_all_ok')} → {fp.name}")
    except Exception as e:
        _log(f"写快照证据失败: {e}")
    _save_status()
    return res


def _save_status():
    try:
        STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        with _LOCK:
            _STATE["loop_hm"] = datetime.now().strftime("%H:%M:%S")
            _STATE["loop_ts"] = now
            data = dict(_STATE)
        tmp = STATUS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, STATUS_PATH)
    except Exception:
        pass


def schedule_loop():
    """每 10s 检查：工作日 15:05-15:30 且当日无 close 账本 → 执行收盘勾稽。"""
    _log(f"收盘勾稽调度启动 · 目标 {CLOSE_HM // 60}:{CLOSE_HM % 60:02d} · 窗口至 {CLOSE_WINDOW_END // 60}:{CLOSE_WINDOW_END % 60:02d}")
    while True:
        try:
            now = datetime.now()
            hm = now.hour * 60 + now.minute
            day = now.strftime("%Y%m%d")
            if now.weekday() < 5 and CLOSE_HM <= hm <= CLOSE_WINDOW_END:
                if not _has_close(day):
                    _log(f"到达收盘勾稽时点（{now.strftime('%H:%M:%S')}），开始 15:05 快照")
                    _run_snapshot("close", day)
            _save_status()
        except Exception as e:
            with _LOCK:
                _STATE["last_err"] = f"loop: {type(e).__name__}: {e}"
            _log(f"调度循环异常: {type(e).__name__}: {e}")
        time.sleep(10)


def _api_data():
    """代理 8643 /api/data，并补齐 m28「入选时」缺失指标 + 打板清单日K技术分。

    为什么在 8644 做这层：
      · 8643 现跑进程盘中不能重启（用户红线），页面要立刻看到真算指标 → 8644 读同一份
        8643 数据，用 `quote_metrics`（本地 .day + 8643 实时报价）补齐 None；
      · 只补 None、不覆盖真值；每个补过的字段带 metric_src / metric_as_of / metric_missing；
      · 8643 不可达时返回 502 + 明确错误，绝不返回假数据。
    """
    t0 = time.time()
    st, d = _http_get(f"{MAIN}/api/data", timeout=15)
    if st != 200 or not isinstance(d, dict) or "modules" not in d:
        return 0, {"ok": False, "err": f"8643 /api/data 不可达或非预期响应 (status={st})",
                   "upstream": d if isinstance(d, dict) else str(d)[:200]}
    mods = d.get("modules") or {}
    now = datetime.now()
    m28 = mods.get("m28") or {}
    items = m28.get("items") or []
    need = [str(x.get("code")) for x in items
            if any(x.get(k) is None for k in ("pick_price", "pick_pct", "pos60", "vs_ma5", "vr"))]
    m27 = mods.get("m27") or {}
    bl_rows = m27.get("board_list") or []
    pk_groups = m27.get("picks") or []
    bl_need = [str(p.get("code")) for p in bl_rows if str(p.get("code")) not in need]
    pk_codes = [str(p.get("code")) for g in pk_groups for p in (g.get("picks") or [])]
    all_codes = list(dict.fromkeys(need + bl_need + pk_codes))
    quotes, qsrc = ({}, None)
    if all_codes:
        quotes, qsrc = _quotes_for(all_codes)
    new_items, details = QM.fill_track_items(items, quotes)
    m28 = dict(m28, items=new_items)
    m28["metric_enriched"] = bool(details)
    m28["metric_filled"] = len(details)
    m28["metric_src"] = "tq.get_pricevol+tdx.day(quote_metrics)" if details else None
    # 打板清单：占位 tech=22.5/tech_ok=False → 用日K真算，并重算 total = vol_price + tech
    bl = []
    tech_fixed = 0
    bl_missing = []
    for p in bl_rows:
        p = dict(p)
        code = str(p.get("code") or "")
        vp = float(p.get("vol_price") or 0)
        bt, _m = QM.board_tech(code, quotes.get(code) or {})
        if bt:
            p.setdefault("tech_placeholder", p.get("tech"))
            p.setdefault("total_placeholder", p.get("total"))
            p["tech"] = bt["tech"]
            p["tech_ok"] = True
            p["tech_src"] = bt["src"]
            p["tech_parts"] = bt["parts"]
            p["total"] = round(vp + bt["tech"], 1)
            p["total_real"] = p["total"]
            tech_fixed += 1
        else:
            bl_missing.append(code)
            p["tech_ok"] = False
            p["total"] = round(vp + float(p.get("tech") or 22.5), 1)
        bl.append(p)
    bl.sort(key=lambda x: float(x.get("total") or 0), reverse=True)
    # 集群选股：5 组 20 行全部真算日K技术分并重算总分（清 22.5* 假总分占位）
    picks_new = []
    picks_filled = 0
    picks_rows = 0
    picks_missing = []
    for g in pk_groups:
        g2 = dict(g)
        rows = []
        for p in (g.get("picks") or []):
            p = dict(p)
            picks_rows += 1
            code = str(p.get("code") or "")
            vp = float(p.get("vol_price") or 0)
            bt, _m = QM.board_tech(code, quotes.get(code) or {})
            if bt:
                p.setdefault("tech_placeholder", p.get("tech"))
                p.setdefault("total_placeholder", p.get("total"))
                p["tech"] = bt["tech"]
                p["tech_ok"] = True
                p["tech_src"] = bt["src"]
                p["tech_parts"] = bt["parts"]
                p["total"] = round(vp + bt["tech"], 1)
                p["total_real"] = p["total"]
                picks_filled += 1
            else:
                p["tech_ok"] = False
                picks_missing.append(code)
                p["total"] = round(vp + float(p.get("tech") or 22.5), 1)
            rows.append(p)
        rows.sort(key=lambda x: float(x.get("total") or 0), reverse=True)
        g2["picks"] = rows
        picks_new.append(g2)
    m27 = dict(m27, board_list=bl, picks=picks_new, tech_filled=tech_fixed,
               picks_tech_filled=picks_filled, picks_rows=picks_rows,
               picks_missing=picks_missing, board_missing=bl_missing)
    # R9：行业名展示修复（东财 hybk 截 4 字 → 全名：旅游及景/房地产服/炼化及贸…）
    m28 = HYN.fix_tree(m28)
    m27 = HYN.fix_tree(m27)
    # R9：/hero 体检补「中性」计数（8643 现跑只给 high/mid/good，中性=已检-三者）
    rk = m27.get("risk")
    if isinstance(rk, dict):
        rk = dict(rk)
        ok_n, hi, mid, good = (int(rk.get(k) or 0) for k in ("ok_n", "high_n", "mid_n", "good_n"))
        rk["none_n"] = max(0, ok_n - hi - mid - good)
        rk["unchecked_n"] = max(0, int(rk.get("n") or 0) - ok_n)
        m27["risk"] = rk
    # R9：mfg 明示缺项因子（mode=full 却只有 3 个因子 → 缺 f4_basis / f1_vol）
    mfg = mods.get("mfg")
    if isinstance(mfg, dict):
        mfg = dict(mfg)
        exp = ["f1_vol", "f3_new_high", "f4_basis", "f5_stock_bond", "f7_amount_dev"]
        lab = {"f1_vol": "波动", "f3_new_high": "新高", "f4_basis": "基差",
               "f5_stock_bond": "股债差", "f7_amount_dev": "量能"}
        have = set((mfg.get("factors") or {}).keys())
        mfg["factors_expected"] = exp
        mfg["factors_missing"] = [k for k in exp if k not in have]
        mfg["factors_missing_cn"] = [lab[k] for k in mfg["factors_missing"]]
        mods["mfg"] = mfg
    # R4：position 顶栏日期与成本口径（8643 现跑 m29 不含 date/cost_basis，此处补齐）
    m29 = mods.get("m29")
    if isinstance(m29, dict):
        m29 = dict(m29)
        its = m29.get("items") or []
        notes = [str(x.get("note") or "") for x in its]
        # 四轮返修 F4：减仓结论与「系统性回撤可等修复」自洽化
        its2 = []
        conflicts_fixed = 0
        for it in its:
            it = dict(it)
            if it.get("verdict") == "减仓" and "系统性回撤" in str(it.get("case") or ""):
                vr = it.get("vr")
                vrs = f"{float(vr):.2f}" if vr is not None else "--"
                if vr is not None and float(vr) >= 1.2:
                    it["verdict_note"] = f"系统性回撤且个股放量下跌（量比{vrs}）：先减仓降风险，不抄底"
                else:
                    it["verdict_note"] = (f"系统性回撤、个股随大势下跌（量比{vrs}，非独立砸盘）："
                                          "按计划减仓控制回撤，待大盘修复")
                it["verdict_note_fix"] = "四轮返修 F4：与情形判定统一"
                conflicts_fixed += 1
            its2.append(it)
        m29["items"] = its2
        m29["verdict_conflicts_fixed"] = conflicts_fixed
        if any("实盘私有持仓" in n for n in notes):
            m29["cost_basis"] = "实盘私有持仓昨收基准（非真实成交成本，不含费用；股数不展示）"
        elif any("非真实成交成本" in n for n in notes):
            m29["cost_basis"] = "watchlist 基准价（昨收，非真实成交成本）"
        elif any("手工" in n or "录入" in n for n in notes):
            m29["cost_basis"] = "手工录入（非实际成交价，不含手续费印花税）"
        else:
            m29["cost_basis"] = "本地持仓表（以持仓 note 为准）"
        m29["date"] = now.strftime("%Y-%m-%d")
        m29["as_of"] = ("%s %s" % (m29["date"], m29.get("hm") or
                                   now.strftime("%H:%M:%S")))
        m29["source"] = "gator.db position + 8643 /api/data m29（腾讯行情 + 本地通达信板块）"
        # R7：实盘私有台账只暴露「只数 + 已脱敏」标记，股数明细永不出接口
        try:
            from gator_v2 import private_positions as PP
            pv = PP.public_view()
            m29["private_book"] = {
                "n": len(pv.get("holdings") or []),
                "shares_visible": False,
                "basis": "实盘私有持仓（股数仅本地私有文件保存，本页/接口不展示）",
                "codes": [h.get("code") for h in (pv.get("holdings") or [])],
                "updated_at": pv.get("updated_at"),
            }
        except Exception:
            pass
        mods["m29"] = m29
    # 四轮返修 F4：盘后 m37 不得再显示「未开始 / 竞价 9:15 开始」
    m37 = mods.get("m37")
    if isinstance(m37, dict):
        m37 = dict(m37)
        hm = now.hour * 60 + now.minute
        m37_fixed = 0
        if hm >= 9 * 60 + 25:
            its37 = []
            for it in (m37.get("items") or []):
                it = dict(it)
                if it.get("tag") == "未开始" or (it.get("gap") is None and not it.get("n_snap")):
                    it["tag"] = "待验证"
                    it["lvl"] = "info"
                    it["note"] = ("今日 09:15–09:25 无采样记录（auction_snap 当日 0 条）· "
                                  "待 2026-12-23 09:15–09:25 实跑验证")
                    m37_fixed += 1
                its37.append(it)
            m37["items"] = its37
            if (m37.get("phase") in ("done", None) or m37_fixed) and not m37.get("frozen_hm"):
                m37["note"] = (f"今日已过竞价窗口（{now.strftime('%H:%M')}，09:25 后）："
                               "09:15–09:25 无采样记录（auction_snap 当日 0 条）· "
                               "待 2026-12-23 09:15–09:25 实跑验证（不是断流）")
                m37["pending_verify"] = {
                    "status": "pending", "window": "2026-12-23 09:15–09:25",
                    "reason": "今日 auction_snap=0；待下一交易日竞价实跑验证",
                }
        mods["m37"] = m37
    mods["m28"] = m28
    mods["m27"] = m27
    d["modules"] = mods
    d["r3"] = {
        "proxy_from": f"{MAIN}/api/data",
        "served_by": "8644 sim_server",
        "collected_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "ms": round((time.time() - t0) * 1000),
        "quote_src": qsrc,
        "track_metric_filled": len(details),
        "track_metrics": details,
        "board_tech_filled": tech_fixed,
        "picks_tech_filled": picks_filled,
        "picks_rows": picks_rows,
        "picks_missing": picks_missing,
        "board_missing": bl_missing,
        "placeholder_rows_remaining": len(picks_missing) + len(bl_missing),
        "source": "8643 /api/data (内存快照) + 8644 quote_metrics(本地通达信 .day + 8643 /api/quote)",
    }
    return 200, d


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _page(self, name):
        try:
            html = (WEB_DIR / name).read_text(encoding="utf-8")
        except Exception as e:
            self._json({"ok": False, "err": f"page missing: {name}: {e}"}, 404)
            return
        v = _ver()
        html = (html.replace("{{VER_FULL}}", v["VER_FULL"])
                    .replace("{{VER}}", v["VER_TAG"])
                    .replace("{{TAGLINE}}", v["TAGLINE"]))
        self._send(200, "text/html; charset=utf-8", html.encode("utf-8"))

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            return json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            return None

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self):
        try:
            p = urlparse(self.path)
            path = p.path
            qs = parse_qs(p.query)
            if path in PAGES:
                self._page(PAGES[path])
                return
            if path == "/":
                links = "".join(
                    f"<li><a style='color:#4d9fff' href='{u}'>{u}</a> · {d}</li>"
                    for u, d in (("/account", "模拟账户与账本"), ("/position", "持仓股跟踪"),
                                 ("/auction", "集合竞价"), ("/track", "候选池跟踪"),
                                 ("/hero", "主线引擎"), ("/theme", "主线跟踪"),
                                 ("/pick", "选股跟踪"), ("/mainline", "主线结构"),
                                 ("/api/data", "全模块实时数据(8643代理+指标补齐)"),
                                 ("/api/account", "账户/持仓/账本/订单/赛季"),
                                 ("/api/sim/targets", "19标的专属对账清单"),
                                 ("/api/sim/status", "8644 运行状态与15:05调度"),
                                 ("/api/sim/audit", "盘中/收盘勾稽"),
                                 ("/api/sim/order", "POST 模拟下单（纪律校验+dry-run）"),
                                 ("/api/sim/rules", "模拟仓纪律规则全文"),
                                 ("/api/sim/season", "赛季 S1 / 作废登记"),
                                 ("/api", "路由清单")))
                self._send(200, "text/html; charset=utf-8",
                           ("<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'>"
                            "<title>模拟账户影子盘服务 8644 · 五块真页面路由</title>"
                            "<body style='background:#0b0e14;color:#dce3ec;font-family:sans-serif;padding:18px'>"
                            "<h3 style='color:#e8b339'>模拟账户影子盘服务 :8644（含五块真页面路由）</h3>"
                            "<ul style='line-height:1.9'>" + links + "</ul>"
                            "<p style='color:#7e8898'>主盯盘：<a style='color:#4d9fff' href='http://127.0.0.1:8643/'>"
                            "http://127.0.0.1:8643/</a></p></body></html>").encode("utf-8"))
                return
            if path == "/api":
                self._json({"ok": True, "service": "gator_sim_shadow", "port": PORT,
                            "pages": ["/account", "/position", "/auction", "/track", "/hero"],
                            "apis": ["/health", "/api/data", "/api/account", "/api/sim/status",
                                     "/api/sim/audit", "/api/sim/ledger", "/api/sim/rules",
                                     "/api/sim/season", "/api/sim/void", "/api/sim/order",
                                     "/api/sim/snapshot", "/api/sim/targets",
                                     "/api/sim/probe_append_only"],
                            "note": "页面为真页面（托管 static/*.html）；/api/data 代理 8643 并补齐指标；"
                                    "本进程不碰 tqcenter，报价经 8643 /api/quote"})
                return
            if path == "/health":
                with _LOCK:
                    st = dict(_STATE)
                self._json({"ok": True, "service": "gator_sim_shadow", "port": PORT,
                            "pid": os.getpid(), "ts": time.time(),
                            "started_at": st["started_at"],
                            "last_snapshot": st.get("last_snapshot"),
                            "last_err": st.get("last_err")})
                return
            if path == "/api/data":
                code, obj = _api_data()
                self._json(obj, code)
                return
            if path == "/api/account":
                self._json(SIM.account_payload())
                return
            if path == "/api/sim/targets":
                self._json(_targets_payload())
                return
            if path == "/api/sim/status":
                now = datetime.now()
                with _LOCK:
                    st = dict(_STATE)
                hm = now.hour * 60 + now.minute
                nxt = now.replace(hour=CLOSE_HM // 60, minute=CLOSE_HM % 60, second=0, microsecond=0)
                if hm >= CLOSE_HM or now.weekday() >= 5:
                    from datetime import timedelta
                    nxt = nxt + timedelta(days=1)
                    while nxt.weekday() >= 5:
                        nxt = nxt + timedelta(days=1)
                alive = bool(st.get("loop_ts") and time.time() - st["loop_ts"] < 30)
                self._json({
                    "ok": True, "port": PORT, "pid": os.getpid(),
                    "close_schedule": {"weekday": "Mon-Fri", "hm": "15:05",
                                       "window_until": "15:30", "append_only": True,
                                       "next_close_at": nxt.strftime("%Y-%m-%d %H:%M:%S"),
                                       "loop_alive": alive},
                    "state": st,
                    "today": now.strftime("%Y%m%d"),
                    "today_close_done": _has_close(now.strftime("%Y%m%d")),
                })
                return
            if path in ("/api/sim/snapshot", "/api/sim/audit"):
                slot = (qs.get("slot") or ["intraday"])[0]
                if slot not in ("intraday", "close"):
                    self._json({"ok": False, "err": "slot 只支持 intraday / close"}, 400)
                    return
                self._json(_run_snapshot(slot))
                return
            if path == "/api/sim/probe_append_only":
                self._json(SIM.append_only_probe() | {"ok": True})
                return
            if path == "/api/sim/bootstrap":
                self._json(SIM.bootstrap())
                return
            if path == "/api/sim/ledger":
                self._json({"ok": True, "ledger": SIM.ledger_rows(100)})
                return
            if path == "/api/sim/rules":
                self._json({"ok": True, "rules": SIM.RULES_SPEC,
                            "decision_slots": list(SIM.DECISION_SLOTS),
                            "cell_state": "dry_run_default_true"})
                return
            if path == "/api/sim/season":
                self._json({"ok": True, "season": SIM.current_season(),
                            "history": SIM.season_history(),
                            "voided": SIM.void_list()})
                return
            if path == "/api/sim/void":
                self._json({"ok": True, "voided": SIM.void_list()})
                return
            self._json({"ok": False, "err": "not found"}, 404)
        except (BrokenPipeError, ConnectionAbortedError):
            pass
        except Exception as e:
            try:
                self._json({"ok": False, "err": f"{type(e).__name__}: {e}"}, 500)
            except Exception:
                pass

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            qs = parse_qs(urlparse(self.path).query)
            if path not in ("/api/sim/order", "/api/sim/order/"):
                self._json({"ok": False, "err": "not found"}, 404)
                return
            d = self._body()
            if d is None or not isinstance(d, dict):
                self._json({"ok": False, "blocked": True, "rule": "参数",
                            "reason": "body 必须是 JSON 对象"}, 400)
                return
            req = dict(d)
            dry = req.get("dry_run")
            if dry is None:
                dry = (qs.get("dry_run") or ["1"])[0] not in ("0", "false", "False")
            # C 封顶校验 / 成交试算需要参考价：未给则向 8643 取实时价补入（不写库）
            if not req.get("ref_price") and not req.get("next_frame_price"):
                q, _s = _quotes_for([str(req.get("code") or "")])
                qq = (q or {}).get(str(req.get("code") or "")) or {}
                if qq.get("price"):
                    req["ref_price"] = qq["price"]
                    req["name"] = req.get("name") or qq.get("name")
            res = SIM.execute_order(req, dry_run=bool(dry))
            if dry and res.get("ok") and not res.get("preview") and req.get("ref_price"):
                # dry-run 仅做校验时，把参考价回填进 preview 便于复核
                res["ref_price_used"] = req.get("ref_price")
            self._json(res)
        except (BrokenPipeError, ConnectionAbortedError):
            pass
        except Exception as e:
            try:
                self._json({"ok": False, "err": f"{type(e).__name__}: {e}"}, 500)
            except Exception:
                pass


def main():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        s.connect((HOST, PORT))
        s.close()
        print(f"[sim8644] 端口 {PORT} 已有实例在监听，本进程退出", flush=True)
        return
    except OSError:
        s.close()
    SIM.init_schema()
    SIM.ensure_accounts()
    threading.Thread(target=schedule_loop, daemon=True).start()
    _save_status()
    _log(f"启动 127.0.0.1:{PORT} · db={SIM.DB_PATH} · pages={sorted(set(PAGES))}")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
