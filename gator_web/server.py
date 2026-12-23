# -*- coding: utf-8 -*-
"""gator_web · 鳄鱼派实时盯盘网页（数据源：通达信TQ实时订阅）
架构：本进程内常驻 tqcenter 连接（TQ客户端需已启动登录）
  - 行情线程：subscribe_hq 推送通知 → get_pricevol/get_market_data 拉实时价
  - 板块线程：TQ 587板块指数 每30s批量拉
  - 池子线程：东财涨停/跌停池 每30s；新浪全市场宽度 每120s
  - HTTP: / 网页 · /api/data 实时JSON · /api/ai AI解读
运行：必须用 tq313 venv：python -m gator_web.server
"""
import json
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = Path(__file__).resolve().parent / "static"
sys_path_tq = r"D:\new_tdx_hd_test\PYPlugins\user"   # v5.9.4 恢复测试版（正式版看盘冲突，见 gator_v2/server.py）

import sys  # noqa: E402
sys.path.insert(0, sys_path_tq)
import pandas as pd  # noqa: E402, F401
from tqcenter import tq  # noqa: E402

# ---- 本地模块（复用盯盘配置与AI客户端） ----
sys.path.insert(0, str(ROOT))
from gator_watch.ai_client import AgnesClient, load_config  # noqa: E402
from gator_watch import free_backend  # noqa: E402

CFG = load_config()
STATE = {"ts": "", "indices": {}, "watchlist": {}, "metrics": {}, "sectors": [],
         "zt_pool": [], "dt_count": None, "alerts": [], "ai": "", "ai_ts": "",
         "etfs": [], "sector_speed": [], "intraday_signals": [], "history": [],
         "prev_snapshot": None}
STATE_LOCK = threading.Lock()
ALERT_RULES = CFG.get("rules", [])

INDEX_CODES = [("999999.SH", "上证指数"), ("399001.SZ", "深证成指"),
               ("399006.SZ", "创业板指"), ("000300.SH", "沪深300"),
               ("000688.SH", "科创50"), ("000852.SH", "中证1000")]
RESONANCE = ["000300.SH", "000852.SH", "399006.SZ"]
WATCH_CODES = CFG.get("watchlist_tq", ["600519.SH", "300750.SZ", "601127.SH"])

# ---- 自建分时（TQ客户端不实时写minline文件，用实时轮询差分自建） ----
MINUTE_DIR = ROOT / "data" / "minutes"
MINUTE_CODES = [c for c, _ in INDEX_CODES]
MINUTE_NAMES = dict(INDEX_CODES)
MINUTE_STATE = {}          # code -> deque[(hhmm, close, cum_amount_yi)]
MINUTE_LAST_CUM = {}       # code -> 上一次累计额（亿），差分用

# ETF 量能监测名单（宽基=护盘观察哨，行业=资金进攻方向）
DEFAULT_ETFS = [
    ("510300.SH", "沪深300ETF", "宽基"), ("510050.SH", "上证50ETF", "宽基"),
    ("159915.SZ", "创业板ETF", "宽基"), ("510500.SH", "中证500ETF", "宽基"),
    ("588000.SH", "科创50ETF", "宽基"), ("512880.SH", "证券ETF", "大金融"),
    ("512070.SH", "证券保险ETF", "大金融"), ("515170.SH", "食品饮料ETF", "消费"),
    ("512480.SH", "半导体ETF", "科技"), ("515790.SH", "光伏ETF", "新能源"),
]
ETF_LIST = [(c, n, t) for c, n, t in CFG.get("etf_watch", DEFAULT_ETFS)]
DEFENSE_SECTORS = ("证券", "保险", "银行", "多元金融", "证券保险")

# ---- 盘中对比引擎的状态 ----
SNAP_HIST = []            # 快照环：{ts, idx_pct{}}，每30s一个，保留120个（1小时）
SECTOR_PCT_HIST = {}      # code -> deque[(ts, pct)]，算5分钟涨速
ETF_VOL_HIST = {}         # code -> deque[(ts, cumvol)]，算区间增量→放量倍数
LAST_AI_AUTO = 0.0
import collections
import requests as _requests


def in_trading_hours(now: datetime = None) -> bool:
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 100 + now.minute
    return (930 <= hm <= 1130) or (1300 <= hm <= 1500)


def pct_of(now, last):
    if not now or not last:
        return 0.0
    return round((float(now) / float(last) - 1) * 100, 2)


def refresh_ticks():
    """实时价：get_pricevol（LastClose/Now/Volume）。"""
    codes = [c for c, _ in INDEX_CODES] + list(WATCH_CODES)
    try:
        pv = tq.get_pricevol(codes) or {}
    except Exception:
        pv = {}
    ticks = {}
    for c in codes:
        d = pv.get(c)
        if not d:
            continue
        try:
            ticks[c] = {"now": float(d["Now"]), "last": float(d["LastClose"]),
                        "pct": pct_of(d["Now"], d["LastClose"]),
                        "volume": float(d.get("Volume", 0) or 0)}
        except (KeyError, ValueError, TypeError):
            continue
    with STATE_LOCK:
        idx, wl = {}, {}
        for c, name in INDEX_CODES:
            if c in ticks:
                idx[name] = ticks[c]
        for c in WATCH_CODES:
            if c in ticks:
                wl[c] = ticks[c]
        STATE["indices"], STATE["watchlist"] = idx, wl
        _recompute_locked()
        STATE["ts"] = datetime.now().strftime("%H:%M:%S")


def _recompute_locked():
    """由实时指数计算共振/成交额等（锁内调用）。"""
    idx = STATE["indices"]
    m = STATE.get("metrics", {})
    trio = [idx.get(n, {}).get("pct") for n in ("沪深300", "中证1000", "创业板指")]
    if all(p is not None for p in trio):
        up = sum(1 for p in trio if p > 0)
        down = sum(1 for p in trio if p < 0)
        m["共振"] = ("多头共振" if up == 3 and max(trio) > 2 else
                     "空头共振" if down == 3 else "偏空" if down >= 2 else
                     "弱多" if up == 3 else "分歧")
        m["三指"] = "/".join(f"{p:+.2f}%" for p in trio)
    STATE["metrics"] = m


def tick_loop():
    """推送通知驱动 + 2s 兜底轮询。"""
    got = threading.Event()

    def cb(data_str):
        got.set()

    try:
        tq.subscribe_hq([c for c, _ in INDEX_CODES] + list(WATCH_CODES), callback=cb)
    except Exception:
        pass
    while True:
        got.wait(timeout=2.0)
        got.clear()
        try:
            refresh_ticks()
        except Exception:
            time.sleep(2)


def sector_loop():
    """TQ板块：每30s 全量587板块最新K线 + 5分钟涨速历史。"""
    while True:
        try:
            codes = tq.get_sector_list() or []
            if codes:
                md = tq.get_market_data(field_list=["Close"], stock_list=codes,
                                        count=2, period="1d", dividend_type="none")
                close = (md or {}).get("Close", {})
                now_ts = time.time()
                out = []
                for c in codes:
                    series = close.get(c)
                    if series is None or len(series) < 2:
                        continue
                    vals = [v for v in series.tolist() if pd.notna(v)]
                    if len(vals) < 2:
                        continue
                    pct = round((vals[-1] / vals[-2] - 1) * 100, 2)
                    out.append({"code": c, "pct": pct})
                    SECTOR_PCT_HIST.setdefault(c, collections.deque(maxlen=12)).append((now_ts, pct))
                names = _sector_names(codes)
                for o in out:
                    o["name"] = names.get(o["code"], o["code"])
                out.sort(key=lambda x: -x["pct"])
                with STATE_LOCK:
                    STATE["sectors"] = out[:120]
                    _update_speed_locked(now_ts)
        except Exception:
            pass
        time.sleep(30)


def _update_speed_locked(now_ts):
    """板块5分钟涨速（锁内）：pct_now - pct_5min_ago。"""
    speeds = []
    for o in STATE["sectors"]:
        h = SECTOR_PCT_HIST.get(o["code"])
        if not h or len(h) < 2:
            continue
        base = None
        for ts, pct in h:
            if now_ts - ts >= 270:
                base = pct
            else:
                break
        if base is None:
            base = h[0][1]
        speeds.append({"code": o["code"], "name": o["name"],
                       "pct": o["pct"], "speed": round(o["pct"] - base, 2)})
    speeds.sort(key=lambda x: -x["speed"])
    STATE["sector_speed"] = speeds
    STATE["speed_ts"] = datetime.now().strftime("%H:%M:%S")


def etf_loop():
    """ETF 量能监测：20s一轮累计量 → 区间增量 → 放量倍数（vs 近10区间中位数）。"""
    for c, _, _ in ETF_LIST:
        ETF_VOL_HIST[c] = collections.deque(maxlen=15)
    while True:
        try:
            codes = [c for c, _, _ in ETF_LIST]
            pv = tq.get_pricevol(codes) or {}
            now_ts = time.time()
            rows = []
            for c, name, tag in ETF_LIST:
                d = pv.get(c)
                if not d:
                    continue
                vol = float(d.get("Volume", 0) or 0)
                hist = ETF_VOL_HIST[c]
                hist.append((now_ts, vol))
                ratio = None
                if len(hist) >= 4:
                    incs = [hist[i][1] - hist[i - 1][1] for i in range(1, len(hist))
                            if hist[i][1] >= hist[i - 1][1]]
                    nz = [x for x in incs[:-1] if x > 0]   # 非零增量作基准（成交量阶跃更新）
                    if len(incs) >= 2 and nz:
                        nz.sort()
                        med = nz[len(nz) // 2]
                        ratio = round(incs[-1] / max(med, 1), 1) if med > 0 else None
                        if ratio is not None and ratio > 50:
                            ratio = None   # 基准异常（开盘初期），不输出
                rows.append({"code": c, "name": name, "tag": tag,
                             "pct": pct_of(d["Now"], d["LastClose"]),
                             "vol_ratio": ratio, "volume": vol})
            with STATE_LOCK:
                STATE["etfs"] = rows
                _detect_intraday_locked()
        except Exception:
            pass
        time.sleep(20)


def _snapshot_locked(now_ts):
    """锁内：落一个对比快照。"""
    idx_pct = {n: v.get("pct") for n, v in STATE["indices"].items()}
    SNAP_HIST.append({"ts": now_ts, "idx": idx_pct,
                      "metrics": dict(STATE["metrics"])})
    if len(SNAP_HIST) > 120:
        SNAP_HIST.pop(0)


def _detect_intraday_locked():
    """盘中异动识别（锁内）：护盘 / ETF放量 / 资金进攻方向 / 情绪边际变化。"""
    now_ts = time.time()
    if not SNAP_HIST or now_ts - SNAP_HIST[-1]["ts"] >= 25:
        _snapshot_locked(now_ts)
    signals = []
    m = STATE["metrics"]
    idx = STATE["indices"]
    sh_pct = idx.get("上证指数", {}).get("pct")

    # 1) 大金融护盘：大盘跌 + 证券/保险/银行板块涨速为正
    if sh_pct is not None and sh_pct < -0.5:
        for s in STATE.get("sector_speed", []):
            if any(k in s["name"] for k in DEFENSE_SECTORS) and s["speed"] > 0.3:
                signals.append(f"🛡️ 护盘迹象：{s['name']} 5分钟拉升{s['speed']:+.2f}%（上证{sh_pct:+.2f}%）")
                break

    # 2) 宽基ETF放量：大盘跌 + 放量倍数≥1.8 → 疑似护盘/承接资金
    wide = [e for e in STATE.get("etfs", []) if e["tag"] == "宽基" and e["vol_ratio"]]
    hot_wide = [e for e in wide if e["vol_ratio"] >= 1.8]
    if hot_wide:
        txt = "、".join(f"{e['name']}x{e['vol_ratio']}" for e in hot_wide[:3])
        signals.append(f"🛡️ 宽基ETF放量：{txt}" + ("（大盘下跌中→疑似护盘/承接）" if (sh_pct or 0) < 0 else ""))

    # 3) 资金进攻方向：5分钟涨速TOP3（排除大金融护盘）+ 行业ETF放量
    atk = [s for s in STATE.get("sector_speed", [])
           if s["speed"] >= 0.5 and not any(k in s["name"] for k in DEFENSE_SECTORS)][:3]
    if atk:
        signals.append("⚔️ 资金进攻方向：" + "、".join(f"{s['name']}(5min{s['speed']:+.2f}%)" for s in atk))
    hot_ind = [e for e in STATE.get("etfs", [])
               if e["tag"] not in ("宽基", "大金融") and e["vol_ratio"] and e["vol_ratio"] >= 2.0]
    if hot_ind:
        signals.append("⚔️ 行业ETF放量：" + "、".join(f"{e['name']}x{e['vol_ratio']}" for e in hot_ind[:3]))

    # 4) 情绪边际变化：对比5分钟前快照
    if len(SNAP_HIST) >= 11:
        old = SNAP_HIST[-11]
        cur = SNAP_HIST[-1]
        for k in ("涨停数", "跌停数", "最高板"):
            a, b = old["metrics"].get(k), cur["metrics"].get(k)
            if a is not None and b is not None and abs(b - a) >= 10:
                direction = "升温" if k == "涨停数" and b > a else "扩散" if k == "跌停数" and b > a else "变化"
                signals.append(f"📈 情绪边际{k}{direction}：{a}→{b}（10分钟）")
    # 指数10分钟变化
    if len(SNAP_HIST) >= 11:
        old, cur = SNAP_HIST[-11], SNAP_HIST[-1]
        for n in ("上证指数", "创业板指"):
            a, b = old["idx"].get(n), cur["idx"].get(n)
            if a is not None and b is not None and abs(b - a) >= 0.4:
                signals.append(f"📉 {n}10分钟变速：{a:+.2f}%→{b:+.2f}%")

    STATE["intraday_signals"] = signals[-12:]

    # 显著异动 → 自动触发AI对比解读（冷却20分钟）
    global LAST_AI_AUTO
    if signals and time.time() - LAST_AI_AUTO > 1200:
        important = any(s.startswith(("🛡️", "📈")) for s in signals)
        if important:
            LAST_AI_AUTO = time.time()
            threading.Thread(target=run_ai, args=("delta",), daemon=True).start()


_NAME_CACHE = {"ts": 0, "map": {}}


def _sector_names(codes):
    if time.time() - _NAME_CACHE["ts"] < 3600 and _NAME_CACHE["map"]:
        return _NAME_CACHE["map"]
    m = {}
    for c in codes:
        try:
            m[c] = (tq.get_stock_info(c) or {}).get("Name", "")
        except Exception:
            m[c] = ""
    _NAME_CACHE.update(ts=time.time(), map=m)
    return m


def pool_loop():
    """东财涨停/跌停池 + 新浪宽度（轮询补位）。"""
    n = 0
    while True:
        try:
            zt = free_backend.limit_up_pool() or []
            dt = free_backend.limit_down_pool()
            metrics_patch = {"涨停数": len(zt), "最高板": max((z["boards"] for z in zt), default=0),
                             "连板家数": sum(1 for z in zt if z["boards"] >= 2)}
            zb = sum(1 for z in zt if z["zhaban"] > 0)
            metrics_patch["炸板率"] = round(zb / len(zt) * 100) if zt else 0
            ind = {}
            for z in zt:
                if z["industry"]:
                    ind[z["industry"]] = ind.get(z["industry"], 0) + 1
            top = sorted(ind.items(), key=lambda kv: -kv[1])[:3]
            metrics_patch["涨停TOP3"] = "、".join(f"{k}{v}家" for k, v in top)
            if dt is not None:
                metrics_patch["跌停数"] = len(dt)
            with STATE_LOCK:
                STATE["zt_pool"] = zt[:50]
                STATE["dt_count"] = len(dt) if dt is not None else None
                STATE["metrics"].update(metrics_patch)
                _check_alerts_locked()
        except Exception:
            pass
        n += 1
        if n % 4 == 0:  # 约2分钟一次宽度
            try:
                from market_review.feeds_free import fetch_breadth_sina
                b = fetch_breadth_sina()
                if b:
                    with STATE_LOCK:
                        STATE["metrics"].update({
                            "涨/跌": f"{b.up}/{b.down}", "涨跌比": f"{(b.ratio or 0):.2f}",
                            "全A成交额": f"{b.amount_yi/1e4:.2f}万亿"})
            except Exception:
                pass
        time.sleep(30)


def _check_alerts_locked():
    """简版预警：写入 STATE['alerts']（锁内）。"""
    m, idx = STATE["metrics"], STATE["indices"]
    alerts = []
    cyb = idx.get("创业板指", {}).get("pct")
    if cyb is not None and cyb <= -2.0:
        alerts.append(f"CRITICAL 创业板指 {cyb:+.2f}%，检查持仓风险")
    lu = m.get("涨停数")
    if lu is not None and lu <= 20:
        alerts.append(f"WARN 涨停仅{lu}家，环境冰点，只记录不动手")
    dtc = m.get("跌停数")
    if dtc is not None and dtc >= 20:
        alerts.append(f"CRITICAL 跌停{dtc}家，亏钱效应扩散，降仓防守")
    if lu is not None and lu >= 60:
        alerts.append(f"INFO 涨停{lu}家，短线温度回升，关注主线")
    if alerts:
        STATE["alerts"] = alerts[-10:]


def run_ai(kind: str) -> str:
    ai = AgnesClient(CFG)
    if not ai.key:
        return "未配置AI key"
    with STATE_LOCK:
        snap = {"time": STATE["ts"], "metrics": STATE["metrics"],
                "indices": {k: v.get("pct") for k, v in STATE["indices"].items()},
                "top_sectors": STATE["sectors"][:8],
                "bottom_sectors": STATE["sectors"][-5:] if STATE["sectors"] else [],
                "etf": [{"name": e["name"], "pct": e["pct"], "vol_ratio": e["vol_ratio"]}
                        for e in STATE.get("etfs", [])],
                "sector_speed": STATE.get("sector_speed", [])[:6],
                "intraday_signals": STATE.get("intraday_signals", [])}
        # 5分钟前快照对比
        prev = None
        if len(SNAP_HIST) >= 11:
            o = SNAP_HIST[-11]
            prev = {"time": datetime.fromtimestamp(o["ts"]).strftime("%H:%M"),
                    "idx": o["idx"], "metrics": o["metrics"]}
    if kind == "delta":
        prompt = (
            f"你是盘中监控AI。以下是【5分钟前快照】与【当前快照】的对比和盘中异动信号，"
            f"请重点分析盘中变化：资金流向、护盘/救市行为（如保险证券逆势拉升、宽基ETF放量）、"
            f"资金进攻方向（板块涨速/行业ETF放量）、情绪拐点（涨停跌停边际变化）。\n"
            f"输出格式：①盘面变化摘要（2-3行，点出变了什么）②资金在做什么（护盘还是进攻还是撤退）"
            f"③预案式操作建议（IF-THEN，1-2条）④风险提示。总长8行以内。\n"
            f"5分钟前快照：{json.dumps(prev, ensure_ascii=False)}\n"
            f"当前快照：{json.dumps(snap, ensure_ascii=False)}")
    else:
        prompt = (
            f"当前盘中快照（{snap['time']}）：{json.dumps(snap, ensure_ascii=False)}。"
            "请按鳄鱼派三层过滤法给盘中快评：环境层定调、板块主线、操作建议（预案式，"
            "各1-2行），并结合盘中异动信号与ETF量能分析资金意图。最后风险提示。")
    text = ai.chat(prompt)
    with STATE_LOCK:
        STATE["ai"] = text
        STATE["ai_ts"] = datetime.now().strftime("%H:%M:%S") + ("（对比解读）" if kind == "delta" else "")
    try:
        AgnesClient.save_ai_report(text, str(ROOT / "ai_reports"))
    except OSError:
        pass
    return text


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, ctype, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            p = WEB_DIR / "index.html"
            self._send(200, "text/html; charset=utf-8", p.read_bytes())
        elif self.path == "/api/data":
            with STATE_LOCK:
                body = json.dumps(STATE, ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        else:
            self._send(404, "text/plain", b"not found")

    def do_POST(self):
        if self.path == "/api/ai":
            length = int(self.headers.get("Content-Length", 0) or 0)
            req = json.loads(self.rfile.read(length) or b"{}")
            kind = req.get("kind", "review")
            text = run_ai(kind)
            self._send(200, "application/json; charset=utf-8",
                       json.dumps({"text": text}, ensure_ascii=False).encode("utf-8"))
        else:
            self._send(404, "text/plain", b"not found")

    def log_message(self, *args):
        pass


def _minute_persist():
    """分时落盘（重启续写）。"""
    try:
        MINUTE_DIR.mkdir(parents=True, exist_ok=True)
        p = MINUTE_DIR / f"{datetime.now():%Y%m%d}.json"
        payload = {}
        for c, dq in MINUTE_STATE.items():
            payload[c] = list(dq)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _minute_load():
    """启动时恢复当日已积累的分时。"""
    p = MINUTE_DIR / f"{datetime.now():%Y%m%d}.json"
    if not p.exists():
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        for c, rows in data.items():
            dq = collections.deque(maxlen=330)
            for r in rows:
                dq.append(tuple(r))
            MINUTE_STATE[c] = dq
            if dq:
                MINUTE_LAST_CUM[c] = dq[-1][2]
    except (OSError, ValueError, IndexError):
        pass


def minute_loop():
    """每60s：拉六大指数当日累计成交额+现价 → 差分得每分钟成交额（资金分时）。"""
    _minute_load()
    while True:
        try:
            if in_trading_hours():
                md = tq.get_market_data(field_list=["Close", "Amount"],
                                        stock_list=MINUTE_CODES, count=1,
                                        period="1d", dividend_type="none")
                close = (md or {}).get("Close", {})
                amount = (md or {}).get("Amount", {})
                now = datetime.now()
                hm = f"{now:%H:%M}"
                changed = False
                for c in MINUTE_CODES:
                    cs, am = close.get(c), amount.get(c)
                    if cs is None or am is None or not len(cs):
                        continue
                    price = float(cs.iloc[-1]) if hasattr(cs, "iloc") else float(list(cs.values())[-1])
                    amt_yi = float(am.iloc[-1]) if hasattr(am, "iloc") else float(list(am.values())[-1])
                    amt_yi = amt_yi / 1e4          # 万元→亿
                    prev = MINUTE_LAST_CUM.get(c)
                    MINUTE_LAST_CUM[c] = amt_yi
                    dq = MINUTE_STATE.setdefault(c, collections.deque(maxlen=330))
                    if dq and dq[-1][0] == hm:
                        continue                    # 同一分钟已记录
                    dq.append([hm, round(price, 2), round(amt_yi, 2)])
                    changed = True
                if changed:
                    with STATE_LOCK:
                        STATE["minutes"] = {
                            c: {"name": MINUTE_NAMES[c], "bars": list(dq)}
                            for c, dq in MINUTE_STATE.items()}
                        STATE["minutes_ts"] = hm
                    _minute_persist()
        except Exception:
            pass
        time.sleep(60)


def watchdog_loop():
    """TQ连接看门狗：交易时段内行情时间戳停更>90s → 重建TQ连接。"""
    while True:
        time.sleep(60)
        try:
            with STATE_LOCK:
                ts = STATE.get("ts", "")
            if in_trading_hours() and ts:
                now = datetime.now()
                last = datetime.strptime(f"{now:%Y-%m-%d} {ts}", "%Y-%m-%d %H:%M:%S")
                if (now - last).total_seconds() > 90:
                    print(f"[watchdog] 行情停更{(now-last).total_seconds():.0f}s，重建TQ连接", flush=True)
                    try:
                        tq.close()
                    except Exception:
                        pass
                    time.sleep(2)
                    tq.initialize(__file__)
        except Exception as e:
            print(f"[watchdog] {type(e).__name__}: {e}", flush=True)


def main():
    tq.initialize(__file__)
    refresh_ticks()
    for fn in (tick_loop, sector_loop, pool_loop, etf_loop, minute_loop, watchdog_loop):
        threading.Thread(target=fn, daemon=True).start()
    port = CFG.get("web", {}).get("port", 8642)
    print(f"鳄鱼派实时盯盘网页: http://127.0.0.1:{port}  (Ctrl+C 退出)", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
