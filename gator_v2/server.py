# -*- coding: utf-8 -*-
"""gator_v2 服务端 · 模块化架构
数据层：TQ 实时（subscribe_hq 推送 + get_pricevol 拉取）→ 腾讯兜底
模块：MODULES 注册表，一个模块一个数据函数 + 一个前端区块。
当前完成：模块1 核心指数条。后续模块按清单逐个加。"""
import collections
import hashlib
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def in_trading_hours(now: datetime = None) -> bool:
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 100 + now.minute
    return (930 <= hm <= 1130) or (1300 <= hm <= 1500)


def _intraday_prog(now: datetime = None) -> float:
    """当日成交量/成交额的时间进度（0~1），用于把盘中「半日数据」折算成全天口径。

    盘中取到的日K「今日量」只走了半天，不折算会让全市场量比中位数≈0.33，
    所有票都被误判成「极度缩量」→ 当日买的 1.2~3 量比条件盘中永远不成立（踩过）。
    9:30 前返回 1.0（最后一根K线其实是昨收的全天量，不能放大）。

    走 `_expected_progress()` 的**实测**日内量能分布曲线（10:00 完成 31.8%、11:30 60.3%、
    14:30 87.4%，非线性：开盘与尾盘重），而不是简单的 分钟数/240——与模块1b 同一口径。
    """
    t = now or datetime.now()
    hm = t.hour * 60 + t.minute
    if hm < 570 or hm > 900:      # 开盘前 / 收盘后
        return 1.0
    return max(0.05, min(1.0, _expected_progress(hm)))

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = Path(__file__).resolve().parent / "static"
sys.path.insert(0, str(ROOT))

from gator_watch.ai_client import load_config  # noqa: E402
from gator_v2.version import VERSION as VER, VERSION_TAG, TAGLINE as VER_TAGLINE  # noqa: E402
from gator_v2 import review as RV             # noqa: E402  市场复盘引擎（纯计算）
from gator_v2 import daban as DB              # noqa: E402  打板专项/断板锚（纯计算）
from gator_v2 import ledger as LED            # noqa: E402  个股级涨停台账
from gator_v2 import alert as AL              # noqa: E402  盘中异动识别（纯计算）
from gator_v2 import board as BD              # noqa: E402  板指体检/炸板结构（纯计算，V4.2）
from gator_v2 import etf as ETF               # noqa: E402  ETF 监测（纯计算，V5.1）
from gator_v2 import theme_groups as _TG       # noqa: E402  主线聚合 主线→方向→板块（纯计算，V5.6.2）
# 形态与支撑压力统一由 board.py 提供：一套函数喂两个层级（大盘指数 + 行业板指），
# 口径天然一致。server 里保留旧名只是为了不动历史调用点，实现只有一份。
from gator_v2.board import detect_kshape as _detect_kshape, kline_levels as _kline_levels  # noqa: E402

# 统一数据层（SQLite/WAL）。导入失败也不能挡住服务启动——
# 数据库只是"历史留痕"，实时路径永远走内存。
try:
    from gator_v2 import store as STORE  # noqa: E402
except Exception as _se:      # pragma: no cover
    STORE = None
    print(f"[store] 不可用（{_se}），历史数据将不落库", flush=True)
try:
    from gator_v2 import sim as SIM     # noqa: E402  模拟账户影子盘（账本/15:05勾稽）
except Exception as _sie:     # pragma: no cover
    SIM = None
    print(f"[sim] 不可用（{_sie}）", flush=True)
from gator_v2 import quote_metrics as QM   # noqa: E402  入选时指标真算（.day+实时价）
from gator_v2 import hy_names as HYN       # noqa: E402  行业名展示全名修复（R9）

CFG = load_config()
PORT = CFG.get("web_v2", {}).get("port", 8643)

# ---------------- 单实例守卫（必须在 import tqcenter 之前） ----------------
# 2026-11-20 教训：tqcenter 的 dll 是**跨进程单例**。第二个进程一 import 就要去抢它，
# 抢不到时**无限等待且不报错**。所以旧版守卫（写在 main() 里、import 之后）永远没机会
# 执行——进程在 import 阶段就已经挂死，端口也没人监听。现场就是：连点两次启动 →
# 两组 python 进程僵住 → 8643 拒连，日志只停在「[hist] 回填」看不出任何异常。
# 修法：端口探针 + 命名互斥量前移到 import tqcenter **之前**，
# 第二个进程在碰 dll 之前就干净退出，不会把第一个也带死。
_MUTEX_HANDLE = None


def _singleton_guard():
    """True = 本进程可以继续；False = 已有实例，调用方直接退出。"""
    global _MUTEX_HANDLE
    import socket as _sk
    p = _sk.socket(_sk.AF_INET, _sk.SOCK_STREAM)
    p.settimeout(0.4)
    try:
        p.connect(("127.0.0.1", PORT))
        p.close()
        print(f"[guard] 端口 {PORT} 已有存活实例，本实例退出（无需重复启动）", flush=True)
        return False
    except OSError:
        p.close()
    try:
        import ctypes as _ct
        _k32 = _ct.WinDLL("kernel32", use_last_error=True)
        _MUTEX_HANDLE = _k32.CreateMutexW(None, False, "gator_v2_single_instance")
        if _ct.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
            print("[guard] 已有实例持有单实例锁，本实例退出。若那个实例卡住（不监听端口），"
                  "先结束它的 python 进程再重新启动", flush=True)
            return False
    except Exception as _e:
        print(f"[guard] 互斥量不可用（{_e}），仅依赖端口探针", flush=True)
    return True


if __name__ == "__main__":
    if not _singleton_guard():
        sys.exit(0)

# ---------------- TQ 数据层 ----------------
TQ_OK = False
tq = None
try:
    # v5.9.4 恢复测试版通道 D:\new_tdx_hd_test（用户指令 2026-11-06 09:29）。
    # 原因实测：主服务连正式版后，m34 批量日K/ETF订阅推送与用户看盘抢同一个
    # TdxW 进程，客户端 CPU ~1.5 核满载，看盘卡死。恢复 v5.9.2 双客户端格局：
    # 服务连测试版（后台），正式版留给用户看盘 + duo/tick 辅进程。
    # _tq_pv 已自适应（有 pricevol 用 pricevol），正式版切换代码保留可复用。
    sys.path.insert(0, r"D:\new_tdx_hd_test\PYPlugins\user")
    import pandas  # noqa: F401
    from tqcenter import tq as _tq
    tq = _tq
    TQ_OK = True
except Exception:
    pass

STATE = {"ts": "", "modules": {}, "sources": {}}
LOCK = threading.Lock()

# ---- 共享 HTTP 会话：trust_env=False 绕系统代理（本机代理会挡腾讯/东财/新浪全部外网源） ----
_HTTP = None
_TQ_LOCK = threading.Lock()   # tqcenter 非线程安全保证：多线程共用 tq 实例必须串行化
# 腾讯行情最近一次失败（必须留痕，见 _tx_track_err）
_TX_ERR = {"msg": None, "ts": 0.0, "n": 0}


def _tx_fail(e):
    """记录腾讯行情请求失败，并把静默失败变成可见的日志。

    为什么非做不可：`_tencent_rich` 原来是 `except Exception: pass`——请求一挂，
    返回空字典，`_track_round` 里 `if not q: continue` 就把整轮跳过去了。
    表现是 **m28 的 hm 每 20s 照跳、但 last/state_ts 停在某一刻不动**，
    看起来像「股价没变」，实际是数据源死了。这次就是这样错了 17 分钟才发现。
    现在失败按 5 分钟一次打日志（同一错误只打一条，避免刷屏）。
    """
    msg = f"{type(e).__name__}: {e}"
    now = time.time()
    _TX_ERR["n"] += 1
    if msg != _TX_ERR["msg"] or now - _TX_ERR["ts"] > 300:
        _TX_ERR.update({"msg": msg, "ts": now})
        print(f"[tx] 腾讯行情失败: {msg}", flush=True)


def _tq_call(fn, *a, **kw):
    """TQ 调用统一入口（互斥锁）。"""
    with _TQ_LOCK:
        return fn(*a, **kw)


def _atomic_write(path, obj, retry=6):
    """原子写 JSON（**必须重试**）。

    Windows 上 `os.replace` 的目标文件正被读方打开时会抛 WinError 5；
    辅进程（tick_engine）每秒都在读 daban_pool.json，不重试就等于整轮丢数据。
    """
    import os
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    for i in range(retry):
        try:
            tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, p)
            return True
        except Exception as e:
            if i == retry - 1:
                print(f"[write] {p.name} 失败: {type(e).__name__} {e}", flush=True)
                return False
            time.sleep(0.05 * (i + 1))
    return False


def _http():
    global _HTTP
    if _HTTP is None:
        import requests
        _HTTP = requests.Session()
        _HTTP.trust_env = False
        _HTTP.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"})
    return _HTTP

# ============ 模块1：核心指数条 ============
M1_INDICES = [("999999.SH", "sh000001", "上证指数"),
              ("399001.SZ", "sz399001", "深证成指"),
              ("399006.SZ", "sz399006", "创业板指"),
              ("000300.SH", "sh000300", "沪深300"),
              ("000688.SH", "sh000688", "科创50"),
              ("000852.SH", "sh000852", "中证1000")]


def _tencent_quotes(codes):
    """腾讯兜底快照。"""
    out = {}
    try:
        r = _http().get("https://qt.gtimg.cn/q=" + ",".join(codes), timeout=8)
        r.encoding = "gbk"
        import re
        for line in r.text.strip().split(";"):
            m = re.search(r"v_(\w+)=\"([^\"]+)\"", line)
            if not m:
                continue
            f = m.group(2).split("~")
            if len(f) < 38:
                continue
            out[m.group(1)] = {"name": f[1], "price": float(f[3]),
                               "pct": float(f[32]), "amount_yi": float(f[37] or 0) / 1e4}
    except Exception:
        pass
    return out


def _tencent_rich(codes):
    """腾讯富字段快照：跟踪模块专用，比 `_tencent_quotes` 多给盘中判定要用的字段。

    多返回：last_close 昨收 / open 今开 / high 最高 / low 最低 / amount 成交额(元) /
            turnover 换手率% / float_yi 流通市值(亿) / vr 量比 / limit_up 涨停价。
    VWAP（均价线）由 amount/(成交量*100) 现算，不依赖接口字段。
    """
    out = {}
    if not codes:
        return out
    for i in range(0, len(codes), 60):
        chunk = codes[i:i + 60]
        try:
            r = _http().get("https://qt.gtimg.cn/q=" + ",".join(chunk), timeout=8)
            r.encoding = "gbk"
            import re
            for line in r.text.strip().split(";"):
                m = re.search(r"v_(\w+)=\"([^\"]+)\"", line)
                if not m:
                    continue
                f = m.group(2).split("~")
                if len(f) < 38:
                    continue
                num = lambda j: float(f[j]) if len(f) > j and f[j] not in ("", "-") else None
                price = num(3)
                amt_wan = num(37) or 0.0
                vol_hand = num(36) or 0.0
                vwap = None
                if vol_hand and amt_wan and price:
                    # amount 单位万元；vol 单位手(100股) → VWAP = 元/股
                    vwap = round(amt_wan * 1e4 / (vol_hand * 100), 3)
                    if vwap < price * 0.5 or vwap > price * 1.5:
                        vwap = None          # 异常值丢弃（除权/数据错）
                out[m.group(1)] = {
                    "name": f[1], "price": price, "last_close": num(4),
                    "open": num(5), "high": num(33), "low": num(34),
                    "pct": num(32), "amount": amt_wan * 1e4, "amount_yi": amt_wan / 1e4,
                    "turnover": num(38), "float_yi": num(44), "vr": num(49),
                    "limit_up": num(47), "vwap": vwap,
                }
                if out:
                    _TX_ERR["msg"] = None      # 恢复即清错误，下次失败立刻能打出来
        except Exception as e:
            _tx_fail(e)
    return out


def _sim_name_map(codes):
    """从本地库补名称（不额外打外网），供 /api/quote 展示。"""
    out = {}
    try:
        if SIM is not None:
            c = SIM.connect()
            try:
                for tb in ("sim_position", "position"):
                    for r in c.execute(f"SELECT code,name FROM {tb} WHERE code IN (%s)"
                                       % ",".join("?" * len(codes)), list(codes)).fetchall():
                        if r["name"]:
                            out.setdefault(str(r["code"]), r["name"])
            finally:
                c.close()
    except Exception:
        pass
    return out


def _quote_snapshot(codes6):
    """实时报价统一出口（TQ get_pricevol 主源 → 腾讯补缺）。

    给 8644 模拟账户服务与对账脚本用；`as_of` 是**取数时刻**，
    `src` 逐票标注来源，缺价票不返回（调用方据此判「未勾稽:缺价」）。
    支持显式交易所后缀（如 `000001.SH`=上证指数，与 `000001`=平安银行区分）。
    """
    codes = []       # 展示 key
    tqc_of = {}      # key -> TQ 代码
    for raw in (codes6 or []):
        s = str(raw).strip().lower()
        if len(s) == 9 and s[6] == "." and s[:6].isdigit() and s[7:] in ("sh", "sz", "bj"):
            key = s[:6] + "." + s[7:].upper()
            tqc = key
        else:
            c6 = s.split(".")[0]
            for pre in ("sh", "sz", "bj"):
                if c6.startswith(pre):
                    c6 = c6[2:]
            if not (len(c6) == 6 and c6.isdigit()):
                continue
            key = c6
            tqc = _tqc(c6)
        if key not in codes:
            codes.append(key)
            tqc_of[key] = tqc
    ts = time.time()
    iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    out, errs, tq_used = {}, [], False
    if TQ_OK and codes:
        try:
            pv = _tq_pv([tqc_of[c] for c in codes]) or {}
            for c in codes:
                v = pv.get(tqc_of[c]) or {}
                if not isinstance(v, dict):
                    continue
                px, lc = _num(v.get("Now")), _num(v.get("LastClose"))
                if not px or px <= 0:
                    continue
                out[c] = {"code": c, "price": round(px, 3),
                          "last_close": round(lc, 3) if lc else None,
                          "pct": round((px - lc) / lc * 100, 2) if lc else None,
                          "volume": _num(v.get("Volume")),
                          "src": "tq.get_pricevol"}
                tq_used = True
        except Exception as e:
            errs.append(f"tq: {type(e).__name__}: {e}")
    missing = [c for c in codes if c not in out]
    if missing:
        tmap = {}
        for c in missing:
            c6 = c.split(".")[0]
            if "." in c:
                tmap[("sh" if c.endswith("SH") else "sz") + c[:6]] = c
            else:
                tx = _tx_code(c6)
                if tx:
                    tmap[tx] = c
        if tmap:
            try:
                tx = _tencent_rich(list(tmap.keys()))
                for t, q in tx.items():
                    c = tmap.get(t)
                    if c and q.get("price"):
                        out[c] = {"code": c, "price": q["price"],
                                  "last_close": q.get("last_close"), "pct": q.get("pct"),
                                  "volume": None, "src": "tencent"}
            except Exception as e:
                errs.append(f"tencent: {type(e).__name__}: {e}")
    names = _sim_name_map([c for c in codes if "." not in c])
    for c in codes:
        if c in out:
            out[c]["name"] = names.get(c)
    srcs = sorted({q["src"] for q in out.values()})
    return {"ok": bool(out), "ts": ts, "as_of": iso, "tq_ok": TQ_OK,
            "src": "+".join(srcs) if srcs else None,
            "err": "; ".join(errs) or _TX_ERR["msg"],
            "missing": [c for c in codes if c not in out], "quotes": out}


def _num(x):
    """宽松转 float，NaN/空/None 一律 None（pandas 的 NaN 会污染后续 round）。"""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if v != v else v


def _prog_frac():
    """已完成的量能占比 0~1，量比折算用（走实测日内分布曲线，不是 分钟数/240）。

    盘中量比必须折算：10:30 只走了一部分成交，直接拿今日量比昨日全天
    会被判成「缩量」，跟踪判定全错（TICK 侧踩过同一个坑）。
    但**也不能用线性时间**：10:00 线性只有 0.125，实测已完成 0.318（差 2.5 倍），
    会把「缩量 0.77 倍」算成「爆量 2.55 倍」（2026-10-27 实测踩到）。
    """
    n = datetime.now()
    m = n.hour * 60 + n.minute + n.second / 60.0
    if m < 570:
        return 0.05
    if m > 900:
        return 1.0
    return max(0.05, min(1.0, _expected_progress(int(m))))


def _kline_norm_code(c):
    """6 位代码 → TQ 格式。北交不支持返回 None。"""
    c = str(c or "").strip().upper()
    if c.endswith((".SH", ".SZ", ".BJ")):
        return None if c.endswith(".BJ") else c
    if len(c) != 6 or not c.isdigit():
        return None
    if c[0] in "48":
        return None                    # 北交：日K链路未验证，宁可拒绝不猜
    return c + (".SH" if c[0] in "69" else ".SZ")


_TICK_ARCH_DIR = ROOT / "gator_v2" / "data" / "tick_archive"
_TICK_ANA_DIR = ROOT / "gator_v2" / "data" / "tick_analysis"


def _api_tick_archive(raw_path: str):
    """/api/tick_archive?code=002703&day=YYYYMMDD&kind=tick|ana —— TICK 复盘存档。

    tick_engine 把**每一轮采样**按日追加到 JSONL（见 tick_engine._arch_sample），
    tick_feed.json 只留 240 点（12 分钟），盘中想回看「10:05 那波急拉怎么成交的」
    只有这份存档里有。kind=ana 是每分钟的判定快照（tag/note/背离），复盘不用重算。
    """
    from urllib.parse import parse_qs, urlparse
    q = parse_qs(urlparse(raw_path).query)
    code = (q.get("code") or [""])[0].strip()
    day = (q.get("day") or [""])[0].strip() or _dstr()
    kind = (q.get("kind") or ["tick"])[0]
    if not (day.isdigit() and len(day) == 8):
        return {"ok": False, "err": "day 需为 YYYYMMDD"}
    d = _TICK_ANA_DIR if kind == "ana" else _TICK_ARCH_DIR
    try:
        days = sorted(f.stem for f in d.glob("*.jsonl"))[-30:]
    except Exception:
        days = []
    p = d / f"{day}.jsonl"
    if not p.exists():
        return {"ok": True, "day": day, "kind": kind, "code": code or None,
                "n": 0, "codes": {}, "days": days, "rows": [],
                "note": "该日无存档（引擎未运行或已过期清理）"}
    rows, codes = [], {}
    try:
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                c = r.get("c")
                codes[c] = codes.get(c, 0) + 1
                if code and c != code:
                    continue
                rows.append(r)
    except Exception as e:
        return {"ok": False, "err": f"{type(e).__name__}: {e}"}
    cut = len(rows) > 6000
    return {"ok": True, "day": day, "kind": kind, "code": code or None,
            "n": len(rows), "codes": codes, "days": days,
            "rows": rows[-6000:], "truncated": cut}


def _api_kline(raw_path: str):
    """/api/kline?code=000678&n=120 —— 复盘 K 线数据（TQ 日K + 后端算 MA + 台账信号）。

    三条铁律的落点：
    - 指标**留在后端**（前端只渲染，避免「页面数字」与「payload」两个真相源）；
    - **盘前占位K剔除**（非 live 时段 TQ 给的「今天」那根值=昨收，剔除，见 v5.9.1）；
    - 信号 markPoint 只认 pick_signal_log 台账（数据里有的才画，宁缺不猜）。
    """
    from urllib.parse import parse_qs, urlparse
    q = parse_qs(urlparse(raw_path).query)
    n = min(max(int((q.get("n") or ["120"])[0] or 120), 30), 300)
    tqc = _kline_norm_code((q.get("code") or [""])[0])
    if not tqc:
        return {"ok": False, "err": "code 参数需为沪深 6 位代码"}
    code6 = tqc[:6]
    try:
        md = _tq_call(tq.get_market_data,
                      field_list=["Open", "High", "Low", "Close", "Volume", "Amount"],
                      stock_list=[tqc], count=n + 30, period="1d",
                      dividend_type="none")
    except Exception as e:
        return {"ok": False, "err": f"TQ 日K失败: {type(e).__name__}: {e}"[:200]}
    s = (md or {}).get("Close", {}).get(tqc)
    if s is None or len(s) == 0:
        return {"ok": False, "err": f"TQ 无该票日K（{tqc}）"}
    dates = [str(x)[:10] for x in s.index]

    def col(field):
        ser = (md or {}).get(field, {}).get(tqc)
        if ser is None:
            return [None] * len(dates)
        return list(ser.tolist() if hasattr(ser, "tolist") else ser)

    o, h, l, c = col("Open"), col("High"), col("Low"), col("Close")
    v_, a_ = col("Volume"), col("Amount")
    sess = _session_info()
    bars = []
    for i in range(len(dates)):
        if o[i] is None or o[i] != o[i] or not o[i]:
            continue
        vv = v_[i] if (v_[i] == v_[i] and v_[i]) else None
        aa = a_[i] if (a_[i] == a_[i] and a_[i]) else None
        bars.append({"d": dates[i],
                     "o": round(float(o[i]), 2), "h": round(float(h[i]), 2),
                     "l": round(float(l[i]), 2), "c": round(float(c[i]), 2),
                     "v": round(float(vv) / 100.0) if vv else None,       # 股→手
                     "amt_yi": round(float(aa) / 1e4, 3) if aa else None})  # 万元→亿元
    # 盘前占位K：非 live 时段「今天」那根值=昨收，剔除（v5.9.1 铁律）
    if not sess.get("live") and bars and bars[-1]["d"] == datetime.now().strftime("%Y-%m-%d"):
        bars = bars[:-1]
    bars = bars[-n:]
    closes = [b["c"] for b in bars]

    def ma(k):
        return [None] * (k - 1) + [round(sum(closes[i - k + 1:i + 1]) / k, 3)
                                   for i in range(k - 1, len(closes))]

    signals = []
    try:
        log = json.loads((DATA_DIR / "pick_signal_log.json").read_text("utf-8"))
        for day, boards in (log or {}).items():
            if day == "live" or not isinstance(boards, list):
                continue
            for b in boards or []:
                for p in (b.get("picks") or []):
                    if str(p.get("code", ""))[:6] == code6:
                        signals.append({"d": day, "px": p.get("px"),
                                        "name": p.get("name"),
                                        "board": b.get("name"), "main": b.get("main")})
    except Exception:
        pass
    name = (_SWEEP.get("snap") or {}).get(code6, {}).get("name")
    if not name and signals:
        name = signals[-1].get("name")
    return {"ok": True, "code": tqc, "name": name, "n": len(bars),
            "bars": bars, "ma5": ma(5), "ma10": ma(10), "ma20": ma(20),
            "signals": signals, "session": sess,
            "gen": datetime.now().strftime("%H:%M:%S")}


def _tq_pv(codes):
    """实时批量快照的自适应入口（v5.9.4）。

    有 get_pricevol（测试版）直接批量用——**主服务已恢复测试版通道**
    （2026-11-06 09:29 用户指令：正式版客户端要留给用户看盘，服务和看盘
    抢同一个客户端进程会把 TdxW 压到 ~1.5 核满载，实测无法忍受）。
    正式版（无 get_pricevol）走 get_market_snapshot 逐只 fallback，字段名
    与 pricevol 同族，下游 m1/etf.norm_pv 零改动。

    正式版 snapshot 行为差异（留档）：盘前返回 null（pricevol 盘前给昨收）。
    """
    if hasattr(tq, "get_pricevol"):
        return _tq_call(tq.get_pricevol, list(codes)) or {}
    out = {}
    for c in codes:
        try:
            r = _tq_call(tq.get_market_snapshot, c)
            d = (r or {}).get("data") if isinstance(r, dict) else None
            if isinstance(d, dict) and d:
                out[c] = d
        except Exception:
            continue          # 单票失败不拖垮整批（与 pricevol 批量语义对齐）
    return out


def _tq_rich(codes6, days=6):
    """TQ 富字段快照（**行情主源**）。返回结构对齐 `_tencent_rich`。

    为什么 TQ 当主源而不是腾讯：本地 TQ 走客户端 dll，链路稳定；腾讯是外网 HTTP，
    一挂就 `except` 吞掉、返回空字典，`_track_round` 里 `if not q: continue` 把整轮
    跳过——表现为「m28 的 hm 照跳、但股价和判定停在几分钟前」，看起来像股价没动。
    所以：核心字段（价/涨幅/开高低/量额/均价/量比）由 TQ 给，腾讯只在 TQ 没有的
    字段上补缺（换手率/涨停价/流通市值/真实量比）。

    口径（与 tick_engine 一致）：Volume 单位手、Amount 单位万元；
    vwap = Amount*1e4 / (Volume*100) 元/股。
    """
    out = {}
    if not TQ_OK or not codes6:
        return out
    tqc = {}
    for c in codes6:
        tqc[_tqc(c)] = str(c).split(".")[0]
    try:
        md = _tq_call(tq.get_market_data,
                      field_list=["Open", "High", "Low", "Close", "Volume", "Amount"],
                      stock_list=list(tqc), count=days, period="1d",
                      dividend_type="none") or {}
    except Exception as e:
        _tx_fail(e)
        return out

    def _df(name):
        d = md.get(name)
        return d if d is not None and not getattr(d, "empty", True) else None

    close = _df("Close")
    if close is None:
        return out
    vol_df, amt_df = _df("Volume"), _df("Amount")
    hi_df, lo_df, op_df = _df("High"), _df("Low"), _df("Open")
    prog = _prog_frac()
    for tc, c6 in tqc.items():
        if tc not in close.columns:
            continue

        def _col(df):
            if df is None or tc not in df.columns:
                return []
            return [v for v in (_num(x) for x in df[tc].values) if v is not None]

        cl = _col(close)
        if not cl:
            continue
        price = cl[-1]
        last_close = cl[-2] if len(cl) >= 2 else None
        vol, amt = _col(vol_df), _col(amt_df)
        hi, lo, op = _col(hi_df), _col(lo_df), _col(op_df)
        vol_t = vol[-1] if vol else None
        amt_t = amt[-1] if amt else None
        # 均价：**单位自适应**。get_market_data 的 Volume 是「股」（实测：
        # 五粮液 22.47亿 / 2972万股 ≈ 75.6 元），而 get_market_snapshot 给的是「手」。
        # 两个接口口径不一致，写死任何一个都会算出 100 倍偏差再被异常值校验吞成 None
        # （均价 None → 「站上均价」判定直接失效）。用价格区间反推最稳：
        vwap = None
        if vol_t and amt_t:
            amt_yuan = amt_t * 1e4                  # Amount 单位万元
            for div in (1.0, 100.0):                # 先按股，再按手
                v = amt_yuan / (vol_t * div)
                if price and price * 0.5 <= v <= price * 1.5:
                    vwap = round(v, 3)
                    break
        vr = None
        if vol_t and len(vol) >= 3:
            base = vol[-6:-1]
            avg = sum(base) / len(base)
            if avg > 0:
                vr = round(vol_t / (avg * prog), 2)
        out[c6] = {
            "name": None, "price": price, "last_close": last_close,
            "open": op[-1] if op else None,
            "high": hi[-1] if hi else None,
            "low": lo[-1] if lo else None,
            "pct": round((price / last_close - 1) * 100, 2) if last_close else None,
            "amount": (amt_t * 1e4) if amt_t is not None else None,
            "amount_yi": round(amt_t / 1e4, 2) if amt_t is not None else None,
            "turnover": None, "float_yi": None,
            "vr": vr, "limit_up": None, "vwap": vwap, "src": "tq",
            # 5 日线：断板锚要判"破 MA5 且收绿"，主服务不 import prod_worker，就地算
            "ma5": round(sum(cl[-5:]) / 5, 3) if len(cl) >= 5 else None,
            "ma10": round(sum(cl[-10:]) / 10, 3) if len(cl) >= 10 else None,
        }
    return out


_SER_C = {}          # code6 -> (ts, ser) 日K序列缓存（位置体检/回调共用）


def _tq_series(codes6, days=45, ttl=300):
    """取多只票的日K**序列**（首板30日跟踪/回调判定/位置体检要用，`_tq_rich` 只给末值）。

    返回 {code6: {"d": [YYYYMMDD...], "o": [], "h": [], "l": [], "c": [], "a": []}}
    —— 数组等长、按日期升序。Amount 已从万元换成元。

    **必须按代码缓存**：位置体检的缓存键含代码集合，而首板池每分钟都在变，
    集合一变整批就要重拉——199 只 × 130 天一次好几秒，盘中 m32 一轮被拖到 40s+，
    接口时间戳明显滞后。按 code 缓存后每轮只补拉新进来的那几只。
    """
    out = {}
    if not TQ_OK or not codes6:
        return out
    codes6 = [str(c) for c in codes6]
    now = time.time()
    todo = []
    for c in codes6:
        hit = _SER_C.get(c)
        if hit and now - hit[0] < ttl and len(hit[1].get("c") or []) >= 20:
            out[c] = hit[1]
        else:
            todo.append(c)
    if not todo:
        return out
    tqc = {_tqc(c): c for c in todo}
    try:
        md = _tq_call(tq.get_market_data,
                      field_list=["Open", "High", "Low", "Close", "Amount"],
                      stock_list=list(tqc), count=days, period="1d",
                      dividend_type="none") or {}
    except Exception as e:
        _tx_fail(e)
        return out

    def _df(name):
        d = md.get(name)
        return d if d is not None and not getattr(d, "empty", True) else None

    close = _df("Close")
    if close is None:
        return out
    dfs = {k: _df(k) for k in ("Open", "High", "Low", "Amount")}
    idx = list(close.index)
    for tc, c6 in tqc.items():
        if tc not in close.columns:
            continue
        ser = {"d": [], "o": [], "h": [], "l": [], "c": [], "a": []}
        for i in idx:
            v = _num(close.at[i, tc])
            if v is None:
                continue
            ser["d"].append(str(i)[:10].replace("-", ""))
            ser["c"].append(v)
            for key, col in (("o", "Open"), ("h", "High"), ("l", "Low"), ("a", "Amount")):
                df = dfs[col]
                x = _num(df.at[i, tc]) if (df is not None and tc in df.columns) else None
                ser[key].append((x * 1e4) if (key == "a" and x is not None) else x)
        if ser["c"]:
            out[c6] = ser
            _SER_C[c6] = (now, ser)
    if len(_SER_C) > 2200:            # 跑一天会攒几千只，超量时清过期
        for k in [k for k, v in _SER_C.items() if now - v[0] > ttl * 2]:
            _SER_C.pop(k, None)
    return out


# 注意：`m1_update` 只允许有一个定义。2026-11-18 之前这里躺着一份 v5.9.3 的
# 旧版（只填 now/pct/last_close，没有 pre/hist/speed5），被后面 796 行的同名函数
# 静默覆盖——改旧版永远不生效，排查时白找半天。与 `tickBlock` 撞名同一个坑：
# **加函数前先 grep 同名，改函数前先确认哪个定义是活的**。
_m1_event = threading.Event()

# 涨速历史 / 辅助数据
PRICE_HIST = {}    # tqcode -> deque[(ts, price)]  约20分钟
AUX = {}           # tqcode -> {high, low, amount_yi, amount_yest}
MA_INFO = {}       # tqcode -> {ma5, ma20, ma60, dist20, slope20, verdict}
WHOLE_A = {"today": None, "yesterday": None, "ratio": None, "grade": None,
           "forecast": None, "yesterday_total": None,
           # 量能数据的「数据日期」与「是否盘前空档」：
           # as_of=数据所属交易日（YYYYMMDD）；bar_stale=True 表示今日根尚未就位
           # （盘前 / 数据源没刷新），此时 today/ratio/grade/forecast 一律 None，
           # 前端必须显示「盘前未开盘 · 数据截至 as_of」而不是上一交易日全天额。
           "as_of": None, "bar_stale": True,
           # 6 大指数日内形态（V4.2）：{指数名: {shape, note, pct, gap, amp, pos}}
           # 为什么不是只给上证：当下 A 股的主要矛盾是**风格分化**，中证1000 与沪深300
           # 经常反向。只看上证会得出「市场在涨」，而实际涨的是小盘、权重在跌，
           # 主线判断会跟着错（用户原话：「深证 创业 沪深300 科创50 中证1000这些都需要」）。
           "shapes": {}, "style": None}

# 量能评级阈值（今日累计/昨日同时段预期）：可按需调整
VOL_GRADES = [(0.85, "缩量", "#4d9fff"), (1.10, "平量", "#9aa4b2"),
              (1.35, "温和放量", "#e8b339"), (1.70, "放量", "#ff9f43"),
              (99.0, "爆量", "#ff4d4f")]

# 日内量能分布曲线：时间(hhmm) → 当日成交额已完成占比。
#
# **实测标定（2026-10-27）**：取 880001 全A指数 1 分钟成交额，10 个完整交易日的中位数累计占比：
#   9:35 10.9% · 9:45 21.2% · 10:00 31.8% · 10:30 45.7% · 11:00 53.9% · 11:30 60.3%
#   13:30 70.6% · 14:00 77.9% · 14:30 87.4% · 14:50 94.5% · 15:00 100%
# 旧曲线（600→0.09 / 690→0.43 / 840→0.68）整体严重偏低：10:00 实际已完成 31.8%，旧值只认 9%。
# 后果是预估成交额被放大 3.5 倍 —— 10-27 9:48 当日真实累计 3160 亿被估成 4.1 万亿、
# 量比算成「爆量 2.55 倍」（实际是缩量 0.77 倍），**方向完全反了**。
# 这条曲线同时喂 m1b 量比/预估、m2 量能项、m27/m28 量比折算、m31 板块量能——改一次全链路生效。
_CURVE = [(0, 0.0), (531, 0.01), (570, 0.03), (575, 0.109), (580, 0.167),
          (585, 0.212), (590, 0.255), (600, 0.318), (615, 0.395), (630, 0.457),
          (660, 0.539), (690, 0.603), (780, 0.603), (810, 0.706), (840, 0.779),
          (870, 0.874), (890, 0.945), (900, 1.0)]


def _expected_progress(now=None):
    """当前时间对应的昨日量能预期完成占比。now=hhmm 整数。"""
    now = now or (datetime.now().hour * 60 + datetime.now().minute)
    if 690 < now < 780:      # 午休 11:30-13:00：成交停止，进度冻结在上午收盘值
        now = 690
    pts = _CURVE
    if now <= pts[0][0]:
        return pts[0][1]
    if now >= pts[-1][0]:
        return pts[-1][1]
    for i in range(1, len(pts)):
        if now <= pts[i][0]:
            t0, v0 = pts[i - 1]
            t1, v1 = pts[i]
            return v0 + (v1 - v0) * (now - t0) / (t1 - t0)
    return 1.0


def _vol_grade(r):
    if r is None:
        return None, None
    for th, name, color in VOL_GRADES:
        if r < th:
            return name, color
    return VOL_GRADES[-1][1], VOL_GRADES[-1][2]


def _record_price(pv):
    """记录价格历史（算5分钟涨速）并生成模块1数据。"""
    now_ts = time.time()
    rows = {}
    for tqc, txcode, name in M1_INDICES:
        d = pv.get(tqc)
        if not d:
            continue
        now, last = float(d["Now"]), float(d["LastClose"])
        # 今日未开盘时 TQ 会把 Now 清成 0（实测 2026-11-02 08:50 前后由「昨收」变 0.000）。
        # 0 元不是价格：拿它算涨幅会得到 −100%，前端显示 0.00。盘前用昨收占位并标 pre，
        # 盘中若 still 0 就说明这只票真的没成交（停牌），一样标 pre 但不参与涨速。
        pre = False
        if now <= 0:
            if last <= 0:
                continue
            now, pre = last, True
        # 盘前还必须用**时间判据**补一刀（2026-11-18）：客户端日切后 Now 不再是 0，
        # 而是「昨收附近的占位价」——实测 09:00 上证 Now=3584.55 / LastClose=3584.57，
        # 于是 `now > 0` 把上面的分支绕过去，pct 算出 −0.0%，前端就把「平盘」
        # 当今日涨跌印在「数据为 11-17 收盘」的卡片上（真实是 −0.50%）。
        # 铁律：时点用时间判据，`now == last` 不是时点；价格差 0.02 就能翻转结论。
        # 9:15 起进入竞价，Now 变成虚拟撮合价，必须放开让它算竞价涨跌。
        if now > 0 and not pre:
            _hm = datetime.now()
            if _hm.hour * 60 + _hm.minute < 555:
                now, pre = last, True
        hist = PRICE_HIST.setdefault(tqc, collections.deque(maxlen=400))
        hist.append((now_ts, now))
        # 5分钟涨速：找最接近5分钟前的价（未开盘/停牌价为昨收，涨速记 None 不给假 0）
        speed = None
        if not pre:
            for ts, p in hist:
                if now_ts - ts >= 285:
                    speed = (now - p) / p * 100
                else:
                    break
        speed = round(speed, 2) if speed is not None else None
        a = AUX.get(tqc, {})
        m = MA_INFO.get(tqc, {})
        grade_color = None
        if a.get("grade"):
            for _, gname, gcolor in VOL_GRADES:
                if gname == a["grade"]:
                    grade_color = gcolor
                    break
        rows[name] = {"code": txcode, "now": now,
                      # pre=True：今日还没有成交价，now 是昨收占位（盘前/停牌）。
                      # 此时 pct 恒为 0，前端要写「昨收」而不是把 0.00% 当今日涨跌。
                      "pre": pre,
                      "pct": round((now / last - 1) * 100, 2), "last_close": last,
                      "speed5": speed,
                      "amount_yi": a.get("amount_yi"),
                      "amount_yest": a.get("amount_yest"),
                      # 今日K线是否已就位：盘前为 False，此时 amount_yi/ratio/
                      # forecast/形态全部为空，前端据此写「盘前」而不是显示昨天的数
                      "bar_today": a.get("bar_today"), "bar_day": a.get("bar_day"),
                      # 竞价期：amount_yi 是竞价那一笔而非当日累计
                      "pre_auction": a.get("pre_auction"),
                      "ratio": a.get("ratio"), "grade": a.get("grade"),
                      "grade_color": grade_color,
                      "forecast": a.get("forecast"),
                      "high": a.get("high"), "low": a.get("low"),
                      "ma": {k: m.get(k) for k in ("ma5", "ma20", "ma60", "verdict")},
                      "hist": [[t, p] for t, p in list(hist)[-360:]]}
    return rows


def _m1_put(rows, source):
    with LOCK:
        if rows:
            STATE["modules"]["m1"] = {"title": "核心指数", "indices": rows}
            STATE["sources"]["m1"] = source
        STATE["modules"]["m1b"] = {"title": "全A量能", **dict(WHOLE_A)}
        STATE["ts"] = datetime.now().strftime("%H:%M:%S")


def m1_update():
    """核心指数：TQ 实时价（v5.9.3 起走 _tq_pv/snapshot 兼容层），失败降级腾讯。"""
    if TQ_OK:
        try:
            pv = _tq_pv([c for c, _, _ in M1_INDICES]) or {}
            rows = _record_price(pv)
            if rows:
                _m1_put(rows, "tq")
                return
        except Exception:
            pass
    free = _tencent_quotes([tx for _, tx, _ in M1_INDICES])
    rows = {}
    now_ts = time.time()
    for tqc, txcode, name in M1_INDICES:
        d = free.get(txcode)
        if not d:
            continue
        hist = PRICE_HIST.setdefault(tqc, collections.deque(maxlen=400))
        hist.append((now_ts, d["price"]))
        speed = None
        for ts, p in hist:
            if now_ts - ts >= 285:
                speed = (d["price"] - p) / p * 100
            else:
                break
        rows[name] = {"code": txcode, "now": d["price"], "pct": d["pct"],
                      "last_close": round(d["price"] / (1 + d["pct"] / 100), 2),
                      "speed5": round(speed, 2) if speed is not None else None,
                      "amount_yi": d.get("amount_yi"), "high": None, "low": None,
                      "ma": {k: MA_INFO.get(tqc, {}).get(k)
                             for k in ("ma5", "ma20", "ma60", "verdict")},
                      "hist": [[t, p] for t, p in list(hist)[-360:]]}
    _m1_put(rows, "tencent" if rows else "缺失")


def _day_shape(o, h, l, c, pc):
    """日内形态分类：返回 (形态名, 说明)。说明含缺口回补状态（对交易有意义）。"""
    if None in (o, h, l, c, pc) or not pc or h is None or l is None or h <= l:
        return None, None
    gap = (o - pc) / pc * 100
    ret = (c - pc) / pc * 100
    amp = (h - l) / pc * 100
    pos = (c - l) / (h - l)          # 收盘在日内区间位置 0-1
    rushed = (h - o) / pc * 100      # 开盘后最大冲高幅度（判"真冲高"）
    dipped = (o - l) / pc * 100      # 开盘后最大下探幅度（判"真下探"）
    to_high = (h - c) / h * 100      # 距当日高点
    recovered = "已翻红收复全部失地" if c >= pc else f"仍低于昨收{-ret:.1f}%"
    if gap <= -0.5 and pos >= 0.75 and ret >= -0.2 and dipped >= 1.0:
        return "探底回升", (f"低开{gap:+.1f}%下探{dipped:.1f}%后V反{ret:+.1f}%，"
                          f"{recovered}，距日高{to_high:.1f}%")
    if gap <= -0.5 and ret < -0.5:
        return "低走", f"低开{gap:+.1f}%弱势下行{ret:+.1f}%（未收复，距日高{to_high:.1f}%）"
    if gap >= 0.5 and pos >= 0.7 and ret > 0:
        return "高走", f"高开{gap:+.1f}%强势{ret:+.1f}%（{recovered}）"
    if pos <= 0.25 and gap >= 0.3 and rushed >= 1.5:
        return "冲高回落", f"冲高{rushed:.1f}%回落收{ret:+.1f}%（距日高{to_high:.1f}%）"
    if amp < 0.8:
        return "窄幅横盘", f"振幅仅{amp:.1f}%"
    if ret >= 1 and pos >= 0.7:
        return "单边上行", f"涨{ret:+.1f}%收日内高位"
    if ret <= -1 and pos <= 0.3:
        return "单边下行", f"跌{ret:+.1f}%收日内低位"
    return "震荡", f"振幅{amp:.1f}%收{ret:+.1f}%"


# 风格对：大盘代表 vs 小盘代表。科创50 单列（它既非纯大盘也非纯小盘）
STYLE_BIG = ("上证指数", "沪深300")
STYLE_SMALL = ("中证1000", "创业板指")


def _style_lead(pcts):
    """6 大指数风格分化判定（V4.2）。

    为什么需要它：只看上证会漏掉当下 A 股最主要的矛盾——**风格分化**。
    实测常见形态是中证1000 +1.5% 而沪深300 −0.6%，上证几乎不动；
    此时「市场在涨」和「市场在跌」都对，取决于你在哪个池子里。
    主线判断必须知道这个，否则会把小盘题材行情当全面行情做。

    spread = 6 指数涨幅极差；≥1.2pp 且大小盘对背离 → 风格分化。
    """
    if not pcts:
        return None
    vals = {k: v for k, v in pcts.items() if isinstance(v, (int, float))}
    if len(vals) < 3:
        return None
    strong = max(vals, key=vals.get)
    weak = min(vals, key=vals.get)
    spread = round(vals[strong] - vals[weak], 2)

    def _avg(names):
        xs = [vals[n] for n in names if n in vals]
        return round(sum(xs) / len(xs), 2) if xs else None

    big, small = _avg(STYLE_BIG), _avg(STYLE_SMALL)
    kc = vals.get("科创50")
    mode, note = "同向", ""
    if big is not None and small is not None:
        gap = round(small - big, 2)
        if gap >= 0.8:
            mode = "小盘占优"
            note = f"小盘(中证1000/创业板)均{small:+.2f}% 强于 大盘(上证/沪深300)均{big:+.2f}%，差{gap:+.2f}pp"
        elif gap <= -0.8:
            mode = "大盘占优"
            note = f"大盘(上证/沪深300)均{big:+.2f}% 强于 小盘均{small:+.2f}%，差{gap:+.2f}pp（权重/护盘特征）"
        else:
            note = f"大小盘基本同步（大盘{big:+.2f}% / 小盘{small:+.2f}%）"
    if spread >= 1.2 and mode == "同向":
        mode = "风格分化"
    if spread >= 1.2 and mode != "同向":
        note = (note + f"；6指数极差{spread:.2f}pp，分化显著").lstrip("；")
    return {"mode": mode, "strong": strong, "strong_pct": vals[strong],
            "weak": weak, "weak_pct": vals[weak], "spread": spread,
            "big": big, "small": small, "kc": kc,
            "diverged": bool(spread >= 1.2), "note": note}


def aux_loop():
    """每20s：日内高低 + 实时累计成交额 + 昨日额（六指数）+ 全A量能（上证+深综）。"""
    amt_codes = [c for c, _, _ in M1_INDICES] + ["399106.SZ"]
    while True:
        try:
            if TQ_OK:
                md = _tq_call(tq.get_market_data, field_list=["High", "Low", "Amount", "Open"],
                                        stock_list=amt_codes,
                                        count=2, period="1d", dividend_type="none") or {}
                prog = _prog_factor()
                today = _dstr()
                _hm = datetime.now().hour * 60 + datetime.now().minute
                _auc = 555 <= _hm < 570      # 集合竞价期：有量但不可折算
                for tqc in amt_codes:
                    hi, lo, am = (md.get(k) for k in ("High", "Low", "Amount"))
                    op = md.get("Open")
                    if hi is None:
                        continue
                    hs = hi.get(tqc)
                    if hs is None or not len(hs):
                        continue
                    val = lambda s: float(s.iloc[-1]) if s is not None and len(s) else None
                    val0 = lambda s: float(s.iloc[0]) if s is not None and len(s) > 1 else None
                    ams = am.get(tqc) if am is not None else None
                    bar_day = _bar_day(ams)
                    # 今日根此刻的累计额（竞价期＝竞价那一笔，9:30 后＝当日累计）。
                    # 必须自己算出来再传给就绪判据：竞价期判据要靠「有没有量」区分
                    # 「9:15~9:24 的空根」和「9:25 撮合后的真根」。
                    _am_now = None
                    if bar_day == today and ams is not None and len(ams):
                        try:
                            _am_now = float(ams.iloc[-1])
                        except Exception:
                            _am_now = None
                    if not _today_bar_ready(bar_day, _am_now):
                        # 盘前（或 TQ 今日根还没生成）：数据只到上一交易日。
                        # 宁可空着也不拿昨天全天额冒充「今日累计」——量能、量比、
                        # 评级、预计全天、日内形态会跟着一起错，而且错得很像真的
                        # （7642 亿这个数量级本身完全合理，肉眼看不出来）。
                        # 注意 TQ 盘前**会先建一根今日空根**，所以不能直接取 iloc[-1]，
                        # 要往前找到最后一根真正完成的那天（_bar_last_done）。
                        done_day, pos = _bar_last_done(ams)
                        _ay = None
                        if pos is not None:
                            try:
                                _ay = float(ams.iloc[pos])
                            except Exception:
                                _ay = None
                        AUX[tqc] = {"bar_day": done_day or bar_day, "bar_today": False,
                                    "amount_yest": round(_ay / 1e4, 2) if _ay else None}
                        continue
                    entry = {"bar_day": bar_day, "bar_today": True}
                    # 竞价期（9:15~9:30）：日K今日根只有竞价那一笔。就位但不可折算，
                    # 打 pre_auction 让下游/前端知道「这是竞价量，不是当日累计」。
                    if _auc:
                        entry["pre_auction"] = True
                    entry["high"] = val(hs)
                    entry["low"] = val(lo.get(tqc)) if lo is not None else None
                    ops = op.get(tqc) if op is not None else None
                    entry["open"] = val(ops)   # iloc[-1]=今日开盘
                    am_today = val(ams)
                    am_yest = val0(ams)
                    if am_today is not None:
                        entry["amount_yi"] = round(am_today / 1e4, 2)      # 亿
                        entry["amount_yest"] = round(am_yest / 1e4, 2) if am_yest else None
                        # prog 在竞价期被 _prog_factor 返回 0，这两个守卫会自然跳过，
                        # 于是竞价期 ratio/grade/forecast 一律留空——这是有意的。
                        if entry["amount_yest"] and prog > 0.02:
                            entry["ratio"] = round(entry["amount_yi"] / (entry["amount_yest"] * prog), 2)
                            entry["grade"], _ = _vol_grade(entry["ratio"])
                            entry["forecast"] = round(entry["amount_yi"] / prog, 2)
                        if _auc and entry["amount_yest"]:
                            # 竞价期唯一有意义的相对指标：竞价额占昨日全天比例
                            entry["pre_pct"] = round(entry["amount_yi"] / entry["amount_yest"] * 100, 2)
                    AUX[tqc] = entry
                # 全A = 上证(全沪) + 深证综指(全深)
                sh, szc = AUX.get("999999.SH", {}), AUX.get("399106.SZ", {})
                ready = bool(sh.get("bar_today") and szc.get("bar_today"))
                if ready:
                    today_amt = round(sh["amount_yi"] + szc["amount_yi"], 2)
                    yest = None
                    if sh.get("amount_yest") and szc.get("amount_yest"):
                        yest = round(sh["amount_yest"] + szc["amount_yest"], 2)
                    ratio = round(today_amt / (yest * prog), 2) if yest and prog > 0.02 else None
                    grade, _ = _vol_grade(ratio)
                    forecast = round(today_amt / prog, 2) if prog > 0.02 else None
                    with LOCK:
                        # auction=True：today 是**竞价额**不是当日累计，ratio/grade/
                        # forecast 一律 None（prog=0 已让它自然为空，这里再显式置空，
                        # 免得哪天有人改 _prog_factor 把假量比放出来）。
                        WHOLE_A.update({"today": today_amt, "yesterday": yest, "ratio": ratio,
                                        "grade": grade, "forecast": forecast,
                                        "yesterday_total": yest, "auction": bool(_auc),
                                        "pre_pct": (round(today_amt / yest * 100, 2)
                                                    if _auc and yest else None),
                                        "as_of": today, "bar_stale": False})
                else:
                    # 盘前：today/ratio/grade/forecast 全部清空，yesterday 保留
                    # 「上一交易日全天额」供前端写「数据截至 10-30」。
                    yest = None
                    if sh.get("amount_yest") and szc.get("amount_yest"):
                        yest = round(sh["amount_yest"] + szc["amount_yest"], 2)
                    with LOCK:
                        WHOLE_A.update({"today": None, "yesterday": yest, "ratio": None,
                                        "grade": None, "forecast": None,
                                        "yesterday_total": yest, "auction": False,
                                        "pre_pct": None,
                                        "as_of": sh.get("bar_day") or szc.get("bar_day"),
                                        "bar_stale": not _today_bar_ready(sh.get("bar_day"))})
                # —— 6 大指数日内形态（V4.2，原来只算上证） ——
                # 数据都是现成的：AUX 有 open/high/low，m1 有 now/last_close，循环一遍即可。
                # 存 WHOLE_A["shapes"]，由 _m1_put 随 m1b 一起带出（_m1_put 会重建
                # m1b 字典，所以必须存 WHOLE_A 而不是直接写 STATE["modules"]["m1b"]）。
                # 今日根没就位时 AUX 里没有 open/high/low，_day_shape 自然返回 (None, None)，
                # 只需保证清掉上一轮残留的 shapes（否则盘前会一直挂着昨天的形态）。
                try:
                    with LOCK:
                        m1i = ((STATE.get("modules", {}).get("m1") or {})
                               .get("indices") or {})
                    shapes, keep = {}, {}
                    for _tqc, _tx, _nm in M1_INDICES:
                        a = AUX.get(_tqc) or {}
                        # 竞价期不算形态：此时 open=high=low=close 就是竞价一个价，
                        # 振幅恒为 0，算出来必然全是「震荡」，是假信息。
                        if not a.get("bar_today") or a.get("pre_auction"):
                            continue
                        r = m1i.get(_nm) or {}
                        sh, note = _day_shape(a.get("open"), a.get("high"),
                                              a.get("low"), r.get("now"),
                                              r.get("last_close"))
                        if not sh:
                            continue
                        # 形态 + 盘中读数一起给前端：只有标签没有数字，用户无法复核
                        _pc = r.get("last_close")
                        _h, _l, _c = a.get("high"), a.get("low"), r.get("now")
                        shapes[_nm] = {
                            "shape": sh, "note": note,
                            "pct": r.get("pct"),
                            "gap": round((a["open"] - _pc) / _pc * 100, 2)
                                   if a.get("open") and _pc else None,
                            "amp": round((_h - _l) / _pc * 100, 2)
                                   if _h and _l and _pc else None,
                            "pos": round((_c - _l) / (_h - _l), 2)
                                   if _c and _h and _l and _h > _l else None,
                        }
                        keep[_nm] = r.get("pct")
                    with LOCK:
                        WHOLE_A["shapes"] = shapes
                        # 兼容：老前端/老测试读的是单个 shape（上证）
                        sh0 = shapes.get("上证指数") or {}
                        WHOLE_A["shape"] = sh0.get("shape")
                        WHOLE_A["shape_note"] = sh0.get("note")
                        WHOLE_A["style"] = _style_lead(keep) if shapes else None
                except Exception as e:
                    print(f"[shape] {e}", flush=True)
        except Exception:
            pass
        time.sleep(20)


def _in_session():
    hm = datetime.now().hour * 60 + datetime.now().minute
    return (531 <= hm <= 690) or (780 <= hm <= 900)


def _bar_day(series, pos=-1):
    """日K第 pos 根（默认最后一根）的日期 YYYYMMDD，取不到返回 None。

    为什么必须有它：`get_market_data(count=2)` 在盘前返回的最后两根是
    「上一交易日 + 前一日」，`iloc[-1]` 拿到的就是**上一交易日全天**。
    2026-11-02 08:24 盘前体检抓到 8 项 FAIL（上证额 7642 亿、量比 1.07、
    形态「低走」），根因全是把昨天那根当成了今天累计。
    """
    try:
        idx = getattr(series, "index", None)
        if idx is None or not len(idx) or len(idx) < abs(pos):
            return None
        return str(idx[pos])[:10].replace("-", "").replace("/", "")
    except Exception:
        return None


def _bar_last_done(series):
    """最后一根**已完成**日K的 (日期, 位置)：跳过「今天但还没成交」的空根。

    盘前 TQ 会先把今日根建出来（close/amount 全 0），这一根不能当数据用，
    也不能当「数据所属交易日」标注——否则页头会写「数据为 11-02 收盘」，
    而 11-02 根本还没开盘。返回 (day, pos)，pos 为 None 表示连上一根都没有。
    """
    today = _dstr()
    for pos in range(-1, -4, -1):
        day = _bar_day(series, pos)
        if day is None:
            continue
        if day == today:
            continue
        return day, pos
    return None, None


def _today_bar_ready(bar_day=None, amt=None):
    """今日K线是否已累积「当日成交」→ 决定 amount_yi / ratio / 形态能不能展示。

    判定分三段，缺一不可：
    ① 9:15 之前：竞价都没开始，今日根不可能有量；
    ② 9:15~9:30：今日根只可能含**集合竞价那一笔**，必须「真的撮出了成交额」
       （amt>0）才算就位——9:15~9:24 的今日根是 TQ 建的**空根**，amount=0；
    ③ 9:30 之后：今日根含当日累计量，直接判就位。

    另外日K最后一根的日期必须 == 今天。只判时点是旧实现的坑：盘前 iloc[-1] 就是
    上一交易日那根，于是昨天全天额被当成「今日累计」显示出来，量比、评级、预计
    全天、日内形态跟着一起错（7642 亿这个量级肉眼根本看不出错）。

    竞价阶段（②）要注意：**就位 ≠ 可算量比**。竞价是 9:25 一次撮合，`_CURVE`
    在 9:30 的 3% 说的就是这笔竞价，拿它去折算全天在多数时点上都对不上（每股竞价
    参与度差异极大）。所以调用方必须在 `pre_auction` 时**跳过 ratio/grade/forecast**，
    只显示竞价额本身。2026-11-02 09:27 实测：沪 88.27 亿 + 深 77.17 亿 = 165.44 亿
    确实已经撮出来了，但 9:30 门槛把整根判掉，页面量能全空——用户看到的就是
    「竞价结束了，数据不准」。

    午休 11:31-12:59 判「就绪」——今日根已含半日量，若判未开盘会把平量误判缩量。
    收盘后（15:00 之后）也判「就绪」——今日根已完整，复盘要看的就是它。
    """
    hm = datetime.now().hour * 60 + datetime.now().minute
    if hm < 555:                              # 9:15 前：竞价未开始
        return False
    if bar_day is not None and bar_day != _dstr():
        return False
    if hm < 570:                              # 9:15~9:30：仅当竞价真的撮出量
        return bool(amt and amt > 0)
    return True


def _prog_factor():
    """量能折算系数：交易时段内按 `_CURVE` 进度折算，其余时段按 1.0（不折算）。

    竞价期（9:15~9:30）返回 **0.0**：这是刻意的「毒丸值」。竞价是 9:25 一次撮合，
    折算成全天额在数学上没有意义（各股参与度差十倍），而调用方普遍写成
    `if prog > 0.02: ratio = amt / (yest * prog)` ——返回 0 让所有这类守卫自然跳过，
    比逐个调用点打补丁安全（漏一个就是假量比 + 假评级 + 假预计全天）。
    """
    hm = datetime.now().hour * 60 + datetime.now().minute
    if 555 <= hm < 570:
        return 0.0
    return _expected_progress() if 570 <= hm <= 900 else 1.0


def _session_info():
    """会话阶段 + 「今日数据是否已就位」，供所有页面统一标注「盘前 / 数据截至 X」。

    为什么要放在快照顶层：盘前所有「今日」类字段（指数成交额、全A量能、涨停池、
    个股涨跌幅）拿到的其实都是**上一交易日**的。逐个模块打补丁既容易漏，口径也
    会散；一个总闸让前端用同一句话标注，用户一眼知道自己在看哪天的数据。

    live=True 表示 TQ 今日日K已就位（盘中/收盘后），页面上的数字就是今天的；
    live=False 表示还没开盘，bar_day 就是这些数字真正所属的交易日。

    `auction=True` 表示「今天的量是竞价量」：9:25 撮合完就有成交额，但只有那一笔。
    它必须和 `morning` 分开——竞价期 TQ 的日K已经有了今日根，`live` 会是 True，
    可量比/预计全天一个都不能算（见 `_prog_factor` 的毒丸返回）。前端据此显示
    「竞价 165.44 亿（量比待 9:30 后统计）」而不是冒充盘中累计。
    """
    hm = datetime.now().hour * 60 + datetime.now().minute
    if hm < 555:
        phase = "premarket"
    elif hm < 570:
        phase = "auction"
    elif hm <= 690:
        phase = "morning"
    elif hm < 780:
        phase = "lunch"
    elif hm <= 900:
        phase = "afternoon"
    else:
        phase = "closed"
    sh = AUX.get("999999.SH") or {}
    live = bool(sh.get("bar_today"))
    auction = bool(sh.get("pre_auction"))
    # 「盘前」和「盘中但 TQ 日K没刷新」是两件事：前者是正常空档，后者是数据源异常。
    # 混成一句「未开盘」会让盘中的人以为还没开盘（或者以为系统坏了却看不出是数据问题）。
    stale = (phase not in ("premarket", "auction")) and (not live)
    return {"phase": phase, "live": live, "stale": stale, "auction": auction,
            "bar_day": sh.get("bar_day"),
            "hm": datetime.now().strftime("%H:%M:%S")}




def ma_loop():
    """每5min：MA5/20/60 位置判定（鳄鱼派指数定调）。"""
    while True:
        try:
            if TQ_OK:
                md = _tq_call(tq.get_market_data, field_list=["Close"],
                                        stock_list=[c for c, _, _ in M1_INDICES],
                                        count=70, period="1d", dividend_type="none")
                close = (md or {}).get("Close", {})
                for tqc, _, name in M1_INDICES:
                    s = close.get(tqc)
                    if s is None or len(s) < 61:
                        continue
                    cl = [v for v in s.tolist() if v == v and v]
                    if len(cl) < 61:
                        continue
                    ma5 = sum(cl[-5:]) / 5
                    ma20 = sum(cl[-20:]) / 20
                    ma60 = sum(cl[-60:]) / 60
                    last = cl[-1]
                    dist = (last - ma20) / ma20 * 100
                    slope = (ma20 - sum(cl[-21:-1]) / 20) / (sum(cl[-21:-1]) / 20) * 100
                    if dist > 1 and slope > 0:
                        v = "多头"
                    elif dist < -1 and slope < 0:
                        v = "空头"
                    else:
                        v = "缠绕"
                    MA_INFO[tqc] = {"ma5": round(ma5, 1), "ma20": round(ma20, 1),
                                    "ma60": round(ma60, 1), "dist20": round(dist, 2),
                                    "slope20": round(slope, 3), "verdict": v}
        except Exception:
            pass
        time.sleep(300)


# ============ M1c 全球市场条（新浪全球/外盘 + CBOE美债，TQ无外盘数据） ============
_SINA_UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"}

GLOBAL_GROUPS = [("亚洲盘", ["hkHSI", "hkHSTECH", "NKY", "KOSPI"]),
                 ("美股期指", ["NQ", "YM", "ES"]),
                 ("商品", ["GC", "CL"]),
                 ("利率汇率", ["US10Y", "DINIW", "USDCNH"])]

GLOBAL_META = {
    "hkHSI":    ("恒生指数",   "rt_hkHSI",    "hk"),
    "hkHSTECH": ("恒生科技",   "rt_hkHSTECH", "hk"),
    "NKY":      ("日经225",    "znb_NKY",     "znb"),
    "KOSPI":    ("韩国KOSPI",  "znb_KOSPI",   "znb"),
    "NQ":       ("纳指期货",   "hf_NQ",       "hf"),
    "YM":       ("道指期货",   "hf_YM",       "hf"),
    "ES":       ("标普期货",   "hf_ES",       "hf"),
    "GC":       ("COMEX黄金",  "hf_GC",       "hf"),
    "CL":       ("WTI原油",    "hf_CL",       "hf"),
    "DINIW":    ("美元指数",   "DINIW",       "diniw"),
    "USDCNH":   ("离岸人民币", "fx_susdcnh",  "fx"),
}


def _parse_global(typ, f):
    """按接口类型解析为统一结构 {price,pct,time}。"""
    try:
        if typ == "hk":          # [3]昨收 [6]现价 [8]涨跌% [18]时间
            return {"price": float(f[6]), "pct": float(f[8]),
                    "time": f[18] if len(f) > 18 else ""}
        if typ == "znb":         # [1]现价 [3]涨跌% [7]北京时间
            return {"price": float(f[1]), "pct": float(f[3]),
                    "time": f[7] if len(f) > 7 else ""}
        if typ == "hf":          # [0]现价 [7]昨结 [6]时间
            p, base = float(f[0]), float(f[7])
            return {"price": p, "pct": round((p - base) / base * 100, 2) if base else None,
                    "time": f[6] if len(f) > 6 else ""}
        if typ == "diniw":       # [1]现价 [3]昨收 [0]时间
            p, base = float(f[1]), float(f[3])
            return {"price": p, "pct": round((p - base) / base * 100, 2) if base else None,
                    "time": f[0]}
        if typ == "fx":          # [1]现价 [5]昨收(近似) [0]时间
            p, base = float(f[1]), float(f[5])
            return {"price": p, "pct": round((p - base) / base * 100, 3) if base else None,
                    "time": f[0]}
    except (ValueError, IndexError, TypeError):
        return None
    return None


def _fetch_us10y():
    """CBOE TNX = 10年期美债收益率×10，延迟行情。"""
    try:
        r = _http().get("https://cdn.cboe.com/api/global/delayed_quotes/quotes/_TNX.json",
                        timeout=10)
        d = r.json().get("data", {})
        cur, prev = d.get("current_price"), d.get("close")
        if cur:
            pct = round((cur - prev) / prev * 100, 2) if prev else None
            return {"price": round(cur / 10, 3), "pct": pct, "time": "延迟15m"}
    except Exception:
        pass
    return None


def m1c_loop():
    """每20s：新浪11码合并一次请求 + CBOE一次，共2个HTTP请求。"""
    while True:
        out = {}
        try:
            codes = ",".join(m[1] for m in GLOBAL_META.values())
            r = _http().get(f"https://hq.sinajs.cn/list={codes}",
                            headers=_SINA_UA, timeout=8)
            r.encoding = "gbk"
            vals = {}
            for line in r.text.strip().split("\n"):
                if "=" not in line:
                    continue
                var = line.split("=")[0].strip().replace("var hq_str_", "")
                m = re.search(r'"([^"]*)"', line)
                if m:
                    vals[var] = m.group(1).split(",")
            for key, (name, scode, typ) in GLOBAL_META.items():
                f = vals.get(scode)
                if not f:
                    continue
                p = _parse_global(typ, f)
                if p:
                    p["name"] = name
                    out[key] = p
        except Exception:
            pass
        try:
            us = _fetch_us10y()
            if us:
                us["name"] = "美债10Y"
                out["US10Y"] = us
        except Exception:
            pass
        if out:
            out["_fetched"] = time.time()
            out["_groups"] = [k for k, _ in GLOBAL_GROUPS]
            with LOCK:
                STATE["modules"]["m1c"] = out
                STATE["sources"]["m1c"] = "sina+cboe"
        time.sleep(20)


# ============ M2 盘面温度卡（8维度情绪分 + 连板梯队 + 周期标签 + 体温单） ============
_EM_UT = "7eea3edcaed734bea9cbfc24409ed989"
_EM_UA = {"User-Agent": "Mozilla/5.0"}
NEW_STOCK_PREFIX = ("N", "C")  # 新浪宽度过滤次新股前缀

# 胖刺猬（淘股吧）情绪周期量化口径
SEAL_RATE_BOOM = 70.0     # 封板率≥70% 主升线
SEAL_RATE_EBB = 65.0      # 封板率<65% 退潮线
PREMIUM_BOOM = 2.0        # 连板溢价>+2% 接力强
TEMP_HIST = collections.deque(maxlen=320)   # 体温单 [ts, total] 5min一个点

# 全市场流通市值分档存量的落盘文件（结构性数据，见 _cap_base_load 注释）
CAP_BASE_F = ROOT / "gator_v2" / "data" / "cap_base.json"
_CAP_SAVED = {"day": ""}


def _cap_base_load():
    """读取落盘的存量市值分布（启动时 / 翻页被限流时兜底）。

    为什么必须落盘：这个分布是**结构性**的——全市场 5000+ 只票的流通市值分档，
    一天之内几乎不变（只有新股/解禁会挪动几十只），但要拿到它必须翻 56 页新浪。
    新浪一限流（重启几次就会），`_tot` 直接掉到 100~1500，超额倍数全变 null，
    「市值主导」整个功能静默失效——而界面上「基准缺失」和「今天市值真的均衡」
    长得一模一样。落盘一份，重启和限流都不至于瞎。

    返回 None 时上层会把 base_ok 置 False 并明说「不判主导」，绝不拿 0 顶替。
    """
    try:
        if not CAP_BASE_F.exists():
            return None
        d = json.loads(CAP_BASE_F.read_text(encoding="utf-8"))
        cap = d.get("cap") or {}
        n = (cap.get("_all") or {}).get("n") or 0
        if n < 500:
            return None
        cap["_all"]["src_day"] = d.get("day")
        cap["_all"]["age_d"] = round(max(0.0, (time.time() - float(d.get("ts") or 0)) / 86400), 1)
        return cap
    except Exception as e:
        print(f"[breadth] 存量市值基准读取失败: {e}", flush=True)
        return None


def _cap_base_save(cap):
    """落盘（每天只写一次，写入走 tmp + os.replace 带重试）。"""
    try:
        CAP_BASE_F.parent.mkdir(parents=True, exist_ok=True)
        payload = {"ts": time.time(), "day": datetime.now().strftime("%Y%m%d"),
                   "cap": {k: v for k, v in cap.items() if k != "_all"}
                   | {"_all": {"n": (cap.get("_all") or {}).get("n")}}}
        tmp = CAP_BASE_F.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        for _ in range(3):
            try:
                os.replace(tmp, CAP_BASE_F)
                _CAP_SAVED["day"] = payload["day"]
                return
            except OSError:
                time.sleep(0.15)     # 目标被读方打开 → WinError 5，重试
    except Exception as e:
        print(f"[breadth] 存量市值基准落盘失败: {e}", flush=True)


_BREADTH_CACHE = {"ts": 0.0, "data": None,
                  # 全市场流通市值分档存量（V4.2）：市值主导判定要拿它做分母。
                  # 复用同一轮 56 页翻页顺便统计，**零额外请求**；失败时用落盘兜底。
                  "cap": _cap_base_load(),
                  # 涨幅榜前列（第 1 页已按 changepercent 降序）：回答「强势股是多大市值的票」
                  "top": []}
_BREADTH_SHORT = {"flag": False}   # 宽度扫描不完整告警只打一次（状态翻转再复位）

# 跌停/深跌的独立第二意见（东财 clist 尾部扫描）。
# ts/att/err 是三个独立时点：ts=最近一次**成功**、att=最近一次**尝试**、err=最近一次错误。
# 混用一个 ts 会让「失败也刷新缓存」，等于失败后每 90s 再打一次——见 _em_tail_stat 注释。
_DT_XVER = {"ts": 0.0, "data": None, "att": 0.0, "err": None, "fails": 0}
# **独立 Session**：全局 `_http()` 是一个被十几个循环线程共用的 requests.Session，
# 而 requests.Session 不是线程安全的——并发下会随机抛
# `ConnectionError: RemoteDisconnected`。实测：同一个 URL 在独立进程里 100% 成功，
# 在服务的并发环境里 3 次重试全失败。对账腿不能依赖一个会被别人打断的通道。
_DT_HTTP = {"s": None}


def _dt_http():
    if _DT_HTTP["s"] is None:
        import requests
        s = requests.Session()
        s.trust_env = False
        s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                                        "Chrome/126.0.0.0 Safari/537.36",
                          # **禁用长连接**：这条腿每 120s 才跑一次，池子里的 keep-alive
                          # 套接字在东财那边早被回收了，复用它拿到的是
                          # `RemoteDisconnected('Remote end closed connection')`。
                          # 实测同一 Session 连打 4 页 keep-alive 全挂、Connection: close
                          # 全成功；一轮只发 1~2 个请求，多一次 TLS 握手（~300ms）不算钱。
                          "Connection": "close",
                          "Referer": "https://quote.eastmoney.com/center/gridlist.html"})
        _DT_HTTP["s"] = s
    return _DT_HTTP["s"]


# 四个池都要有兜底键。原来只留了 YesterdayZT，导致涨停/炸板/**跌停**池拉失败时
# `_EM_LAST.get(kind)` 永远拿不到上次成功的值 → 返回 None → 上层 `or []` → **0 家跌停**。
# 实测踩过：服务在 15:30 后重启，收盘复盘冻进「跌停0家」，真实 38 家，连周期都从分歧期错判成启动期。
_EM_LAST = {"ZT": None, "ZB": None, "DT": None, "YesterdayZT": None}


def _em_pool(kind: str, date_str: str, no_fallback: bool = False):
    """东财情绪池原生接口：kind ∈ ZT涨停 / ZB炸板 / DT跌停 / YesterdayZT昨日涨停。
    注意：昨日池接口名是 getYesterdayZTPool（无 Topic 前缀），其余为 getTopicXxxPool。
    no_fallback=True 历史回填用：失败时返回None，禁止用今日缓存冒充历史数据。"""
    ep = f"get{kind}Pool" if kind == "YesterdayZT" else f"getTopic{kind}Pool"
    sort = "zs%3Adesc" if kind == "YesterdayZT" else "fbt%3Aasc"   # 昨日池只认zs排序
    url = (f"https://push2ex.eastmoney.com/{ep}?ut={_EM_UT}"
           f"&dpt=wz.ztzt&Pageindex=0&pagesize=600&sort={sort}&date={date_str}")
    for attempt in range(2):
        try:
            r = _http().get(url, headers=_EM_UA, timeout=10)
            pool = (r.json().get("data") or {}).get("pool") or []
            if pool or attempt == 1:
                if pool and kind == "YesterdayZT":
                    # 昨日池连板字段是 ylbc（昨日连板数），统一映射为 lbc 供梯队逻辑复用
                    for _p in pool:
                        if _p.get("lbc") is None:
                            _p["lbc"] = _p.get("ylbc") or 1
                if pool and kind in _EM_LAST:
                    _EM_LAST[kind] = pool
                return pool
        except Exception:
            pass
        time.sleep(2)
    return None if no_fallback else (_EM_LAST.get(kind) if kind in _EM_LAST else None)


def _sina_breadth(max_pages: int = 80):
    """新浪翻页全市场宽度（60s缓存）。返回 dict：up/down/flat/limit_up/limit_down/up5/down5。

    **完整性闸门（2026-10-28 事故）**：本接口按 changepercent **降序**翻页，新浪限流时
    常常只吐前 ~20 页（约 2000 只）——那正好是涨幅最大的前 2000 只，若当成全市场，
    宽度就成了「1999 涨 / 0 跌 / 跌停 0 家」，10:00 复盘把这份假读数冻进了报告。
    所以：扫不够 5000 只（全市场 5575 的 90%）一律视为**本次扫描失败**，
    返回上一次完整缓存（没有就 None），绝不让带偏差的部分样本冒充截面。

    **截断闸门（2026-11-02 事故，正是上面那道闸门漏掉的另一半）**：
    旧实现里还有一句 `if seen >= 5500: break` —— 一个按行数硬砍的上限。
    降序翻页 + 硬砍 5500 行 = **恰好砍掉市场最惨的那批**：
    实测 10:22 全市场 5576 只，5500 行只到 -4.32%，第 56 页那 76 只
    （-6.40% ~ -20.08%，所有跌停都在里面）根本没翻到。
    更糟的是 `total=5500 >= 5000` 让闸门通过 → 假数据被当完整数据缓存，
    界面显示「跌停 1 家 / dn5=48 / dn7=0」——而 dn5=48 却 dn7=0 本身就自相矛盾
    （dn7 是 dn5 的子集，不可能为 0）。真值：跌停 17 家 / dn5=106 / dn7=40。
    现在改成：**必须翻到自然末页**（返回空或不足 100 条）才算完整，行数上限只作死循环保护。
    """
    now = time.time()
    if _BREADTH_CACHE["data"] and now - _BREADTH_CACHE["ts"] < 60:
        return _BREADTH_CACHE["data"]
    b = {"up": 0, "down": 0, "flat": 0, "limit_up": 0, "limit_down": 0,
         "limit_up_ex": 0, "limit_down_ex": 0,
         "dn5": 0, "dn7": 0, "dn9": 0, "dn15": 0, "up5": 0, "down5": 0,
         "total": 0, "n": 0}
    seen = 0
    ended = False      # 是否翻到自然末页（拿全了）——完整性只认这个
    tail_pct = None    # 本轮见到的**最惨**跌幅：截断时它会挂在一个明显不够惨的值上
    cap_n = {}      # 流通市值分档家数（V4.2）：本轮翻页顺便统计，不额外发请求
    top_rows = []   # 涨幅榜前 20（含流通市值），用于「强势股是什么体量」
    try:
        for page in range(1, max_pages + 1):
            url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   "Market_Center.getHQNodeData?page=%d&num=100&sort=changepercent"
                   "&asc=0&node=hs_a&symbol=&_s_r_a=init" % page)
            r = _http().get(url, headers=_EM_UA, timeout=15)
            items = r.json()
            if not items:
                ended = True          # 新浪没数据了 → 自然末页
                break
            for it in items:
                name = it.get("name", "")
                if name.startswith(("N", "C")) and len(name) <= 4:
                    continue
                try:
                    pct = float(it.get("changepercent", 0) or 0)
                except ValueError:
                    continue
                sym = it.get("symbol", "").lower()
                # 限幅必须**先判板块再判 ST**：创业板/科创板的 ST 股限幅仍是 20%
                # （只有主板 ST 是 5%）。旧写法把 ST 放前面，会把「ST + 创业板」算成 5%，
                # 于是它跌到 -20% 时既不算封死跌停、也不进 dn9，深跌股被系统性地漏掉。
                if sym.startswith("bj"):
                    lim = 30.0                      # 北交所（含 ST）30%
                elif sym.startswith("sz30") or sym.startswith("sh68"):
                    lim = 20.0                      # 创业板 / 科创板（含 ST）20%
                elif "st" in name.lower():
                    lim = 5.0                       # 主板 ST 5%
                else:
                    lim = 10.0
                b["total"] += 1
                if tail_pct is None or pct < tail_pct:
                    tail_pct = pct                  # 本轮最惨跌幅（截断时会明显不够惨）
                # 封死口径（收盘价==限价，与通达信一致）：昨收 settlement × 限幅取整。
                # 宽口径（pct ≥ 限幅-0.1）会把「跌停附近但没封死」的也算进去——
                # 2026-10-26 实测：宽口径 38 家 vs 封死 27 家，差额 11 家几乎全是 ST。
                # 封死数才是亏钱效应/情绪周期的真读数（胖刺猬表、通达信都是封死口径）。
                try:
                    trade = float(it.get("trade") or 0)
                    prev = float(it.get("settlement") or 0)
                except (ValueError, TypeError):
                    trade = prev = 0.0
                if trade > 0 and prev > 0:
                    if abs(trade - round(prev * (1 + lim / 100), 2)) < 0.005:
                        b["limit_up_ex"] += 1
                    if abs(trade - round(prev * (1 - lim / 100), 2)) < 0.005:
                        b["limit_down_ex"] += 1
                if pct >= lim - 0.1:
                    b["limit_up"] += 1
                elif pct <= -(lim - 0.1):
                    b["limit_down"] += 1
                # 深跌分档（跨板块统一：超主板跌停幅度 -9.9% 起的都要进判断）
                if pct <= -5:
                    b["dn5"] += 1
                if pct <= -7:
                    b["dn7"] += 1
                if pct <= -9.9:
                    b["dn9"] += 1
                if pct <= -15:
                    b["dn15"] += 1
                if pct > 0:
                    b["up"] += 1
                elif pct < 0:
                    b["down"] += 1
                else:
                    b["flat"] += 1
                if pct > 5:
                    b["up5"] += 1
                elif pct < -5:
                    b["down5"] += 1
                # 流通市值分档存量（V4.2）：新浪 nmc 单位是**万元**，交给 BD 换算，
                # 不在这里手写 /1e4，避免和第二处口径漂移。
                _bk = BD.cap_bucket_of_any(it.get("nmc"), "wan")
                if _bk:
                    cap_n[_bk] = cap_n.get(_bk, 0) + 1
                # 涨幅榜前 20（第 1 页就是全市场涨幅最大的 100 只）
                if page == 1 and len(top_rows) < 20:
                    top_rows.append({
                        "code": str(it.get("code") or ""), "name": name,
                        "pct": round(pct, 2),
                        "cap_yi": round(float(it.get("nmc") or 0) / 1e4, 1) if it.get("nmc") else None,
                    })
                seen += 1
            if len(items) < 100:
                ended = True          # 不满一页 → 自然末页，市场已经翻完
                break
            # 死循环保护（不是完整性判据）：真触发说明全市场超过 max_pages 页，
            # 此时 ended 仍为 False，闸门会把它判成不完整，不会拿残页冒充截面。
        b["n"] = seen
        b["ended"] = ended
        b["tail_pct"] = round(tail_pct, 2) if tail_pct is not None else None
        # 涨幅榜与存量分档**分开落缓存**：新浪限流时常常只给前一二十页，
        # 存量家数不够（拿不到分母），但第 1 页的涨幅榜依然是完整的 20 只。
        # 以前两者绑在同一个 if 里，一旦分母缺失「强势股是什么体量」也跟着消失。
        # 门槛设 10：一页 100 只降到 10 以下说明源已经不正常，宁可留上一轮。
        if len(top_rows) >= 10:
            _BREADTH_CACHE["top"] = list(top_rows)
        # 完整性 = **翻到自然末页** 且 家数够。只看家数是不够的：
        # 降序翻页被行数上限截断时，家数照样能过 5000（实测 5500），
        # 但尾巴（全部跌停）被砍掉了——闸门必须能看见「我没翻完」这件事。
        _complete = ended and b["total"] >= 5000
        if _complete:
            _BREADTH_CACHE.update({"ts": now, "data": b})
            _BREADTH_SHORT["flag"] = False   # 恢复完整后允许下次异常再告警
            # 存量占比：市值主导判定的分母。拿不到就保留上一次成功值（落盘兜底），
            # 绝不拿 0 顶替（0 会让所有档超额倍数变成 inf）。
            # 分档统计与宽度同源——部分样本的市值分布是带偏差的（只有涨得多的票），
            # 所以这里用同一个 5000 闸门，部分翻页的结构数据一样不许入库/落盘。
            _tot = sum(cap_n.values())
            if _tot >= 5000:
                cap_new = {k: {"n": v, "share": round(100.0 * v / _tot, 1)}
                           for k, v in cap_n.items()}
                cap_new["_all"] = {"n": _tot, "src_day": datetime.now().strftime("%Y%m%d"),
                                   "age_d": 0.0}
                _BREADTH_CACHE["cap"] = cap_new
                if _CAP_SAVED["day"] != datetime.now().strftime("%Y%m%d"):
                    _cap_base_save(cap_new)
            return b
        # 不完整扫描：留痕（状态翻转时打一行，不刷屏），返回上一份完整数据
        if not _BREADTH_SHORT["flag"]:
            print(f"[breadth] 扫描不完整（{seen} 只 / 末页{'已到' if ended else '未到'}"
                  f" / 最惨 {b.get('tail_pct')}%），宽度沿用上一份完整数据", flush=True)
        _BREADTH_SHORT["flag"] = True
        return _BREADTH_CACHE["data"]
    except Exception as e:
        # 静默失败禁令：这里原来是 `except: pass`，宽度源整条挂了界面上和
        # 「今天市场没动」长得一模一样。异常也必须留痕（同样只打一次）。
        if not _BREADTH_SHORT["flag"]:
            print(f"[breadth] 抓取异常（{type(e).__name__}: {e}），"
                  f"宽度沿用上一份完整数据", flush=True)
            _BREADTH_SHORT["flag"] = True
    return _BREADTH_CACHE["data"]


def _zb_rows_of(zb):
    """东财炸板池 → board.zb_profile 的输入行（字段映射集中在这里，别散落）。

    实测东财 getTopicZBPool 字段：c/m/n/p/ztp/zdp/amount/ltsz/hs/fbt/zbc/zf/zs/zttj/hybk
      · fbt = 首次封板时间（HHMMSS 整数，如 93109）
      · **没有 ts（炸板时刻）**——涨停池才有 lbt（最后封板时间）
        → 「尾盘炸板」只能用「尾盘才首封又炸」近似，board 里已标注 t_src 区分。
      · amount 单位**元**，board 要**万元**
      · ltsz 单位**元**，board 要**亿元**
    """
    out = []
    for p in (zb or []):
        if not isinstance(p, dict):
            continue
        try:
            amt_wan = round(float(p.get("amount") or 0) / 1e4, 0)
        except (TypeError, ValueError):
            amt_wan = None
        try:
            cap_yi = round(float(p.get("ltsz") or 0) / 1e8, 2)
        except (TypeError, ValueError):
            cap_yi = None
        out.append({
            "code": str(p.get("c") or ""), "name": p.get("n") or "",
            "hybk": p.get("hybk"), "zbc": p.get("zbc"),
            "fbt": p.get("fbt"), "zdp": p.get("zdp"),
            "amt_wan": amt_wan, "cap_yi": cap_yi,
        })
    return out


def _zt_cap_items(zt, breadth_top=None):
    """强势股市值样本：涨停池（带行业）+ 涨幅榜前列（不带行业）。

    为什么两个都要：
      · 涨停池回答「**封住板**的是什么体量」，但有行业、无涨幅梯度；
      · 涨幅榜前 20 回答「**最猛**的是什么体量」，含 20cm 未封板的票，但没有行业。
    两个一起看，才能回答用户那句「市场到底炒作的是什么东西」。
    """
    out = []
    for p in (zt or []):
        if not isinstance(p, dict):
            continue
        try:
            cap_yi = round(float(p.get("ltsz") or 0) / 1e8, 2)
        except (TypeError, ValueError):
            cap_yi = None
        try:
            zdp = float(p.get("zdp") or 0)
        except (TypeError, ValueError):
            zdp = None
        out.append({"cap_yi": cap_yi, "pct": zdp, "is_zt": True,
                    "hy": BD.norm_hybk(p.get("hybk")), "name": p.get("n")})
    for r in (breadth_top or []):
        out.append({"cap_yi": r.get("cap_yi"), "pct": r.get("pct"), "is_zt": False,
                    "hy": None, "name": r.get("name")})
    return out


def _em_tail_stat(pages: int = 6, ttl: float = 120.0, fail_ttl: float = 300.0):
    """东财 clist 全市场**跌幅尾部**扫描：跌停家数与深跌分档的独立第二意见。

    为什么要单独一条腿：跌停家数是「亏钱效应」的核心读数，直接决定情绪周期档位。
    原来只靠新浪 breadth 一个源，而新浪是按涨幅**降序**翻页的——翻页一被截断，
    丢掉的恰好是尾部（最惨那批，全部跌停都在里面）。2026-11-02 10:22 实测：
    新浪截断后报「跌停 1 家 / dn5=48 / dn7=0」，东财全市场扫出来是
    「跌停 17 家 / dn5=106 / dn7=40」——**dn5=48 却 dn7=0 本身就自相矛盾**
    （dn7 是 dn5 的子集），单源时根本没人对账。

    只取尾部不取全市场：`fid=f3&po=0` 是**按涨跌幅升序**，第 1 页就是全市场最惨的
    100 只。翻到「本页最惨的一只都已经 > -5%」为止——此时 ≤-5% 的票已全部扫到，
    跌停与 dn5/dn7/dn9/dn15 全都在这片区域里，2~3 个请求搞定（全量要 56 个）。
    实测多数轮次**第 1 页就结束**（第 100 名已经 -4.9%），即每轮只发 1 个请求。

    两个时点分开记（v5.5）：
      - 成功 → `ts` 刷新，ttl(120s) 内直接复用；
      - 失败 → 只刷 `att`，进入 `fail_ttl`(300s) 退避，**期间一个请求都不发**。
    原来失败也写 `ts`，等价于「失败后每 90s 再打一轮 3 次重试」——东财风控一旦
    触发就会被打成持续封锁（2026-11-02 实测整条腿连续 20 分钟不可用，而独立进程
    同一 URL 秒回）。退避期间有旧的成功结果就拿旧的顶上，标 `stale=True`：
    「几分钟前的数」远好过「第二意见整条消失」，但上层不许用 stale 去**改判**。
    """
    now = time.time()
    # ① 成功结果在 ttl 内直接复用
    if _DT_XVER["data"] is not None and now - _DT_XVER["ts"] < ttl:
        return _DT_XVER["data"]

    def _blank(err=None, stale=False):
        return {"sealed": 0, "wide": 0, "dn5": 0, "dn7": 0, "dn9": 0, "dn15": 0,
                "n": 0, "dom_ok": False, "sealed_ok": False, "last_pct": None,
                "worst": None, "sealed_list": [], "err": err, "stale": stale,
                "age": None}

    # ② 失败退避期：不发请求。有上次成功结果就顶着用并标 stale。
    # **退避时长按连续失败次数升级**（60s → 120s → 180s → …封顶 fail_ttl）：
    # 东财的拒绝有两种——冷启动/空转后第一发被重置（瞬时，几十秒就恢复），
    # 和真被风控盯上（分钟级）。一律锁 5 分钟会让「瞬时」那种白白损失 5 分钟对账，
    # 而一次失败就只等 60s 又不足以让真风控消气。梯度正好两者兼顾。
    _fails = int(_DT_XVER.get("fails") or 0)
    _wait = min(fail_ttl, 60.0 * max(1, _fails))
    if _DT_XVER["err"] and now - _DT_XVER["att"] < _wait:
        d = _DT_XVER["data"]
        if d is not None:
            out = dict(d)
            out["err"] = _DT_XVER["err"]
            out["stale"] = True
            # ts=0 表示从没成功过（冷启动就撞上限流），此时没有"多久以前"可言。
            out["age"] = round(now - _DT_XVER["ts"]) if _DT_XVER["ts"] else None
            return out
        out = _blank(_DT_XVER["err"], stale=True)
        out["age"] = round(now - _DT_XVER["att"])
        return out

    out = _blank()
    # 参数一律走 params 字典：`fs` 里带 `+`（`m:0+t:6`），拼进 URL 字符串时 `+` 会被
    # 服务端按表单规则解码成空格，变成 `m:0 t:6`。实测东财对这种畸形 fs 容错（照常返回），
    # 但不该赌——浏览器发的本来就是 `%2B`，交给 requests 编码才对。
    base = "https://push2.eastmoney.com/api/qt/clist/get"
    fs = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:3,m:0+t:81+s:2048"
    # clist 是东财的**批量抓取**接口，风控比池接口紧得多：`_EM_UA` 那个裸 "Mozilla/5.0"
    # 在其它接口够用，这里给完整浏览器指纹（和 `_dt_http()` 的 Session 头一致）。
    hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
           "Referer": "https://quote.eastmoney.com/center/gridlist.html"}
    try:
        for pn in range(1, pages + 1):
            prm = {"pn": pn, "pz": 100, "po": 0, "np": 1, "ut": _EM_UT,
                   "fltt": 2, "invt": 2, "fid": "f3", "fs": fs,
                   "fields": "f2,f3,f12,f14,f18"}
            diff = None
            for _try in range(2):
                try:
                    # timeout 8s：m2_loop 周期 30s，这条腿最长只能占 1/3 轮。
                    j = _dt_http().get(base, params=prm, headers=hdr, timeout=8).json() or {}
                    diff = (j.get("data") or {}).get("diff") or []
                    break
                except Exception:
                    if _try == 1:
                        raise
                    # 只重试 1 次（0.7s）：硬封锁 1.6s 内不会恢复，多试纯属加码。
                    time.sleep(0.7)
            if not diff:
                out["dom_ok"] = out["n"] > 0     # 尾页没了也算扫到
                break
            last_pct = None
            for it in diff:
                try:
                    pct = float(it.get("f3"))
                except (TypeError, ValueError):
                    continue
                last_pct = pct
                code = str(it.get("f12") or "")
                name = str(it.get("f14") or "")
                # **B 股必须剔掉**：clist 的 fs 含 `m:1+t:3`（沪B）/`m:0+t:3`（深B），
                # 而新浪 hs_a 只有 A 股。B 股限幅 10% 但价低、f3 又常返 0，会被
                # 价差判据误算成「封死跌停」（实测 900915 ST中路B +0.00% 被判跌停）。
                # 两边口径要能对账，就不能一边有一个没有。
                if code.startswith(("900", "200")):
                    continue
                lim = (30.0 if code.startswith(("4", "8", "92")) else
                       20.0 if code.startswith(("300", "301", "688", "689")) else
                       5.0 if "ST" in name.upper() else 10.0)
                out["n"] += 1
                if out["worst"] is None or pct < out["worst"]:
                    out["worst"] = pct      # 全市场最惨跌幅（新浪那条腿必须也看到它）
                if pct <= -(lim - 0.1):
                    out["wide"] += 1
                if pct <= -5:
                    out["dn5"] += 1
                if pct <= -7:
                    out["dn7"] += 1
                if pct <= -9.9:
                    out["dn9"] += 1
                if pct <= -15:
                    out["dn15"] += 1
                try:
                    px = float(it.get("f2"))
                    pv = float(it.get("f18"))
                except (TypeError, ValueError):
                    px = pv = 0.0
                if px > 0 and pv > 0 and abs(px - round(pv * (1 - lim / 100), 2)) < 0.005:
                    out["sealed"] += 1
                    if len(out["sealed_list"]) < 40:
                        out["sealed_list"].append((code, name, round(pct, 2)))
            # 这一页最惨的一只都 > -5% → 更惨的已经没有了，尾部扫完
            out["last_pct"] = last_pct
            if last_pct is not None and last_pct > -5:
                out["dom_ok"] = True
                break
            time.sleep(0.15)          # 页间间隔，防东财断连
    except Exception as e:
        out["err"] = f"{type(e).__name__}: {e}"
    # —— 部分成功也有用：升序扫描已经拿到的这一段是「最惨的前 n 只」——
    # 只要本段最不惨的一只（last_pct）已经浅于某条分界线，跨过这条线的票就全在样本里，
    # 该档计数就是**精确值**而不是下界。跌停线（-9.9%）比 -5% 更靠近尾部，
    # 所以常出现「跌停数已经准了、dn5 还没扫全」——这种情况也要用，别白扔。
    lp = out.get("last_pct")
    out["sealed_ok"] = bool(lp is not None and lp > -9.9)
    out["dom_ok"] = bool(lp is not None and lp > -5)
    if out.get("worst") is not None:
        out["worst"] = round(out["worst"], 2)
    if not out["err"]:
        # 成功：刷新 ts 与 data，清掉错误态。
        out["fails"] = 0
        _DT_XVER.update({"ts": now, "att": now, "err": None, "data": out, "fails": 0})
        return out
    # 失败：只推进 att，保留上次成功的 data，并累计失败次数（诊断用）。
    _DT_XVER.update({"att": now, "err": out["err"],
                     "fails": (_DT_XVER.get("fails") or 0) + 1})
    # **刚失败这一轮也要拿旧数顶包**（不只是退避期）：ttl 到期后第一次重试失败时，
    # 如果返回空，"上一轮还没问题、这一轮突然没数据"会凭空制造一段空窗，
    # 而手里明明有 2 分钟前的完整结果。顶包并标 stale（无改判权）比留空有用得多。
    d = _DT_XVER["data"]
    if d is not None:
        keep = dict(d)
        keep["err"] = out["err"]
        keep["stale"] = True
        keep["age"] = round(now - _DT_XVER["ts"]) if _DT_XVER["ts"] else None
        return keep
    return out



def _score_m2(zt, zb, dt, prev_pool, breadth):
    """v1 8维度评分的盘中实时版（阈值复用 market_review.config.SCORE_CARD）。"""
    from market_review import config as v1cfg
    C = v1cfg.SCORE_CARD
    items = []

    def add(name, got, note):
        items.append({"name": name, "got": round(got, 1),
                      "max": C[name]["max"], "note": note})

    lu = len(zt) if zt is not None else None
    # 1 涨停规模 15
    c = C["涨停规模"]
    if lu is not None:
        if lu >= c["full"]:
            add("涨停规模", c["max"], f"涨停{lu}家（≥{c['full']}进攻线）")
        elif lu >= c["half"]:
            add("涨停规模", c["max"] * 0.5, f"涨停{lu}家（{c['half']}-{c['full']-1}震荡区）")
        elif lu >= c["zero"]:
            add("涨停规模", c["max"] * 0.2, f"涨停{lu}家（偏冷）")
        else:
            add("涨停规模", 0, f"涨停{lu}家（<{c['zero']}冰点）")
    else:
        add("涨停规模", 0, "涨停池缺失")
    # 2 连板梯队 10
    c = C["连板梯队"]
    ladder = {}
    if zt:
        for p in zt:
            ladder.setdefault(int(p.get("lbc") or 1), []).append(p)
    mb = max(ladder) if ladder else 0
    high3 = sum(len(v) for k, v in ladder.items() if k >= 3)
    if mb >= c["full_boards"] and high3 >= c["full_count"]:
        add("连板梯队", c["max"], f"最高{mb}板，3板+{high3}家（梯队完整）")
    elif mb >= c["half_boards"]:
        add("连板梯队", c["max"] * 0.5, f"最高{mb}板，3板+{high3}家")
    else:
        add("连板梯队", 0, f"最高{mb}板（高度不足）")
    # 3 封板质量 10（真实炸板率 = 炸板/(涨停+炸板)）
    c = C["封板质量"]
    zbn = len(zb) if zb is not None else None
    seal_rate = round(100.0 * lu / (lu + zbn), 1) if lu and zbn is not None and lu + zbn else None
    if zbn is None:
        add("封板质量", 0, "炸板池缺失")
    elif seal_rate is not None and seal_rate >= 100 - c["full_zhaban"]:
        add("封板质量", c["max"], f"封板率{seal_rate}%（健康）")
    elif seal_rate is not None and seal_rate >= 100 - c["zero_zhaban"]:
        add("封板质量", c["max"] * 0.4, f"封板率{seal_rate}%（警戒）")
    else:
        add("封板质量", 0, f"封板率{seal_rate}%（退潮区）")
    # 4 接力溢价 10（昨日涨停池今日平均涨跌幅）
    c = C["接力溢价"]
    avg = None
    if prev_pool:
        try:
            avg = sum(float(p.get("zdp") or 0) for p in prev_pool) / len(prev_pool)
        except Exception:
            avg = None
    if avg is None:
        add("接力溢价", 0, "昨日池缺失")
    elif avg > c["full_pct"]:
        add("接力溢价", c["max"], f"昨日涨停今日均{avg:+.2f}%（接力强）")
    elif avg > c["zero_pct"]:
        add("接力溢价", c["max"] * 0.5, f"昨日涨停今日均{avg:+.2f}%")
    else:
        add("接力溢价", 0, f"昨日涨停今日均{avg:+.2f}%（接力亏损）")
    # 5 市场宽度 15
    c = C["市场宽度"]
    if breadth and breadth["down"]:
        ratio = breadth["up"] / breadth["down"]
        if ratio >= c["full_ratio"]:
            add("市场宽度", c["max"], f"涨跌比{ratio:.2f}:1，5%+涨{breadth['up5']}家（普涨）")
        elif ratio >= 1.0:
            add("市场宽度", c["max"] * 0.5, f"涨跌比{ratio:.2f}:1（分化）")
        else:
            add("市场宽度", 0, f"涨跌比{ratio:.2f}:1（普跌）")
    else:
        add("市场宽度", 0, "宽度数据缺失")
    # 6 指数与权重 15（复用模块1数据）
    c = C["指数与权重"]
    m1i = (STATE.get("modules", {}).get("m1") or {}).get("indices") or {}
    p300 = (m1i.get("沪深300") or {}).get("pct")
    p1000 = (m1i.get("中证1000") or {}).get("pct")
    if p300 is not None and p1000 is not None:
        if p300 > 0 and p1000 > 0:
            add("指数与权重", c["max"], f"300 {p300:+.2f}% / 1000 {p1000:+.2f}%（双多）")
        elif p300 < 0 and p1000 < 0:
            add("指数与权重", 0, f"300 {p300:+.2f}% / 1000 {p1000:+.2f}%（双空）")
        else:
            add("指数与权重", c["max"] * 0.5, f"300 {p300:+.2f}% / 1000 {p1000:+.2f}%（分歧）")
    else:
        add("指数与权重", 0, "指数数据缺失")
    # 7 量能环境 15（复用模块1b全A）
    # **盘中必须用折算后的全天预估**：累计额是「到此刻」的钱，阈值（15000/25000/12000）
    # 是「一整天」的标尺。9:37 累计 1340 亿直接比 12000 → 判「地量」0 分，
    # 而同一时刻模块 1b 已经算出 ratio 1.28 / 预估 2.06 万亿「温和放量」——
    # 同一块屏幕上一半说地量一半说放量。收盘后（hm>=900）才用真实累计。
    c = C["量能环境"]
    lo, hi = c["comfort"]
    m1b = STATE.get("modules", {}).get("m1b") or {}
    amt = m1b.get("today")
    _hm = datetime.now().hour * 60 + datetime.now().minute
    est = None
    if _hm < 900 and m1b.get("forecast"):
        est = float(m1b["forecast"])
        if est > 0:
            amt = est
    tag = "·全天预估" if est else ""
    if not amt:
        add("量能环境", 0, "全A量能缺失")
    elif lo <= amt <= hi:
        add("量能环境", c["max"], f"全A成交{amt:.0f}亿{tag}（舒适区）")
    elif amt < c["low"]:
        add("量能环境", 0, f"全A成交{amt:.0f}亿{tag}（<{c['low']}地量）")
    elif amt > c["crowd"]:
        add("量能环境", c["max"] * 0.3, f"全A成交{amt:.0f}亿{tag}（>{c['crowd']}拥挤）")
    else:
        add("量能环境", c["max"] * 0.6, f"全A成交{amt:.0f}亿{tag}")
    # 8 亏钱效应 10（双口径：真跌停家数 + 跌超主板跌停幅度的深跌股）
    # 跌停主口径 = **封死**（收盘价==跌停价，与通达信/胖刺猬表一致）：
    #   ① 东财跌停池盘中/盘后常返空（实测 2026-10-26 盘后 0 家，真实封死 27），不能当主口径；
    #   ② 新浪宽口径（跌≥限幅-0.1%）会把跌停附近没封死的算进去（同日 38 vs 封死 27，
    #      差额 11 家几乎全是 ST），会高估亏钱效应、把周期档位判重。
    # 宽口径保留为 limit_down_wide 供对照；深跌折算（eff）仍用宽口径家族的 dn 分档。
    c = C["亏钱效应"]
    br = breadth or {}
    ld_sina = br.get("limit_down_ex")          # 封死口径
    ld_wide = br.get("limit_down")             # 宽口径（对照）
    ld_em_pool = len(dt) if dt else None
    # —— 独立第二意见（2026-11-02 加）：东财 clist 尾部扫描 ——
    # 新浪这条腿有个致命失效模式：按涨幅降序翻页，一旦被截断，丢掉的恰好是尾部
    # （最惨那批，全部跌停都在里面），而家数仍能过 5000 闸门 → 假读数被当完整数据。
    # 实测 10:22：新浪报「跌停 1 / dn5=48 / dn7=0」（dn7⊆dn5，48 对 0 本身矛盾），
    # 东财全市场扫描「跌停 17 / dn5=106 / dn7=40」。跌停家数直接决定情绪周期档位，
    # 单源出错等于整条判定链歪掉，必须两源对账。
    em = _em_tail_stat()
    em_stale = bool(em.get("stale"))     # 退避期拿旧结果顶包（见 _em_tail_stat）
    em_age = em.get("age")
    # **stale 只许背书、不许改判**：一个 5 分钟前的跌停数说明不了「此刻」谁对，
    # 拿它覆盖现读数等于用旧错换新错。所以 stale 时封掉它的两项决策权：
    #   ① 不许当主口径来源（em_sealed 置空）；② 它的 worst 不许去否决新浪完整性。
    em_sealed = (em.get("sealed") if (em.get("sealed_ok") and not em_stale)
                 else None)   # 跌停线比 -5% 靠近尾部，常已精确
    em_dn_ok = bool(em.get("dom_ok")) and not em_stale   # ≤-5% 全域扫全了才用它的 dn 档
    # **最深跌幅对账**：全市场最惨那只票，两条腿都应该看到。
    # 新浪只翻到 -4.32% 就"自然结束"（新浪限流时会把中间一段当末页），
    # 它的 tail_pct 就会明显浅于东财看到的 worst——这个不等式是截断的**直接证据**，
    # 比"家数够不够 5000"灵敏得多（实测限流时能凑出 5200 行，家数照样过闸门）。
    _sina_tail = br.get("tail_pct")
    _em_worst = None if em_stale else em.get("worst")
    _tail_ok = (_em_worst is None or _sina_tail is None
                or _sina_tail <= _em_worst + 0.5)
    sina_ok = bool(br.get("ended")) and ld_sina is not None and _tail_ok
    # —— 选择主口径的方向性规则（不是「两边不等就换」）——
    # 东财这条腿的覆盖面**不大于**新浪（clist 的 fs 少一些小众板块），所以：
    #   · 东财 < 新浪：正常，属于范围差异，以新浪为准；
    #   · 东财 > 新浪：**新浪漏了**（截断或板块限幅算错），必须换成东财。
    # 差值只在上界方向有意义；双向容差会把「漏了 18 家」当成「差 18 家」轻轻放过。
    ld_gap = (int(em_sealed) - int(ld_sina)) if (em_sealed is not None and ld_sina is not None) else None
    div = abs(ld_gap) if ld_gap is not None else None
    if em_sealed is not None and (not sina_ok or (ld_gap is not None and ld_gap > 2)):
        ld, ld_src = em_sealed, "eastmoney"
    else:
        ld, ld_src = (ld_sina if ld_sina is not None
                      else (ld_em_pool if ld_em_pool else ld_wide)), "sina"
    # 深跌分档同理（dn5 是最浅的一档，同向判断）
    _dn5_s, _dn5_e = int(br.get("dn5") or 0), int(em.get("dn5") or 0)
    _dn_gap = (_dn5_e - _dn5_s) if em_dn_ok else None
    if em_dn_ok and (not sina_ok or (_dn_gap is not None and _dn_gap > 5)):
        dn5, dn7 = em["dn5"], em["dn7"]
        dn9, dn15 = em["dn9"], em["dn15"]
        dn_src = "eastmoney"
    elif sina_ok:
        # 只有「新浪这一轮确实扫全了」才用它的 dn 档。
        # 注意不能写 `or br.get("total")`：被截断的那一轮 total 也有 5400，
        # 照样会放行，于是「跌停 17 家 + 跌超5% 0 家」这种自相矛盾的读数又回来了。
        dn5, dn7 = br.get("dn5") or 0, br.get("dn7") or 0
        dn9, dn15 = br.get("dn9") or 0, br.get("dn15") or 0
        dn_src = "sina"
    else:
        # 两源都不可信（新浪==None，东财也没扫全）→ 宁可空着。
        # 填 0 比留空更坏：界面上「跌超5% 0 家」看着像「今天没人跌」，
        # 而它其实只是「我没测出来」——这两件事必须长得不一样。
        dn5 = dn7 = dn9 = dn15 = None
        dn_src = None
    dt_xver = {"ld": ld, "ld_src": ld_src,
               "sina_sealed": ld_sina, "em_sealed": em_sealed,
               "sina_wide": ld_wide, "em_wide": em.get("wide") if em_sealed is not None else None,
               "dn5": dn5, "dn_src": dn_src,
               "dn5_sina": br.get("dn5"), "dn5_em": em.get("dn5") if em_dn_ok else None,
               "sina_ended": bool(br.get("ended")), "sina_n": br.get("total"),
               "sina_tail_pct": br.get("tail_pct"),
               "em_n": em.get("n"), "em_last_pct": em.get("last_pct"),
               "em_worst": _em_worst, "tail_ok": _tail_ok,
               "em_sealed_ok": bool(em.get("sealed_ok")), "em_dn_ok": em_dn_ok,
               "em_err": em.get("err"),
               "em_stale": em_stale, "em_age": em_age,
               "em_sealed_stale": em.get("sealed") if em_stale else None,
               "gap": ld_gap, "dn5_gap": _dn_gap, "div": div,
               # 一致 = 新浪已翻完 且 东财这一轮**真的跑过**（stale/失败都不算）且没有多找到
               "ok": bool(sina_ok and not em_stale and ld_gap is not None and ld_gap <= 2
                          and (_dn_gap is None or _dn_gap <= 5)),
               "sealed_names": [f"{n}({p:+.1f}%)" for _, n, p in em.get("sealed_list") or []][:12]}
    # 跌超主板跌停幅（≤-9.9%）但未到本板跌停的深跌股：创业板/科创-10~-20%、北交深跌
    deep = max(0, (dn9 or 0) - (ld or 0)) if dn9 is not None else None
    # 等效跌停家数：真跌停按1家、超主板跌幅未跌停的深跌按半家（同样是亏钱效应）
    eff = (ld or 0) + (deep or 0) * 0.5
    _ds = deep if deep is not None else "—"          # 文案里别把 None 打成 "None"
    _n5 = dn5 if dn5 is not None else "—"
    if ld is None:
        add("亏钱效应", 0, "跌停数据缺失")
    elif ld >= 40 or (dn5 or 0) >= 300:
        add("亏钱效应", 0, f"跌停{ld}家/跌超5%{_n5}家（恐慌扩散）")
    elif eff <= c["full_limitdown"]:
        add("亏钱效应", c["max"], f"跌停{ld}家+跌超主板幅{_ds}家（可控）")
    elif eff <= c["zero_limitdown"]:
        add("亏钱效应", c["max"] * 0.4, f"跌停{ld}家+跌超主板幅{_ds}家（扩散）")
    else:
        add("亏钱效应", 0, f"跌停{ld}家+跌超主板幅{_ds}家（扩散严重）")

    total = round(sum(i["got"] for i in items), 1)
    rating, cap, action = "防守", "0-1成", "只记录不动手"
    for floor, level, cp, act in v1cfg.RATINGS:
        if total >= floor:
            rating, cap, action = level, cp, act
            break

    # —— 炸板结构（V4.2）：不只是一个家数，要看「炸在哪个行业、是不是尾盘炸」——
    try:
        _hm = datetime.now().hour * 60 + datetime.now().minute
        zb_prof = BD.zb_profile(_zb_rows_of(zb), lu, _hm, cats_of=_cats_of)
    except Exception as e:
        print(f"[m2] 炸板结构异常: {e}", flush=True)
        zb_prof = {"n": zbn, "rate": None, "verdict": "炸板结构计算失败", "focus": []}

    # —— 市值结构（V4.2）：小票主导还是大票主导 ——
    # 用户问的是「市场到底炒什么东西」，只看一个合并口径不够，要拆三层：
    #   · 涨停池   = 今天**封住板**的是什么体量
    #   · 连板(≥2) = 资金愿意**接力**的是什么体量（滤掉一日游）
    #   · 涨幅榜20 = 今天**最猛**的是什么体量（含 20cm 未封板）
    # 三者经常不同（实测 2026-10-27：涨停池超额1.64倍中盘、连板2.72倍更偏中盘、
    # 涨幅榜反而小盘1.53倍且 100% 是 ≤50 亿）——「最猛的」和「能接力的」不是一批票。
    # base 用全市场存量分档（_sina_breadth 翻页时顺便统计），拿不到传 None 退化为涨幅排序。
    cap_strong = None
    try:
        def _sub(items, label, noun):
            cur = BD.cap_profile(items)
            d = BD.cap_dominance(cur, _BREADTH_CACHE.get("cap"))
            d["label"] = label
            d["base_ok"] = bool(_BREADTH_CACHE.get("cap"))
            d["median_cap"] = (cur.get("_all") or {}).get("median_cap")
            if d["base_ok"]:
                d["text"] = BD.cap_text(d, noun=noun)
            else:
                # 没有存量基准就算不出超额倍数，不说「均衡」（那是在假装算过）
                _med = d.get("median_cap")
                d["text"] = (f"{noun}票中位市值{_med:.0f}亿（基准缺失，不判主导）"
                             if _med else "基准缺失，暂不判主导")
            return d
        _zt_items = _zt_cap_items(zt)                       # 纯涨停池
        _top_items = _zt_cap_items(None, _BREADTH_CACHE.get("top"))   # 纯涨幅榜前20
        _high_items = [it for it, p in zip(_zt_items, (zt or []))
                       if int(p.get("lbc") or 1) >= 2]
        cap_strong = {
            "zt": _sub(_zt_items, "涨停池", "涨停"),
            "high": _sub(_high_items, "连板(≥2板)", "连板") if _high_items else None,
            "top": _sub(_top_items, "涨幅榜前20", "上榜") if _top_items else None,
        }
    except Exception as e:
        print(f"[m2] 市值结构异常: {e}", flush=True)
        cap_strong = None
    # m2.cap 直接引用「涨停池」那一档，不另算一份——两份算同一件事必然有一天漂移。
    cap_dom = ((cap_strong or {}).get("zt")
               or {"rows": [], "lead": None, "mode": "未知",
                   "text": "市值结构计算失败", "base_ok": False})

    return {"total": total, "rating": rating, "cap": cap, "action": action,
            "items": items, "ladder": ladder, "seal_rate": seal_rate,
            "premium": round(avg, 2) if avg is not None else None,
            "limit_up": lu, "limit_down": ld, "limit_down_wide": ld_wide,
            "limit_up_ex": (br or {}).get("limit_up_ex"), "zhaban": zbn,
            "dn5": dn5, "dn7": dn7, "dn9": dn9, "dn15": dn15,
            "deep_dn": deep, "eff_limitdown": round(eff, 1),
            "dt_xver": dt_xver,     # 跌停/深跌两源对账（新浪 breadth ↔ 东财 clist 尾部）
            "zb": zb_prof,          # 炸板结构（清单/行业聚合/时点/集中判定）
            "cap": cap,             # 建议仓位（字符串，如「3成」）——前端 t2_cap 用
            "cap_dom": cap_dom,     # 市值结构（分档/主导/超额倍数）——前端 t2_capx 用
            "cap_strong": cap_strong,   # 强势股方向（涨停池 / 连板 / 涨幅榜 三拆）
            "breadth": ({"up": br.get("up"), "down": br.get("down"), "flat": br.get("flat"),
                         "total": br.get("total"), "up5": br.get("up5")} if br else None)}


def _ladder_verdict(ladder):
    """梯队完整性判定（淘股吧321口径）：主线初期/梯队断层/孤票/首板群。"""
    if not ladder:
        return "无梯队", "dim"
    mb = max(ladder)
    has_1 = len(ladder.get(1, []))
    has_2 = len(ladder.get(2, []))
    if mb >= 3 and has_2 and has_1 >= 3:
        return "321完整·主线初期", "hot"
    if mb >= 3 and (not has_2 or has_1 < 3):
        return "梯队断层", "warn"
    if mb == 2 and has_2 >= 2 and has_1:
        return "2板梯队", "ok"
    if mb == 2:
        return "2板孤军", "warn"
    return "首板群", "dim"


def _hot_lines(ladder):
    """行业聚类 → 主线候选：板块涨停≥3家 且 板块内最高连板≥2。"""
    from collections import Counter, defaultdict
    ind = defaultdict(list)
    # ladder 里的原始票带 hybk
    return ind


def _if_then(m2):
    """实时 IF-THEN 预警（红字）与机会提示（金色）。"""
    rows = []
    sr, avg, lu, mb = m2["seal_rate"], m2["premium"], m2["limit_up"], \
        max(m2["ladder"]) if m2["ladder"] else 0
    zbn = m2["zhaban"]
    if sr is not None and sr < SEAL_RATE_EBB:
        rows.append(("warn", f"IF 封板率{sr}%<{SEAL_RATE_EBB:.0f}% → 退潮信号，禁接力只处理持仓"))
    if avg is not None and avg < -1:
        rows.append(("warn", f"IF 连板溢价{avg:+.2f}%<−1% → 连板生态破裂，涨停数再高也是假温度"))
    if lu is not None and lu < 40:
        rows.append(("warn", f"IF 涨停{lu}家<40 → 冰点模式：只记录不动手，等亏钱效应收窄"))
    if mb <= 2:
        rows.append(("warn", f"IF 最高板{mb}≤2 → 高度不足，无龙头博弈环境"))
    if sr is not None and sr >= SEAL_RATE_BOOM and avg is not None and avg > PREMIUM_BOOM:
        rows.append(("hot", f"IF 封板率{sr}%≥70% 且 溢价{avg:+.2f}%>+2% → 情绪主升期特征，聚焦主线龙头"))
    if lu is not None and lu >= 60:
        rows.append(("ok", f"IF 涨停{lu}家≥60 → 进攻线达标"))
    # 亏钱效应侧（跌停 + 跌超主板跌停幅度的深跌）
    ld, d5 = m2.get("limit_down"), m2.get("dn5")
    if ld is not None and ld >= 20:
        rows.append(("warn", f"IF 跌停{ld}家≥20 → 亏钱效应扩散，禁止打板/接力"))
    if d5 and d5 >= 150:
        rows.append(("warn", f"IF 跌超5%达{d5}家 → 系统性杀跌，只减不加"))
    return rows


_ARCH_PATH = ROOT / "gator_v2" / "data" / "daily_archive.json"


def _archive_daily(ds: str, m2: dict):
    """每日收盘档案（15:00后写一次/天）：情绪分+梯队+题材线快照。"""
    now = datetime.now()
    if now.hour < 15 or now.hour >= 23:
        return   # 仅15:00-23:00间写当日档案（收盘后池数据已定型）
    arch = {}
    try:
        arch = json.loads(_ARCH_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    if ds in arch:
        return   # 当日已存
    m25 = STATE.get("modules", {}).get("m25") or {}
    # 各行业首板家数（次日判断"新集群"的基线）
    hy_first = {}
    try:
        for r in _zt_rows():
            if r["first_board"]:
                hy_first[r["hy"]] = hy_first.get(r["hy"], 0) + 1
    except Exception:
        pass
    arch[ds] = {
        "ts": time.time(),
        "hy_first": [{"hy": k, "n": v} for k, v in hy_first.items()],
        "total": m2.get("total"), "rating": m2.get("rating"), "cycle": m2.get("cycle"),
        "limit_up": m2.get("limit_up"), "limit_down": m2.get("limit_down"),
        "dn5": m2.get("dn5"), "dn9": m2.get("dn9"), "deep_dn": m2.get("deep_dn"),
        "seal_rate": m2.get("seal_rate"), "premium": m2.get("premium"),
        "ladder": {r["boards"]: r["count"] for r in m2.get("ladder_rows", [])},
        "sub_ladder": m2.get("sub_ladder"),
        "ladder_verdict": m2.get("ladder_verdict"),
        "themes": [{"theme": c["theme"], "zt_n": c["zt_n"], "strong_n": c["strong_n"],
                    "max_board": c["max_board"], "leader": (c.get("leader") or {}).get("name"),
                    "subs": c.get("subs")} for c in m25.get("cards", [])[:15]],
    }
    _ARCH_PATH.parent.mkdir(exist_ok=True)
    tmp = _ARCH_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(arch, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_ARCH_PATH)
    print(f"[archive] {ds} 已存档", flush=True)


_M2_SEQ = {"n": 0}   # m2 已完成轮次（服务重启归零）。复盘就绪门用它排除冷启动首轮。

# 东财涨停池「上一交易日基线」：盘前东财会对 date=今天 原样回吐上一交易日的池子
# （实测 2026-11-02 08:0x，ZT(11-02) 与 ZT(10-30) 47 家代码 md5 完全一致）。
# 盘前第一轮把这批代码记成基线，之后每轮比对：
#   代码集 == 基线 → 还是昨天那批（今日尚未建池）→ m2/m27 必须标 data_day=上一交易日
#   代码集 != 基线 → 今日真实池已生成 → 基线作废，恢复正常展示
# 这样开盘头几分钟「今日 0 涨停、东财退回昨天」也不会被误当成今日盘面。
_ZT_BASE = {"day": None, "codes": None, "pre": False}


def _m2_premarket(zt=None):
    """盘前/竞价温度卡（只读）：取 90 日情绪档案里**上一交易日 15:00 的收工分**。

    为什么不用东财「今日池」现算：盘前东财池要么为空、要么回吐上一交易日，
    而「回吐池 + 没有宽度数据」算出来的分和收盘算出来的东西根本不是一回事——
    实测 2026-11-02 08:4x 用回吐池算得 12.0 分（退潮），而 10-30 收盘档案是 43.5 分。
    用户盘前要的是「昨天收工时情绪在什么位置」，不是早上重新估一个数。

    **竞价期（9:25~9:30）同样走这里**：9:25 撮合完东财确实开始建今日池（实测 9 家竞价
    涨停），但这个池子只是「开盘瞬间的一批一字板」，而 `SCORE_CARD` 的阈值（涨停规模
    full/half/zero、封板率、宽度）全是**收盘时点**标定的。拿 9 家去套「冰点」阈值，
    温度会瞬间掉到谷底，用户看到的就是「竞价结束数据不准」。所以竞价期只把
    「已有 N 家竞价涨停」当作参考写进 note，评分仍沿用上一交易日收盘分。

    返回的字典带 `premarket=True`：复盘就绪门据此拒绝拿它当今日截面。
    """
    try:
        hs = _hist_load()
    except Exception:
        return None
    days = sorted(d for d, v in hs.items()
                  if isinstance(v, dict) and not v.get("partial")
                  and v.get("score") is not None)
    if not days:
        return None
    last = days[-1]
    score = round(float(hs[last]["score"]), 1)
    try:
        from market_review import config as v1cfg
        rating, cap, action = "防守", "0-1成", "只记录不动手"
        for floor, level, cp, act in v1cfg.RATINGS:
            if score >= floor:
                rating, cap, action = level, cp, act
                break
    except Exception:
        rating, cap, action = None, None, None
    prev = days[-2] if len(days) > 1 else None
    # —— 池子非空，但它是**今天竞价那批**还是**上一交易日回吐**？——
    # 9:25 撮合之前，东财对 `date=今天` 只会原样回吐上一交易日的池子
    # （实测 08:0x 与 10-30 的 ZT 代码 md5 全同）。如果这时把 47 家写成
    # 「竞价涨停 47 家」，就是把昨天的一字板冒充今天的竞价结果——
    # 和 v5.3 那批「昨天的数当今天」是同一类错，只是换了个字段。
    _hm = datetime.now().hour * 60 + datetime.now().minute
    zt_n = len(zt) if (zt and _hm >= 565) else 0
    if zt_n:
        _nm = "/".join((p.get("n") or "")[:4] for p in zt[:5])
        note = (f"❄ 集合竞价已撮合：{zt_n} 家竞价涨停（{_nm}）。"
                f"温度/梯队/封板率/宽度均为**收盘时点**标定的阈值，9:30 前不下结论——"
                f"此处仍是上一交易日（{last}）**收盘**情绪 {score} 分，开盘后自动切今日实时。")
        pre_note = f"竞价 {zt_n} 家涨停"
    elif 555 <= _hm < 565:
        note = (f"⏳ 集合竞价撮合中（9:25 出结果）：此刻东财池仍是上一交易日回吐的那批，"
                f"不当作今日竞价涨停。此处为上一交易日（{last}）**收盘**情绪 {score} 分。")
        pre_note = None
    else:
        note = (f"盘前：今日涨停池尚未建立（东财 ZT/ZB/DT 均为 0）。"
                f"此处为上一交易日（{last}）**收盘**情绪 {score} 分，"
                f"开盘后自动切回今日实时评分。")
        pre_note = None
    if prev is not None:
        d = round(score - float(hs[prev]["score"]), 1)
        note += f"较前一日（{prev}）{'+' if d > 0 else ''}{d} 分。"
    return {"premarket": True, "pool_stale": True, "data_day": last,
            "total": score, "rating": rating, "cap": cap, "action": action,
            "cycle": None, "note": note, "pre_note": pre_note,
            "auction_n": zt_n or None,
            "prev_day": prev,
            "prev_score": round(float(hs[prev]["score"]), 1) if prev else None}


def m2_loop():
    """每30s：东财四池 + 新浪宽度(60s缓存) → 8维度评分 + 梯队 + 周期标签 + 体温单。"""
    from datetime import date
    last_temp_ts = 0.0
    while True:
        try:
            ds = date.today().strftime("%Y%m%d")
            zt = _em_pool("ZT", ds)
            # 盘前/竞价闸门（9:30 前）：一律只读上一交易日收盘分，**不评分**。
            # 旧闸门写的是 `not zt and hm < 570`，只在池子为空时才拦——于是 9:25 竞价
            # 一撮合、池子里冒出 9 家一字板，闸门就放行了，拿 9 家去套收盘阈值
            # （涨停规模 zero=25 家）直接把「涨停规模」打成 0 分。2026-11-02 09:29
            # 实测就是这样：温度 57.5 分 / 涨停 9 家 / 标成「震荡观望」，而按阈值
            # 这一项该是 0 分——自相矛盾的读数，用户当即反馈「数据有些不准确」。
            # 结论：**时点比数据重要**，9:30 前的池子只作参考（写进 note），不参与评分。
            hm_now = datetime.now().hour * 60 + datetime.now().minute
            if hm_now < 570:
                # 盘前今日涨停池为空是**正常**的（东财还没建池，实测 08:5x 四池
                # 里 ZT/ZB/DT 全是 0）。但不能让温度卡空着——三层过滤第一层就是
                # 「现在处在什么情绪位置」，盘前最该看的就是昨天收工时的情绪。
                # 若池子非空（9:25 竞价撮合后会出现 N 家一字板），那是**今日**的池子，
                # 记下来当基线用：9:30 后若代码集与它一字不差，说明东财还没换日。
                if zt:
                    _ZT_BASE["day"] = (AUX.get("999999.SH") or {}).get("bar_day")
                    _ZT_BASE["codes"] = {str(p.get("c")) for p in zt}
                    # 只有 **9:25 之前**抓到的池子才可能是「上一交易日回吐」。
                    # 9:25~9:30 抓到的已经是今日竞价涨停，拿它当 stale 基线会反过来
                    # 把今天的池子标成昨天（这就是「9:27 标 data_day=20261030」的另一种写法）。
                    _ZT_BASE["pre"] = hm_now < 565
                _pm = _m2_premarket(zt)
                if _pm:
                    with LOCK:
                        STATE["modules"]["m2"] = _pm
                        STATE["sources"]["m2"] = "hist"
                time.sleep(30)
                continue
            zb = _em_pool("ZB", ds)
            dt = _em_pool("DT", ds)
            prev = _em_pool("YesterdayZT", ds)
            # 「池子拉失败(None)」和「今天真的 0 家跌停」是两件事，必须分开记：
            # 前者会让跌停数变 0，进而把「分歧/退潮」判成「启动/发酵」。pool_err 进 m2 供复盘就绪门用。
            pool_err = [k for k, v in (("ZT", zt), ("ZB", zb), ("DT", dt), ("YZT", prev))
                        if v is None]
            if zt is not None:
                breadth = _sina_breadth()
                m2 = _score_m2(zt, zb, dt, prev, breadth)
                m2["pool_err"] = pool_err
                # 东财情绪池在「今日还没建池」时会原样回吐上一交易日的池子——
                # 实测 20261102 08:0x 与 20261030 的 ZT 池代码 md5 完全一致（47 家全同）。
                # 若不识别，盘前就会看到「涨停 47 家 · 温度 12 分 · 退潮」被当成今日盘面，
                # 而这三项恰好是三层过滤第一层（大盘环境）的判据，错了后面全错。
                # 判据见 _ZT_BASE：盘前首次观察即基线，之后比对代码集是否换人。
                # —— 池子属于哪一天：**不能拿「日K是否就绪」当判据** ——
                # 两者是不同事件：TQ 的今日日K要 9:30 才有当日累计量，而东财的
                # 「今日涨停池」在 9:25 集合竞价撮合完就开始建（7 家竞价涨停立刻上榜）。
                # 用 bar_day 判会得到「9:27 池子里 7 家涨停却标成上一交易日」的荒唐结论
                # （2026-11-02 09:27 实测踩到：data_day=20261030 而池子是今天的）。
                # 正确判据：**9:25 之前今日池必然不存在**（东财只能回吐上一交易日），
                # 9:25 之后才用「代码集是否换人」确认东财真的换到今日。
                _zt_c = {str(p.get("c")) for p in (zt or [])}
                pool_stale, data_day = False, _dstr()
                if (_ZT_BASE.get("pre") and _ZT_BASE.get("codes") and _zt_c
                        and _zt_c == _ZT_BASE["codes"]):
                    # 9:30 后仍与「9:25 前的池子」一字不差 → 东财还没换日，按上一交易日标
                    pool_stale, data_day = True, _ZT_BASE["day"]
                else:
                    _ZT_BASE["codes"] = None   # 今日真实池已生成，基线作废
                    _ZT_BASE["pre"] = False
                m2["pool_stale"] = pool_stale
                # 开盘 30 分钟内（9:30~10:00）涨停家数天然还在累积，拿收盘阈值套必然偏冷。
                # 不拦评分（用户要看实时方向），但要在卡上写明「看方向不看绝对值」。
                m2["accumulating"] = bool(570 <= hm_now < 600)
                m2["data_day"] = data_day
                # 梯队金字塔（主轨=连续连板；副轨=断板反包 zttj.days>lbc，几天几板）
                lad_out = []
                for b in sorted(m2["ladder"], reverse=True):
                    ps = sorted(m2["ladder"][b], key=lambda p: -(p.get("fund") or 0))
                    lad_out.append({
                        "boards": b, "count": len(ps),
                        "names": [f"{p.get('n')}({p.get('hybk','')[:4]})" for p in ps[:8]],
                        "funds": [round((p.get("fund") or 0) / 1e8, 2) for p in ps[:8]]})
                m2["ladder_rows"] = lad_out
                m2["ladder_verdict"] = _ladder_verdict(m2["ladder"])
                # —— 副轨：断板反包/趋势票（zttj.days > lbc）——
                sub_rows, seen_codes = [], set()
                for p in zt:
                    tj = p.get("zttj") or {}
                    days, ct = int(tj.get("days") or 0), int(tj.get("ct") or 0)
                    if days > (p.get("lbc") or 1) and ct >= 2 and p["c"] not in seen_codes:
                        seen_codes.add(p["c"])
                        ratio = days / ct if ct else 0
                        tier = "紧密" if ratio <= 1.5 else "反包" if ratio <= 2.2 else "老妖"
                        sub_rows.append({
                            "label": f"{days}天{ct}板", "tier": tier, "code": p["c"],
                            "name": p.get("n"), "fund_yi": round((p.get("fund") or 0) / 1e8, 2)})
                sub_rows.sort(key=lambda r: (-int(r["label"].split("天")[1][0]), r["tier"]))
                m2["sub_ladder"] = sub_rows[:10]   # 副轨：几天几板票（断板但在梯队中）
                # —— 辨识度票跟踪（高连板/卡位龙/空间龙）：弱转强·晋级·反包·退潮判定 ——
                prev_by = {p.get("c"): p for p in (prev or [])}
                zhaban_codes = {p.get("c") for p in (zb or [])}
                stars, star_seen = [], set()

                def _star(code, name, label, zdp=None, fund=0.0, extra=""):
                    if code in star_seen:
                        return
                    star_seen.add(code)
                    stars.append({"code": code, "name": name, "label": label,
                                  "zdp": round(zdp, 2) if zdp is not None else None,
                                  "fund_yi": round(fund / 1e8, 2), "tag": extra})

                for p in zt:   # 今日涨停池里的辨识度票
                    tj = p.get("zttj") or {}
                    days, ct = int(tj.get("days") or 0), int(tj.get("ct") or 0)
                    lbc = int(p.get("lbc") or 1)
                    prev_ticket = prev_by.get(p["c"])
                    prev_ylbc = int(prev_ticket.get("ylbc") or 0) if prev_ticket else 0
                    if days > lbc and ct >= 2:            # 断板史→反包确认
                        _star(p["c"], p.get("n"), f"{days}天{ct}板", p.get("zdp"),
                              p.get("fund") or 0, "反包确认")
                    elif prev_ylbc >= 2:                  # 昨日多次烂板今日再板→弱转强（金标）
                        _star(p["c"], p.get("n"), f"{lbc}板", p.get("zdp"),
                              p.get("fund") or 0, "弱转强")
                    elif lbc >= 3:                        # 高连板（空间龙梯队）
                        _star(p["c"], p.get("n"), f"{lbc}板", p.get("zdp"),
                              p.get("fund") or 0, "连板中")
                    elif lbc >= 2:                        # 正常晋级（2进3/1进2）
                        _star(p["c"], p.get("n"), f"{lbc}板", p.get("zdp"),
                              p.get("fund") or 0, "晋级")
                for p in (prev or []):   # 昨日涨停今日断板 → 用昨日池的今日涨幅判定
                    code = p.get("c")
                    tj = p.get("zttj") or {}
                    days, ct = int(tj.get("days") or 0), int(tj.get("ct") or 0)
                    if ct >= 3 and code not in star_seen:  # 只跟踪3板以上的断板票
                        zdp = float(p.get("zdp") or 0)
                        if zdp <= -7:
                            tag = "陨落"
                        elif zdp <= -3:
                            tag = "退潮信号"
                        elif code in zhaban_codes:
                            tag = "今日炸板"
                        elif zdp >= 2:
                            tag = "断板·强承接"
                        else:
                            tag = "断板观察"
                        _star(code, p.get("n"), f"{days}天{ct}板", zdp, 0.0, tag)
                rank = {"弱转强": 0, "反包确认": 1, "连板中": 2, "晋级": 3, "今日炸板": 4,
                        "断板·强承接": 5, "断板观察": 6, "退潮信号": 7, "陨落": 8}
                stars.sort(key=lambda s: rank.get(s["tag"], 9))
                m2["stars"] = stars[:12]
                # 行业主线候选：板块涨停≥3家，板块内最高连板、梯队层数
                from collections import Counter, defaultdict
                byind = defaultdict(list)
                for p in zt:
                    byind[str(p.get("hybk") or "其他")].append(p)
                hot = []
                for ind, ps in byind.items():
                    if len(ps) >= 3:
                        mb_i = max(int(p.get("lbc") or 1) for p in ps)
                        lv = sorted({int(p.get("lbc") or 1) for p in ps}, reverse=True)
                        hot.append({"industry": ind, "count": len(ps), "max_board": mb_i,
                                    "layers": lv, "names": [p.get("n") for p in ps[:6]]})
                hot.sort(key=lambda h: (-h["count"], -h["max_board"]))
                for h in hot:
                    if h["count"] >= 3 and 1 in h["layers"] and 2 in h["layers"] and h["max_board"] >= 3:
                        h["verdict"] = "主线初期·321"
                    elif h["max_board"] >= 2 and len(h["layers"]) >= 2:
                        h["verdict"] = "主线候选"
                    else:
                        h["verdict"] = "首板群·观察"
                m2["hot_lines"] = hot[:5]
                m2["warnings"] = _if_then(m2)
                # 情绪周期标签（胖刺猬口径 + 状态转移约束）：
                # 周期是连续的——昨日还在退潮/冰点区（ICU），今日不可能直接"主升"。
                prev_score = None
                try:
                    _hs = _hist_load()
                    _full = sorted((d, v["score"]) for d, v in _hs.items()
                                   if isinstance(v, dict) and not v.get("partial")
                                   and v.get("score") is not None)
                    if len(_full) >= 2:
                        prev_score = _full[-2][1]     # 昨日（末位是今日）
                except Exception:
                    pass
                sr, avg = m2["seal_rate"], m2["premium"]
                in_low_zone = prev_score is not None and prev_score <= 45
                if in_low_zone and m2["total"] >= 60 and sr is not None and sr >= SEAL_RATE_BOOM:
                    m2["cycle"] = "修复反攻"   # ICU出来的第一天放量反攻：修复而非主升
                elif in_low_zone and sr is not None and sr < SEAL_RATE_EBB:
                    m2["cycle"] = "退潮"
                elif in_low_zone:
                    m2["cycle"] = "修复"
                elif m2["total"] >= 75 and sr is not None and sr >= SEAL_RATE_BOOM:
                    m2["cycle"] = "主升"
                elif sr is not None and sr < SEAL_RATE_EBB:
                    m2["cycle"] = "退潮"
                elif avg is not None and avg < 0:
                    m2["cycle"] = "分歧"
                elif m2["total"] < 40:
                    m2["cycle"] = "冰点"
                else:
                    m2["cycle"] = "震荡"
                if in_low_zone:
                    m2["cycle_note"] = f"昨日情绪{prev_score:.0f}分处低位，周期需连续确认（主升要求昨日≥55分）"
                # 体温单：5min一个点（仅交易时段记录，防盘后/盘前假平点）
                now = time.time()
                if now - last_temp_ts >= 300 and _in_session():
                    TEMP_HIST.append([now, m2["total"]])
                    last_temp_ts = now
                m2["temp_hist"] = list(TEMP_HIST)
                if _REGIME.get("tag"):     # 极值拐点标签（hist_loop 维护，随组装带出）
                    m2["regime"] = dict(_REGIME)
                with LOCK:                 # 原始涨停池交给 hero 引擎做集群扫描
                    _ZT_RAW["ts"] = time.time()
                    _ZT_RAW["pool"] = list(zt or [])
                with LOCK:
                    STATE["modules"]["m2"] = m2
                    STATE["sources"]["m2"] = "eastmoney+sina"
                    _M2_SEQ["n"] += 1     # 完成轮次计数：复盘就绪门要求跑满两轮（见 _review_ready）
                # —— 每日档案埋点（15:00后写一次：情绪分+梯队+题材线，5日持续性档案地基） ——
                try:
                    _archive_daily(ds, m2)
                except Exception as e:
                    print(f"[archive] {e}", flush=True)
        except Exception:
            pass
        time.sleep(30)


# ============ M2.5 主线追踪（AI题材聚合 + 强度票 + 细分扩散） ============
_STRONG_CACHE = {"ts": 0.0, "data": []}
_M25_PROMPT = """你是A股短线题材归类引擎。下面是今日新进涨停池/强度票池的股票清单。
请把每只票归类到题材线，输出TSV文本（每票一行，不要markdown、不要表头、不要解释）：
题材线|细分方向|代码|权重
规则：
1. 题材线必须是市场正在炒作的**具体题材**（如"人形机器人""固态电池""算力租赁"），**禁止"消费""科技""新能源""半导体"这类泛化大筐**；
2. 细分方向尽量具体（如"减速器""灵巧手""PEK材料""丝杠"）；
3. **只输出与题材有直接业务关联的票**：权重1=主业直接相关，0.5=沾边概念；**完全无关的票不要输出任何行**（宁可归"其他"也不要硬塞）；
4. 一票可属多条题材线（每条一行）；
5. 行业字段仅供参考，按市场炒作逻辑归类（例：大业股份行业"通用设备"但属"人形机器人"）；
6. 无法归类的题材线写"其他"；
7. **题材线必须从白名单中选择**（见下），不要自创变体名；
8. 只输出TSV行，格式示例：人形机器人|减速器|688017|1

题材白名单（theme 必须用其中标准名）：
{whitelist}

新涨停票清单（代码|名称|连板|行业|流通市值亿）：
{zt_list}

强度票清单（代码|名称|今日涨幅%，20/30cm未封板）：
{strong_list}

当日市场主要题材线参考（已有归类，供对齐口径，不要重复输出这些老票）：
{context}
"""
_THEME_CACHE_PATH = ROOT / "gator_v2" / "data" / "theme_cache.json"
_WHITELIST_PATH = ROOT / "gator_v2" / "data" / "whitelist.json"


def _load_whitelist() -> dict:
    """{name标准名: [别名...]}，用于题材名归一。"""
    try:
        wl = json.loads(_WHITELIST_PATH.read_text(encoding="utf-8"))
        out = {}
        for t in wl.get("themes", []):
            names = {t["name"], t["id"]} | set(t.get("aliases", []))
            for n in names:
                if n:
                    out[n] = t["name"]
        return out
    except Exception:
        return {}


_THEME_ALIAS = {}


def _norm_theme(theme: str) -> str:
    """题材名归一：别名→标准名；无匹配则返回原名（新题材，进白名单pending）。"""
    if not _THEME_ALIAS:
        globals()["_THEME_ALIAS"] = _load_whitelist()
    return _THEME_ALIAS.get(theme, _THEME_ALIAS.get(theme.strip(), theme))


def _load_theme_cache() -> dict:
    try:
        return json.loads(_THEME_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    try:   # 主文件损坏降级读 .bak（防全票变"新面孔"二次打爆 AI）
        bak = _THEME_CACHE_PATH.with_suffix(".bak")
        if bak.exists():
            d = json.loads(bak.read_text(encoding="utf-8"))
            print(f"[m25] theme_cache 主文件损坏，已回退 .bak（{len(d)}票）", flush=True)
            return d
    except Exception:
        pass
    return {}


def _save_theme_cache(cache: dict):
    """原子写 + 上一版留 .bak，防损坏清零。"""
    try:
        _THEME_CACHE_PATH.parent.mkdir(exist_ok=True)
        tmp = _THEME_CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
        if _THEME_CACHE_PATH.exists():
            _THEME_CACHE_PATH.replace(_THEME_CACHE_PATH.with_suffix(".bak"))
        tmp.replace(_THEME_CACHE_PATH)
    except Exception as e:
        print(f"[m25] cache保存失败: {e}", flush=True)


def _fetch_strong(max_age: float = 120.0):
    """强度票：20cm/30cm票涨幅≥10%未封自身涨停（120s缓存，与AI轮解耦）。"""
    now = time.time()
    if _STRONG_CACHE["data"] and now - _STRONG_CACHE["ts"] < max_age:
        return _STRONG_CACHE["data"]
    UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"}
    out, seen = [], 0
    try:
        for page in range(1, 61):
            url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   "Market_Center.getHQNodeData?page=%d&num=100&sort=changepercent"
                   "&asc=0&node=hs_a&symbol=&_s_r_a=init" % page)
            r = _http().get(url, headers=UA, timeout=15)
            items = r.json()
            if not items:
                break
            for it in items:
                name = it.get("name", "")
                sym = it.get("symbol", "").lower()
                if name.startswith(("N", "C")) and len(name) <= 4:
                    continue
                try:
                    pct = float(it.get("changepercent", 0) or 0)
                except ValueError:
                    continue
                is_2030 = sym.startswith(("sz30", "sh68", "bj"))
                lim = 30.0 if sym.startswith("bj") else 20.0 if sym.startswith(("sz30", "sh68")) else 10.0
                if is_2030 and pct >= 10.0 and pct < lim - 0.1:
                    out.append({"code": it.get("code", ""), "name": name, "pct": pct})
                seen += 1
            if seen >= 5500:
                break
        if out or seen > 1000:
            _STRONG_CACHE.update({"ts": now, "data": out})
    except Exception:
        pass
    return _STRONG_CACHE["data"]


def _theme_diff(cards, ds: str):
    """扩散度状态机：今日主线卡 vs 昨日档案环比 → 生命周期标签。
    口径：涨停数↑或细分↑=扩散；涨停↓且高度↑=缩容聚焦；涨停↓且高度↓=退潮。"""
    prev = {}
    try:
        arch = json.loads(_ARCH_PATH.read_text(encoding="utf-8"))
        # 取最近一个非今日的档案日
        for d in sorted(arch.keys(), reverse=True):
            if d != ds and isinstance(arch[d].get("themes"), list):
                for t in arch[d]["themes"]:
                    if isinstance(t, dict) and t.get("theme"):
                        prev[_norm_theme(t["theme"])] = t
                break
    except Exception:
        return cards
    for c in cards:
        p = prev.get(_norm_theme(c["theme"]))
        if not p:
            c["diff"] = {"tag": "新面孔", "note": "昨日无此线"}
            continue
        zt0, zt1 = p.get("zt_n") or 0, c["zt_n"]
        sub0, sub1 = len(p.get("subs") or {}), len(c.get("subs") or {})
        mb0, mb1 = p.get("max_board") or 0, c["max_board"]
        if zt1 > zt0 or sub1 > sub0:
            tag, note = "扩散↑", f"昨日涨停{zt0}→{zt1}，细分{sub0}→{sub1}"
        elif zt1 < zt0 and mb1 > mb0:
            tag, note = "缩容聚焦", f"涨停{zt0}→{zt1}但高度{mb0}→{mb1}板，资金集中龙头"
        elif zt1 < zt0 and mb1 < mb0:
            tag, note = "退潮↓", f"涨停{zt0}→{zt1}，高度{mb0}→{mb1}板"
        elif zt1 < zt0:
            tag, note = "收敛→", f"涨停{zt0}→{zt1}，高度维持{mb1}板"
        elif mb1 > mb0:
            tag, note = "高度上行", f"涨停数持平{zt1}，高度{mb0}→{mb1}板"
        else:
            tag, note = "持续→", f"涨停{zt1}/高度{mb1}板与昨日持平"
        c["diff"] = {"tag": tag, "note": note,
                     "leader_prev": p.get("leader") or ""}
    return cards


def m25_loop():
    """每5min：涨停池+强度票 → 缓存已固化归类，新面孔增量问AI → 主线卡片。
    theme_cache.json: {code: [{"theme","sub","weight"}]}，归类随时间累积稳定。"""
    from datetime import date
    while True:
        try:
            if not in_trading_hours() and datetime.now().hour < 9:
                time.sleep(60)      # 盘前空闲期不空转（收盘后仍允许跑当日数据）
            # AI 失败冷却：30min 内跳过归类（防同批票反复打大 prompt）
            if _AI_FAIL["ts"] and time.time() - _AI_FAIL["ts"] < _AI_FAIL["cooldown"]:
                with LOCK:
                    STATE["sources"]["m25"] = (f"AI冷却中({int((_AI_FAIL['cooldown'] - (time.time() - _AI_FAIL['ts'])) / 60)}min)"
                                               + _AI_FAIL["why"])
                time.sleep(60)
                continue
            ds = date.today().strftime("%Y%m%d")
            zt = _em_pool("ZT", ds) or []
            strong = _fetch_strong()
            if zt:
                stock_meta = {}
                for p in zt:
                    stock_meta[p["c"]] = {"name": p["n"], "boards": int(p.get("lbc") or 1),
                                          "hybk": str(p.get("hybk") or ""), "is_zt": True,
                                          "fund": float(p.get("fund") or 0),
                                          "ltsz_yi": round((p.get("ltsz") or 0) / 1e8, 1),
                                          "zttj_ct": int((p.get("zttj") or {}).get("ct") or 0),
                                          "hs": float(p.get("hs") or 0)}
                for s in strong:
                    if s["code"] in stock_meta:   # 快照竞态：已封板票以涨停池为准
                        continue
                    stock_meta[s["code"]] = {"name": s["name"], "boards": 0, "hybk": "",
                                             "is_zt": False, "fund": 0, "ltsz_yi": 0,
                                             "pct": s["pct"]}
                cache = _load_theme_cache()
                new_codes = [c for c in stock_meta if c not in cache]
                # —— 增量：只问新面孔（涨停票与强度票分区输入） ——
                if new_codes:
                    zt_lines = "\n".join(
                        f"{c}|{stock_meta[c]['name']}|{stock_meta[c]['boards']}板|"
                        f"{stock_meta[c]['hybk']}|{stock_meta[c]['ltsz_yi']}"
                        for c in new_codes if stock_meta[c]["is_zt"])
                    st_lines = "\n".join(
                        f"{c}|{stock_meta[c]['name']}|强度{stock_meta[c].get('pct',0)}%"
                        for c in new_codes if not stock_meta[c]["is_zt"])
                    # 口径上下文：现有题材线清单
                    known = sorted({_norm_theme(t["theme"]) for tags in cache.values() for t in tags})
                    wl = _load_whitelist()
                    wl_names = "、".join(sorted(wl.values())) or "（白名单缺失，按市场通用叫法）"
                    prompt = (_M25_PROMPT.replace("{zt_list}", zt_lines or "（无）")
                              .replace("{strong_list}", st_lines or "（无）")
                              .replace("{context}", "、".join(known) or "（首批）")
                              .replace("{whitelist}", wl_names))
                    # 模型 failover：1号失败自动切2号（config.ai.models 列表），
                    # 全失败 → 30min 冷却。import 移入循环内（防线程静默死亡）。
                    from gator_watch.ai_client import AgnesClient
                    cfg_ai = load_config().get("ai", {})
                    models = list(cfg_ai.get("models") or [cfg_ai.get("model")])
                    resp, used_model, ai_err = None, None, ""
                    for mi, mname in enumerate(models):
                        if not mname:
                            continue
                        cli = AgnesClient(load_config())
                        cli.max_tokens = 65536    # 用户指定：输入256K/输出64K规格
                        cli.timeout = 300
                        cli.system_prompt = ("你是A股题材归类引擎，只输出TSV，不解释。"
                                             "熟悉A股短线题材炒作（淘股吧口径），按市场实际炒作逻辑归类。")
                        cli.model = mname
                        resp = cli.chat(prompt, use_history=False, temperature=0.1)
                        used_model = mname
                        if not resp.startswith("[AI接口异常]"):
                            break
                        ai_err = resp[8:60]
                        print(f"[m25] 模型{mi + 1}({mname})失败: {ai_err}", flush=True)
                    _ok = 0
                    if resp is None or resp.startswith("[AI接口异常]"):
                        _AI_FAIL["ts"] = time.time()
                        _AI_FAIL["why"] = f":{ai_err}"
                        print(f"[m25] AI全模型失败，冷却{_AI_FAIL['cooldown'] / 60:.0f}min，"
                              f"本轮{len(new_codes)}票未归类", flush=True)
                        with LOCK:   # 失败可见：写入STATE，前端可显示
                            STATE["sources"]["m25"] = "AI失败:" + (ai_err or "unknown")
                    else:
                        _AI_FAIL["ts"] = 0.0
                        _AI_FAIL["why"] = ""
                        for line in resp.strip().splitlines():
                            parts = [x.strip() for x in line.split("|")]
                            if len(parts) != 4 or not parts[2].isdigit():
                                continue
                            theme, sub, code = parts[0], parts[1], parts[2]
                            try:
                                w = float(parts[3])
                            except ValueError:
                                w = 1.0
                            if w < 0.5 or code not in stock_meta:
                                continue
                            theme, sub = _norm_theme(theme), sub.strip()
                            tags = cache.setdefault(code, [])
                            if not any(t["theme"] == theme and t["sub"] == sub for t in tags):
                                tags.append({"theme": theme, "sub": sub, "weight": w})
                                _ok += 1
                        # 已询问占位：AI未归类的票记空标签，防永久重发
                        for c in new_codes:
                            cache.setdefault(c, [])
                        _save_theme_cache(cache)
                        print(f"[m25] 增量归类: 新票{len(new_codes)} 成功{_ok}票", flush=True)
                # —— 卡片聚合：全部今日在池票 × 缓存归类（同票同线多sub取最高权重，防重复计数） ——
                themes = {}
                for code, meta in stock_meta.items():
                    best_by_theme = {}
                    for t in cache.get(code, []):
                        if code not in best_by_theme or t["weight"] > best_by_theme[code]["weight"]:
                            best_by_theme[code] = t
                    for t in best_by_theme.values():
                        themes.setdefault(t["theme"], []).append(
                            {"code": code, **meta, "sub": t["sub"], "weight": t["weight"]})
                # —— 同义题材线归并：短线名被长线名包含时并入（机器人→人形机器人） ——
                tnames = sorted(themes.keys(), key=len)
                for i, short in enumerate(tnames):
                    for long in tnames[i + 1:]:
                        if short != long and short in long:
                            themes[long].extend(themes.pop(short))
                            break
                # —— 角色定位（梯队专家规则表，纯池字段版） ——
                _max_ct = max((s.get("zttj_ct") or 0) for s in stock_meta.values()
                              if s.get("is_zt")) or 0
                _top_theme, _best = "", (-1, -1)
                for tn, stks in themes.items():
                    if tn == "其他":
                        continue
                    _ztks = [s for s in stks if s.get("is_zt") and s["weight"] >= 1]
                    if not _ztks:
                        continue
                    mct = max((s.get("zttj_ct") or s["boards"]) for s in _ztks)
                    n = len(_ztks)
                    if mct > _best[0] or (mct == _best[0] and n > _best[1]):
                        _best, _top_theme = (mct, n), tn

                def _role(s, top_theme):
                    if not s.get("is_zt"):
                        return ""   # 强度票无流通市值/连板字段，进角色表会恒判"低吸补涨"误导接力
                    ct0, ltsz = s.get("zttj_ct") or s["boards"], s.get("ltsz_yi") or 0
                    hs, fund = s.get("hs") or 0, s.get("fund") or 0
                    seal_pct = fund / (ltsz * 1e8) * 100 if ltsz else 0
                    if tname == top_theme and ct0 >= _max_ct and seal_pct >= 1:
                        return "总龙头"
                    if ltsz >= 150 and s["boards"] >= 2 and 4 <= hs <= 20:
                        return "中军"
                    if s["boards"] <= 2 and ltsz < 80:
                        return "低吸补涨"
                    return "跟风观察"

                cards = []
                for tname, stocks in themes.items():
                    if tname == "其他" or len(stocks) < 2:
                        continue
                    zts = [s for s in stocks if s["is_zt"] and s["weight"] >= 1]
                    sts = [s for s in stocks if not s["is_zt"] and s["weight"] >= 1]
                    if not zts and not sts:
                        continue
                    boards = [s["boards"] for s in zts]
                    mb = max(boards) if boards else 0
                    leader = max(zts, key=lambda s: (s["boards"], s["fund"])) if zts else None
                    subs = {}
                    for s in stocks:
                        if s["weight"] >= 1 and s["sub"]:
                            subs[s["sub"]] = subs.get(s["sub"], 0) + 1
                    for s in stocks:
                        s["role"] = _role(s, _top_theme)
                    role_stat = {}
                    for s in zts:
                        role_stat[s["role"]] = role_stat.get(s["role"], 0) + 1
                    cards.append({
                        "theme": tname, "zt_n": len(zts), "strong_n": len(sts),
                        "max_board": mb, "role_stat": role_stat,
                        "ladder": {str(b): sum(1 for x in zts if x["boards"] == b)
                                   for b in sorted(set(boards), reverse=True)},
                        "leader": {"name": leader["name"], "boards": leader["boards"],
                                   "role": leader.get("role", ""),
                                   "ltsz_yi": leader["ltsz_yi"],
                                   "fund_yi": round(leader["fund"] / 1e8, 2)} if leader else None,
                        "subs": dict(sorted(subs.items(), key=lambda kv: -kv[1])[:6]),
                        "stocks": [{"code": s["code"], "name": s["name"],
                                    "boards": s["boards"], "sub": s["sub"],
                                    "role": s.get("role", ""),
                                    "is_zt": s["is_zt"], "weight": s["weight"]}
                                   for s in sorted(stocks, key=lambda x: -x["weight"])][:40]})
                cards = _theme_diff(cards, ds)   # 扩散度状态机：环比昨日档案
                cards.sort(key=lambda c: (-c["zt_n"], -c["strong_n"], -c["max_board"]))
                out = {"cards": cards, "zt_total": len(zt), "strong_total": len(strong),
                       "new_today": len(new_codes), "ts": time.time()}
                with LOCK:
                    STATE["modules"]["m25"] = out
                    STATE["sources"]["m25"] = "ai+em+sina"
        except Exception as e:
            print(f"[m25] 轮次异常: {e}", flush=True)
        time.sleep(300)


_MPRE = {"prev_pool": None}   # 竞价期昨日池预热缓存


def _tx_code(c: str):
    """东财6位代码 → 腾讯代码（sh/sz），北交所等其他返回None。"""
    if str(c).startswith("6"):
        return "sh" + str(c)
    if str(c).startswith(("0", "3")):
        return "sz" + str(c)
    return None


def _sina_top_gainers(pages: int = 2):
    """新浪涨幅榜（竞价时段=竞价涨幅榜）。返回 [{code,name,pct,price}]，最多 pages×100 只。"""
    out = []
    try:
        for page in range(1, pages + 1):
            url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   "Market_Center.getHQNodeData?page=%d&num=100&sort=changepercent"
                   "&asc=0&node=hs_a&symbol=&_s_r_a=init" % page)
            r = _http().get(url, headers=_EM_UA, timeout=12)
            items = r.json() or []
            if not items:
                break
            for it in items:
                try:
                    out.append({"code": str(it.get("code")),
                                "name": it.get("name", ""),
                                "pct": float(it.get("changepercent") or 0),
                                "price": float(it.get("trade") or 0)})
                except Exception:
                    continue
    except Exception as e:
        print(f"[gainers] {e}", flush=True)
    return out


def _auction_report(mp):
    """竞价报告（9:25 撮合后生成）：环境+梯队+板块+结论四段，规则判定不依赖AI。
    返回 {phase, position, digest, attack, avoid, signals, rows...}"""
    ladder = mp.get("ladder") or []
    sectors = [t for t in (mp.get("mainline") or []) if t.get("theme") not in ("", "未归类", "其他")]
    n = mp.get("n") or 0
    avg = mp.get("avg_gap") or 0.0
    lo_n = mp.get("lo_n") or 0
    hi_n = mp.get("hi_n") or 0
    lead = mp.get("leader") or {}
    # 全部成员集（ladder 内是完整名单，rows 被截前20不可用于核按钮判定）
    all_mem = []
    for g in ladder:
        for m in g.get("mem") or []:
            all_mem.append({"name": m.get("name"), "gap": m.get("gap", 0),
                            "boards": g.get("boards", 0), "theme": m.get("theme", "")})
    nuke = [m for m in all_mem if m["gap"] <= -5]        # 核按钮（≤-5%）
    # 分层统计
    high = [g for g in ladder if g.get("boards", 0) >= 3]
    h_n = sum(g["n"] for g in high)
    h_up = sum(g.get("up_n", 0) for g in high)
    hr = (h_up / h_n) if h_n else 0.0            # 高板(≥3)红盘率
    mid = next((g for g in ladder if g.get("boards") == 2), None)
    # 情绪阶段与仓位：核按钮(≤-5)≥3家或龙一≤-5 才是退潮；≤-2家数仅作分化统计
    if len(nuke) >= 3 or (lead.get("gap") is not None and lead.get("gap") <= -5):
        phase, pos, pc = "退潮预警", "1-2成", "#22c55e"
    elif hr >= 0.7 and avg >= 1.5:
        phase, pos, pc = "主升延续", "7-8成", "#ff4d4f"
    elif hr >= 0.45:
        phase, pos, pc = "结构性分歧", "5-6成", "#e8b339"
    else:
        phase, pos, pc = "退潮", "1-2成", "#22c55e"
    # 主攻：板块排序后第一（要求红盘率≥60%）
    attack = ""
    if sectors:
        s0 = sectors[0]
        if s0.get("up_rate", 0) >= 60:
            L = s0.get("leader") or {}
            attack = (f"{s0['theme']}（{s0['n']}家·红盘{s0['up_rate']}%·均{s0['avg']:+.1f}%；"
                      f"龙一{L.get('name','')} {L.get('boards',0)}板{L.get('gap',0):+.1f}%）")
        else:
            attack = "暂无满足红盘率≥60%的主攻板块 → 观望/只做龙头分歧低吸"
    # 回避：核按钮（≤-5%）+ 竞价弱势（全成员，不用截断的 rows）
    if nuke:
        avoid = "核按钮 " + "、".join(f"{m['name']}({m['boards']}板{m['gap']:+.1f}%)"
                                    for m in sorted(nuke, key=lambda x: x["gap"])[:4])
    else:
        weak = sorted([m for m in all_mem if m["gap"] <= -2], key=lambda x: x["gap"])[:3]
        avoid = ("竞价弱势 " + "、".join(f"{m['name']}({m['gap']:+.1f}%)" for m in weak)
                 if weak else "无明显核按钮/弱势")
    # 关键信号
    sigs = []
    if mid:
        sigs.append(f"2板梯队{mid['n']}家 红盘{mid.get('up_n',0)}/{mid['n']} 均{mid['avg']:+.1f}%"
                    + ("（接力环境好）" if mid.get("up_n", 0) >= mid["n"] * 0.8 else "（接力分化）"))
    if high:
        sigs.append("高板≥3板 " + "、".join(
            f"{g['boards']}板{g['n']}家均{g['avg']:+.1f}%({g.get('up_n',0)}/{g['n']}红)" for g in high))
        # 高板分裂：同一最高板层内有票一字/有票核按钮
        top_lv = max(high, key=lambda g: g["boards"])
        tl_mem = [m for m in all_mem if m["boards"] == top_lv["boards"]]
        if tl_mem and max(m["gap"] for m in tl_mem) - min(m["gap"] for m in tl_mem) >= 15:
            sigs.append(f"⚠ 高板分裂：{top_lv['boards']}板层"
                        + "、".join(f"{m['name']}{m['gap']:+.1f}%" for m in
                                   sorted(tl_mem, key=lambda x: -x["gap"])[:4])
                        + " → 龙头梯队内部分化，不做无差别接力")
    if nuke:
        sigs.append(f"核按钮 {len(nuke)} 家：" + "、".join(
            f"{m['name']}({m['boards']}板{m['gap']:+.1f}%)"
            for m in sorted(nuke, key=lambda x: x["gap"])[:4]))
    newl = [f"{x['name']}{x['gap']:+.1f}%" for t in (mp.get("mainline") or [])
            for x in (t.get("new") or [])][:5]
    if newl:
        sigs.append("竞价新增强势（非昨涨停）：" + "、".join(newl))
    fk = mp.get("avg_fake")
    if fk is not None and fk > 0:
        sigs.append(f"假单期均值{fk:+.1f}% → 真实口径{avg:+.1f}%（撤单率约"
                    f"{max(0, 100 * (1 - avg / fk)) if fk > 0.05 else 0:.0f}%）")
    # 一句话判读
    if lead:
        lead_txt = (f"{lead.get('boards',0)}板龙一{lead.get('name','')}{lead.get('gap',0):+.1f}%"
                    + ("（一字锁死，情绪标杆稳固）" if lead.get("gap", 0) >= 9.5 else
                       "（竞价偏弱，注意开板）" if lead.get("gap", 0) < 3 else ""))
    else:
        lead_txt = "无龙一"
    digest = (f"{phase}（{pos}）：昨涨停{n}家竞价均{avg:+.1f}%，高板(≥3)红盘率{hr:.0%}，"
              f"≥3%有{hi_n}家/核按钮{len(nuke)}家；{lead_txt}。")
    return {"ts": time.time(), "date": datetime.now().strftime("%Y-%m-%d"),
            "hm": mp.get("hm"), "phase": phase, "position": pos, "phase_color": pc,
            "digest": digest, "attack": attack, "avoid": avoid, "signals": sigs,
            "stats": {"n": n, "avg": round(avg, 2), "hi_n": hi_n, "lo_n": lo_n,
                      "high_rate": round(hr * 100),
                      "fake_avg": fk},
            "idx": mp.get("idx") or [], "ladder": ladder,
            "sectors": [{k: t.get(k) for k in ("theme", "n", "avg", "up_rate", "mb", "hi",
                                               "leader", "new")} for t in sectors[:6]],
            "leader": lead}


def _save_auction_report(rep):
    try:
        p = ROOT / "gator_v2" / "data" / "auction_report"
        p.mkdir(parents=True, exist_ok=True)
        f = p / (datetime.now().strftime("%Y-%m-%d") + ".json")
        f.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
        return str(f)
    except Exception as e:
        print(f"[auction] 报告落盘失败: {e}", flush=True)
        return ""


def _load_auction_report():
    """读今日竞价报告（重启/收盘后从磁盘恢复）。"""
    try:
        f = ROOT / "gator_v2" / "data" / "auction_report" / (datetime.now().strftime("%Y-%m-%d") + ".json")
        if f.exists():
            return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _build_plan():
    """盘前跟踪池（9:15 竞价前即产出）：个股池（昨涨停梯队+主线龙头+人气榜异动）+ 板块池（主线/候选题材）。"""
    from datetime import date
    ds = date.today().strftime("%Y%m%d")
    tcache = _load_theme_cache()
    plan = {"stocks": [], "sectors": [], "pop_hot": [], "built": datetime.now().strftime("%H:%M:%S")}
    # —— 个股池：昨日涨停池，按板数降序 ——
    prev = _em_pool("YesterdayZT", ds) or _MPRE.get("prev_pool") or []
    _MPRE["prev_pool"] = prev
    seen = set()
    for p in sorted(prev, key=lambda x: -int(x.get("lbc") or 1))[:40]:
        c6 = str(p.get("c"))
        if c6 in seen:
            continue
        seen.add(c6)
        th = ""
        it = tcache.get(c6)
        if it:
            try:
                th = _norm_theme(it[0].get("theme") or "")
            except Exception:
                pass
        plan["stocks"].append({"code": c6, "name": p.get("n"),
                               "boards": int(p.get("lbc") or 1), "theme": th,
                               "tag": "昨涨停"})
    # —— 人气榜异动：rc(较昨排名变动)剧变 或 高位 + rc 跃升 ——
    with LOCK:
        m26 = (STATE.get("modules", {}).get("m26") or {})
    pop = m26.get("top") or []
    hot = []
    for d in pop:
        rc = d.get("rc")
        try:
            rc = int(rc) if rc is not None else 0
        except Exception:
            rc = 0
        rk = d.get("rk") or 999
        if rc >= 20 or (rk <= 20 and rc >= 10) or rc <= -20:
            hot.append({"code": d.get("code"), "name": d.get("name"),
                        "rk": rk, "rc": rc, "tag": "人气剧变"})
    plan["pop_hot"] = hot[:12]
    # 人气榜基础池（盘前 rc 尚未更新：取前20 作跟踪候选，标注 rk）
    if not hot:
        plan["pop_hot"] = [{"code": d.get("code"), "name": d.get("name"),
                            "rk": d.get("rk"), "rc": 0, "tag": "人气前列"}
                           for d in pop[:10]]
    for h in plan["pop_hot"]:
        if h["code"] not in seen:
            seen.add(h["code"])
            plan["stocks"].append({"code": h["code"], "name": h["name"],
                                   "boards": 0, "theme": "", "tag": h["tag"]})
    # —— 板块池：昨日档案主线/候选题材（含涨停家数）——
    try:
        arch = json.loads(_ARCH_PATH.read_text(encoding="utf-8"))
        lastd = sorted(arch.keys(), reverse=True)
        if lastd:
            for t in arch[lastd[0]].get("themes", [])[:6]:
                plan["sectors"].append({
                    "theme": _norm_theme(t.get("theme") or ""),
                    "zt_n": t.get("zt_n") or t.get("n") or 0,
                    "max_board": t.get("max_board") or t.get("mb") or 0,
                    "leader": t.get("leader") or "",
                    "diff": t.get("diff") or t.get("state") or ""})
    except Exception:
        pass
    return plan


def mpre_loop():
    """竞价期跟踪（9:15-9:26 每6s轮询）：昨日梯队+主线龙头的集合竞价表现。
    数据：东财昨日涨停池（梯队口径）+ 昨日档案主线leader + 腾讯快照竞价价。
    输出 STATE["modules"]["mpre"]；9:00-9:14 预热缓存昨日池。"""
    from datetime import date
    while True:
        try:
            now = datetime.now()
            hm = now.hour * 60 + now.minute
            if not (555 <= hm <= 570):     # 9:15-9:30 竞价+撮合后校验（9:25-9:30无连续竞价=f37恒为竞价额）
                if 480 <= hm < 555:        # 8:00-9:14 盘前：产出跟踪池（竞价前即可见）
                    ds = date.today().strftime("%Y%m%d")
                    prev = _em_pool("YesterdayZT", ds)
                    if prev:
                        _MPRE["prev_pool"] = prev
                    plan = _build_plan()
                    with LOCK:
                        cur = STATE["modules"].get("mpre") or {}
                        cur.update({"plan": plan, "phase": "preheat",
                                    "hm": now.strftime("%H:%M:%S"),
                                    "note": "盘前跟踪池已就绪（9:15 竞价开始后自动填充竞价数据）"})
                        STATE["modules"]["mpre"] = cur
                # 窗口外：今日报告从磁盘恢复（重启/收盘后页面仍可见竞价报告）
                if not _MPRE.get("report"):
                    rep = _load_auction_report()
                    if rep:
                        with LOCK:
                            cur = STATE["modules"].get("mpre") or {}
                            cur["report"] = rep
                            cur.setdefault("hm", rep.get("hm"))
                            cur.setdefault("note", "竞价已结束 · 以下为 9:25 冻结的竞价结果")
                            STATE["modules"]["mpre"] = cur
                        _MPRE["report"] = rep
                        _MPRE["report_done"] = True
                time.sleep(30)
                continue
            ds = date.today().strftime("%Y%m%d")
            prev = _em_pool("YesterdayZT", ds) or _MPRE.get("prev_pool") or []
            if not prev:
                time.sleep(10)
                continue
            _MPRE["prev_pool"] = prev
            # 昨日档案主线 leader 映射
            leaders = {}
            try:
                arch = json.loads(_ARCH_PATH.read_text(encoding="utf-8"))
                lastd = sorted(arch.keys(), reverse=True)
                if lastd:
                    for t in arch[lastd[0]].get("themes", [])[:5]:
                        if t.get("leader"):
                            leaders[t["leader"]] = t["theme"]
            except Exception:
                pass
            # 全池题材打标：theme_cache(code→题材) 优先，档案 leader 兜底
            tcache = _load_theme_cache()
            codes_tx = {}
            for p in prev:
                tx = _tx_code(p.get("c"))
                if tx:
                    codes_tx[tx] = p
            snap = _tencent_quotes(list(codes_tx.keys()))
            idx_snap = _tencent_quotes(["sh000001", "sz399001", "sz399006"])
            rows = []
            for tx, p in codes_tx.items():
                q = snap.get(tx)
                if not q:
                    continue
                c6 = str(p.get("c"))
                th = ""
                try:
                    it = tcache.get(c6)
                    if it:
                        th = _norm_theme(it[0].get("theme") or "")
                except Exception:
                    pass
                if not th:
                    th = leaders.get(p.get("n"), "")
                rows.append({"code": c6, "name": p.get("n"),
                             "boards": int(p.get("lbc") or 1),
                             "gap": q["pct"], "price": q["price"],
                             "theme": th or "未归类"})
            if not rows:
                time.sleep(6)
                continue
            hi = [r for r in rows if r["gap"] >= 3]
            lo = [r for r in rows if r["gap"] <= -2]
            avg = sum(r["gap"] for r in rows) / len(rows)
            top = max(rows, key=lambda r: (r["gap"], r["boards"]))
            # 人气榜异动股竞价（可能不在昨日涨停池内，单独跟踪）
            plan = _MPRE.get("plan") or _build_plan()
            _MPRE["plan"] = plan
            have = {r["code"] for r in rows}
            hot_c = [h for h in (plan.get("pop_hot") or []) if h.get("code") not in have]
            pop_rows = []
            if hot_c:
                ths = {_tx_code(h["code"]): h for h in hot_c if _tx_code(h["code"])}
                qs = _tencent_quotes(list(ths.keys()))
                for tx2, q2 in qs.items():
                    h = ths[tx2]
                    pop_rows.append({"code": h["code"], "name": h["name"],
                                     "rk": h.get("rk"), "rc": h.get("rc"),
                                     "gap": q2["pct"], "price": q2["price"]})
                pop_rows.sort(key=lambda r: -r["gap"])
            grp = {}
            for r in rows:
                g = grp.setdefault(r["boards"], {"n": 0, "sum": 0.0})
                g["n"] += 1
                g["sum"] += r["gap"]
            ladder_gap = {b: round(v["sum"] / v["n"], 2)
                          for b, v in sorted(grp.items(), reverse=True)}
            hi_boards = max((r["boards"] for r in hi), default=0)
            in_fake = hm < 560    # 9:15-9:20 可撤单假单期
            if in_fake:
                _MPRE["fake_avg"] = avg          # 假单期均值（撤单率基准）
                verdict = (f"假单期观察中（9:20后为真实口径）：当前均{avg:+.1f}%，"
                           f"≥3%有{len(hi)}/{len(rows)}家——撤单陷阱多，勿据此刻板")
            elif avg >= 3 and len(hi) >= len(rows) * 0.5:
                verdict = (f"梯队集体抢筹：均高开{avg:+.1f}%，≥3%有{len(hi)}/{len(rows)}家"
                           f"（最高{hi_boards}板梯队）→ 情绪延续预期强")
            elif avg >= 1:
                verdict = f"梯队温和高开{avg:+.1f}% → 正常晋级节奏"
            elif avg <= -2:
                verdict = (f"梯队集体低开{avg:+.1f}%，≤-2%有{len(lo)}家 → 退潮风险预警，"
                           f"观察低吸与反包机会")
            else:
                verdict = f"梯队竞价分化（均{avg:+.1f}%）→ 看盘中承接与弱转强"
            # —— 梯队分层明细（板数维度：家数/均高开/红盘/≥3%/成员）——
            ladder = []
            for b, v in sorted(grp.items(), reverse=True):
                mem = [r for r in rows if r["boards"] == b]
                mem.sort(key=lambda r: -r["gap"])
                ladder.append({
                    "boards": b, "n": len(mem),
                    "avg": round(v["sum"] / v["n"], 2),
                    "up_n": sum(1 for r in mem if r["gap"] > 0),
                    "hi_n": sum(1 for r in mem if r["gap"] >= 3),
                    "lo_n": sum(1 for r in mem if r["gap"] <= -2),
                    "mem": [{"name": r["name"], "gap": r["gap"],
                             "theme": r["theme"]} for r in mem[:8]]})
            # —— 题材竞价聚合（主线延续判断：龙一+梯队分层+红盘率）——
            mg = {}
            for r in rows:
                g = mg.setdefault(r["theme"], {"n": 0, "sum": 0.0, "up": 0, "hi": 0, "mb": 0,
                                               "mem": []})
                g["n"] += 1
                g["sum"] += r["gap"]
                g["up"] += 1 if r["gap"] > 0 else 0
                g["hi"] += 1 if r["gap"] >= 3 else 0
                g["mb"] = max(g["mb"], r["boards"])
                g["mem"].append({"name": r["name"], "gap": r["gap"], "boards": r["boards"]})
            # —— 板块内新增竞价强势股（非昨日涨停、今日竞价≥3%的新面孔）——
            new_strong = []
            try:
                have_all = {r["code"] for r in rows}
                gain = _sina_top_gainers(2)
                for s in gain:
                    if s["pct"] < 3 or s["code"] in have_all:
                        continue
                    th = ""
                    it = tcache.get(s["code"])
                    if it:
                        th = _norm_theme(it[0].get("theme") or "")
                    if not th:
                        continue
                    new_strong.append({"code": s["code"], "name": s["name"],
                                       "gap": round(s["pct"], 2), "theme": th})
                ns = {}
                for s in new_strong:
                    ns.setdefault(s["theme"], []).append(s)
                for k in ns:
                    ns[k].sort(key=lambda x: -x["gap"])
                    if k in mg:      # 计入该题材的"新增"名单（供板块梯队展示）
                        mg[k]["new"] = ns[k][:6]
            except Exception as e:
                print(f"[mpre] 新增强势: {e}", flush=True)
            mainline = []
            for k, v in mg.items():
                mem_all = sorted(v["mem"], key=lambda x: (-x["boards"], -x["gap"]))
                # 组内 6/5/4/3/2/1 板分层
                lad = {}
                for m in mem_all:
                    lad.setdefault(m["boards"], []).append(m)
                ladder_m = [{"boards": b,
                             "mem": sorted(lad[b], key=lambda x: -x["gap"]),
                             "avg": round(sum(x["gap"] for x in lad[b]) / len(lad[b]), 2)}
                            for b in sorted(lad.keys(), reverse=True)]
                lead = mem_all[0] if mem_all else None   # 龙一 = 最高板（同板取最高开）
                v["mem"].sort(key=lambda x: -x["gap"])
                mainline.append({
                    "theme": k, "n": v["n"], "avg": round(v["sum"] / v["n"], 2),
                    "up": v["up"], "hi": v["hi"], "mb": v["mb"],
                    "up_rate": round(100.0 * v["up"] / v["n"]),
                    "leader": lead, "ladder": ladder_m,
                    "new": v.get("new") or [],
                    "mem": v["mem"][:8]})
            mainline.sort(key=lambda x: (-x["mb"], -x["hi"], -x["avg"], -x["n"]))
            # 全场龙一（全池最高板，同板取最高开）
            all_lead = max(rows, key=lambda r: (r["boards"], r["gap"]))
            # —— 指数竞价（对昨日收盘）——
            idx = []
            for code, nm in (("sh000001", "上证指数"), ("sz399001", "深证成指"),
                             ("sz399006", "创业板指")):
                q = idx_snap.get(code)
                if q:
                    idx.append({"name": nm, "now": q["price"], "gap": q["pct"]})
            out = {"ts": time.time(), "hm": now.strftime("%H:%M:%S"),
                   "n": len(rows), "avg_gap": round(avg, 2),
                   "hi_n": len(hi), "lo_n": len(lo),
                   "ladder_gap": ladder_gap,
                   "ladder": ladder,
                   "mainline": mainline[:10],
                   "idx": idx,
                   "leader": {"name": all_lead["name"], "boards": all_lead["boards"],
                              "gap": all_lead["gap"], "theme": all_lead["theme"]},
                   "plan": plan,
                   "pop_rows": pop_rows[:12],
                   "top": {"name": top["name"], "gap": top["gap"],
                           "boards": top["boards"]} if top else None,
                   "leaders": [r for r in rows if r["theme"] != "未归类"]
                              [:8],
                   "rows": sorted(rows, key=lambda r: -r["gap"])[:20],
                   "avg_fake": _MPRE.get("fake_avg"),
                   "verdict": verdict,
                   "note": "9:15-9:20可撤单（假单期），9:20后竞价数据为真实口径"}
            # —— 竞价报告：9:25 撮合后冻结（每日一次）——
            if hm >= 565 and not _MPRE.get("report_done"):
                try:
                    rep = _auction_report(out)
                    out["report"] = rep
                    fp = _save_auction_report(rep)
                    _MPRE["report"] = rep
                    _MPRE["report_done"] = True
                    print(f"[auction] 竞价报告已生成 {fp} · {rep['phase']} {rep['position']}", flush=True)
                except Exception as e:
                    print(f"[auction] 报告生成失败: {e}", flush=True)
            elif _MPRE.get("report") is not None:
                out["report"] = _MPRE["report"]
            with LOCK:
                STATE["modules"]["mpre"] = out
        except Exception as e:
            print(f"[mpre] {e}", flush=True)
        time.sleep(6)


# ============ 历史情绪回填 + 极值拐点 + 多日K线形态（模块1历史情况栏） ============
_HIST_PATH = ROOT / "gator_v2" / "data" / "hist_sentiment.json"
_PROD_SNAP_PATH = ROOT / "gator_v2" / "data" / "prod_snapshot.json"   # 辅进程(正式版通道)产出
_PROD_SNAP_TTL = 2400        # 快照有效期40min（辅进程10min一更，留4轮容错）
_HIST_STATE = {"amt": {}, "idx": {}, "cal": []}   # TQ历史量能/指数涨跌/交易日历


def _load_prod_snap(max_age=None):
    """读辅进程快照；过期或不存在返回 None（调用方回退自拉）。"""
    try:
        snap = json.loads(_PROD_SNAP_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    ttl = _PROD_SNAP_TTL if max_age is None else max_age
    if time.time() - float(snap.get("ts") or 0) > ttl:
        return None
    if not snap.get("cal"):
        return None
    return snap

_REGIME = {}   # 极值拐点标签（m2_loop 组装时合并，避免被整体重建覆盖）
_AI_FAIL = {"ts": 0.0, "cooldown": 1800.0, "why": ""}   # AI全模型失败冷却30min


def _hist_load():
    try:
        return json.loads(_HIST_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _hist_save(hist):
    _HIST_PATH.parent.mkdir(exist_ok=True)
    tmp = _HIST_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_HIST_PATH)


def _hist_pull_tq(use_snap=True):
    """TQ 一次拉近70交易日（DataFrame: index=日期, columns=代码）：
    全A成交额 + 300/1000涨跌 + 交易日历 + 六指数K线形态。

    优先读**辅进程**产物 gator_v2/data/prod_snapshot.json（辅进程连正式版客户端做重活，
    与主服务连测试版物理隔离，避免争抢）；快照过期才回退本进程自拉。

    `use_snap=False` 是给**辅进程自己**用的：它如果也读自己的上一份快照，
    就会「用旧快照填 _HIST_STATE → 再写出一份同样的快照」自我锁死，
    字段集永远停在第一次那份（V4.2 加第 4~6 个指数时就卡在这——shapes 一直只有 3 个）。
    """
    if not TQ_OK:
        return
    if use_snap:
        snap = _load_prod_snap()
        if snap:
            _HIST_STATE["amt"] = snap.get("amt") or {}
            _HIST_STATE["idx"] = snap.get("idx") or {}
            _HIST_STATE["cal"] = snap.get("cal") or []
            _HIST_STATE["shapes"] = snap.get("shapes") or {}
            _HIST_STATE["src"] = "prod_worker"
            return
    _HIST_STATE["src"] = "self"
    # 6 大指数全覆盖：原来缺 000688.SH（科创50），导致 m1b 的形态与支撑压力只有 3 个指数。
    # 000300.SH / 000852.SH 本来就在（只用于 daily idx 涨跌），一并进 shapes 循环。
    codes = ["999999.SH", "399106.SZ", "000300.SH", "000852.SH",
             "399001.SZ", "399006.SZ", "000688.SH"]
    md = _tq_call(tq.get_market_data, field_list=["Close", "Amount", "High", "Low"],
                            stock_list=codes, count=70, period="1d",
                            dividend_type="none") or {}
    close = md.get("Close")
    amount = md.get("Amount")
    high = md.get("High")
    low = md.get("Low")
    if close is None or close.empty:
        return
    # 全A成交额（亿）
    amt = {}
    if amount is not None and not amount.empty:
        for ts, row in amount.iterrows():
            v = 0.0
            for c in ("999999.SH", "399106.SZ"):
                try:
                    v += float(row[c]) / 1e4
                except Exception:
                    pass
            amt[ts.strftime("%Y%m%d")] = round(v, 1)
    _HIST_STATE["amt"] = amt
    # 300/1000 每日涨跌
    idx = {}
    for c in ("000300.SH", "000852.SH"):
        if c not in close.columns:
            continue
        vals = [float(v) for v in close[c]]
        dates = [t.strftime("%Y%m%d") for t in close.index]
        for i in range(1, len(vals)):
            if vals[i - 1]:
                idx.setdefault(dates[i], {})[c] = round((vals[i] - vals[i - 1]) / vals[i - 1] * 100, 2)
    _HIST_STATE["idx"] = idx
    _HIST_STATE["cal"] = sorted(amt.keys())
    # 6 大指数日K序列 → K线形态 + 支撑压力位（V4.2 从 3 个扩到 6 个）
    # 用 M1_INDICES 的映射而不是手写元组：手写过一次，漏了科创50 与 300/1000。
    kdates = [t.strftime("%Y-%m-%d") for t in close.index]
    shapes = {}
    for c, _tx, disp in M1_INDICES:
        if c not in close.columns:
            continue
        cl = [float(v) for v in close[c]]
        hi = [float(v) for v in high[c]] if high is not None and c in high.columns else cl
        lo = [float(v) for v in low[c]] if low is not None and c in low.columns else cl
        am = ([float(v) / 1e4 for v in amount[c]]
              if amount is not None and c in amount.columns else [0.0] * len(cl))
        shapes[disp] = {"shape5": _detect_kshape(cl, hi, lo, am, dates=kdates),
                        "levels": _kline_levels(cl, hi, lo),
                        "last_date": close.index[-1].strftime("%Y-%m-%d")}
    _HIST_STATE["shapes"] = shapes


# _detect_kshape / _kline_levels 的实现已迁到 gator_v2/board.py（V4.2），
# 由文件顶部 `from gator_v2.board import ...` 以旧名导入，历史调用点不用改。
# 迁走的理由：板指体检要复用同一套形态函数，纯计算也应该可单测（_probe/test_board.py）。

def _hist_score_one(ds, amt, idx):
    """单日历史情绪近似分：7/8维度（缺市场宽度），权重合计85归一百分制。"""
    from market_review import config as v1cfg
    C = v1cfg.SCORE_CARD
    got = 0.0
    zt = _em_pool("ZT", ds, no_fallback=True)
    if zt is None:
        return None
    lu = len(zt)
    partial = (lu == 0)   # 东财历史池仅保留约1个月，更早日涨停=0为数据不可得
    # 1 涨停规模 15（partial 日跳过）
    c = C["涨停规模"]
    if not partial:
        got += c["max"] if lu >= c["full"] else c["max"] * 0.5 if lu >= c["half"] \
            else c["max"] * 0.2 if lu >= c["zero"] else 0
    # 2 连板梯队 10
    c = C["连板梯队"]
    ladder = {}
    if not partial:
        for p in zt:
            ladder.setdefault(int(p.get("lbc") or 1), 0)
            ladder[int(p.get("lbc") or 1)] += 1
    mb = max(ladder) if ladder else 0
    high3 = sum(v for k, v in ladder.items() if k >= 3)
    got += c["max"] if mb >= c["full_boards"] and high3 >= c["full_count"] \
        else c["max"] * 0.5 if mb >= c["half_boards"] else 0
    # 3 封板质量 10
    c = C["封板质量"]
    zb = _em_pool("ZB", ds, no_fallback=True) or [] if not partial else []
    zbn = len(zb)
    sr = 100.0 * lu / (lu + zbn) if lu + zbn else 0
    if not partial:
        got += c["max"] if sr >= 100 - c["full_zhaban"] \
            else c["max"] * 0.4 if sr >= 100 - c["zero_zhaban"] else 0
    # 4 接力溢价 10
    c = C["接力溢价"]
    yz = _em_pool("YesterdayZT", ds, no_fallback=True) or [] if not partial else []
    avg = sum(float(p.get("zdp") or 0) for p in yz) / len(yz) if yz else None
    if avg is not None:
        got += c["max"] if avg > c["full_pct"] \
            else c["max"] * 0.5 if avg > c["zero_pct"] else 0
    # 5 指数与权重 15（历史300/1000）
    c = C["指数与权重"]
    p300 = (idx or {}).get("000300.SH")
    p1000 = (idx or {}).get("000852.SH")
    if p300 is not None and p1000 is not None:
        got += c["max"] if p300 > 0 and p1000 > 0 \
            else 0 if p300 < 0 and p1000 < 0 else c["max"] * 0.5
    # 6 量能环境 15
    c = C["量能环境"]
    a = amt
    if a:
        lo_, hi_ = c["comfort"]
        got += c["max"] if lo_ <= a <= hi_ \
            else 0 if a < c["low"] else c["max"] * 0.3 if a > c["crowd"] else c["max"] * 0.6
    # 7 亏钱效应 10
    c = C["亏钱效应"]
    dt = _em_pool("DT", ds, no_fallback=True) if not partial else None
    ld = len(dt) if dt is not None else None
    if ld is not None:
        got += c["max"] if ld <= c["full_limitdown"] \
            else c["max"] * 0.4 if ld <= c["zero_limitdown"] else 0
    # 权重归一：完整日 85，partial 日只剩 指数15+量能15=30
    wmax = 85.0 if not partial else 30.0
    return {"score": round(got / wmax * 100, 1), "limit_up": lu, "limit_down": ld,
            "seal_rate": round(sr, 1), "premium": round(avg, 2) if avg is not None else None,
            "max_board": mb, "amount_yi": round(amt, 1) if amt else None,
            "partial": partial}


def _regime_label(hist):
    """情绪极值拐点（悲观到极致是拐点，乐观到极致也是拐点）。
    hist: {ds: {"score": x}}。过热/冰点用动态分位阈值（历史近似分为7/85权重归一，
    与实时8维分存在系统偏差，绝对阈值会误报；分位口径只与自身序列比较）。"""
    items = sorted((d, v["score"]) for d, v in hist.items()
                   if isinstance(v, dict) and v.get("score") is not None
                   and not v.get("partial"))   # 只用完整数据日（东财历史池约1个月）
    if len(items) < 10:
        return None, None, f"历史样本不足（{len(items)}/30日），继续回填"
    scores = [s for _, s in items]
    cur = scores[-1]
    prev = scores[-2] if len(scores) >= 2 else cur
    p3 = scores[-4:-1] if len(scores) >= 4 else scores[:-1]
    avg3 = sum(p3) / len(p3) if p3 else cur
    hi_th = sorted(scores)[int(len(scores) * 0.9) - 1]     # 90%分位（动态过热线）
    lo_th = sorted(scores)[int(len(scores) * 0.1)]         # 10%分位（动态冰点线）
    rank = sum(1 for s in scores if s <= cur) / len(scores)
    if len(scores) >= 3 and all(s >= hi_th for s in scores[-3:]):
        return "情绪过热·拐点风险", "hot", (f"连续3日≥90%分位线({hi_th:.0f})（今{cur:.0f}，"
                                          f"30日分位{rank:.0%}）——乐观到极致也是拐点")
    if len(scores) >= 3 and all(s <= lo_th for s in scores[-3:]):
        return "情绪冰点·反转观察", "cold", (f"连续3日≤10%分位线({lo_th:.0f})（今{cur:.0f}，"
                                           f"30日分位{rank:.0%}）——悲观到极致是拐点")
    if avg3 <= lo_th and cur - prev >= 10:
        return "冰点反转↑", "up", f"前3日均{avg3:.0f}分→今{cur:.0f}分（+{cur-avg3:.0f}），悲观极值后修复"
    if avg3 >= hi_th and cur - prev <= -8:
        return "高潮降温↓", "down", f"前3日均{avg3:.0f}分→今{cur:.0f}分（{cur-avg3:.0f}），乐观极值回落"
    if avg3 < 45 and rank >= 0.9:
        # 低位单日亢奋：前3日还在ICU区，今日单日冲高分位——修复反攻而非过热
        return "冰点反转↑", "up", (f"低位修复亢奋：前3日均{avg3:.0f}分，今日{cur:.0f}分冲上"
                                 f"{rank:.0%}分位——单日反攻不算过热，看明日能否持续")
    if rank >= 0.9 and avg3 >= 55:
        return "过热区", "hot", f"30日分位{rank:.0%}（{cur:.0f}分，过热线{hi_th:.0f}，前3日均{avg3:.0f}）"
    if rank >= 0.9:
        return "情绪亢奋", "up", (f"30日分位{rank:.0%}（{cur:.0f}分）但前3日均{avg3:.0f}分"
                                f"——单日冲高，持续性待确认")
    if rank <= 0.1:
        return "冰点区", "cold", f"30日分位{rank:.0%}（{cur:.0f}分，冰点线{lo_th:.0f}）"
    return "常态区", "ok", f"30日分位{rank:.0%}（{cur:.0f}分，昨{prev:.0f}）"


def hist_loop():
    """每20min：回填近60交易日历史情绪（限速每轮6天）→ 极值拐点标签 + K线形态。
    写 STATE["modules"]["m2"]["regime"] 与 STATE["modules"]["m1b"]["hist"]。

    重活已剥离到辅进程（prod_worker，连正式版客户端）：快照新鲜时本循环只读文件、
    不再自拉TQ、不再回填池（池回填由辅进程负责写 hist_sentiment.json），
    避免主服务在测试版通道上与辅进程争抢；辅进程停摆超过 TTL 自动回退老逻辑。"""
    from datetime import date, timedelta
    while True:
        try:
            if TQ_OK:
                _hist_pull_tq()
            by_worker = _HIST_STATE.get("src") == "prod_worker"
            hist = _hist_load()
            amt, idx = _HIST_STATE.get("amt", {}), _HIST_STATE.get("idx", {})
            cal = _HIST_STATE.get("cal") or []
            if by_worker:
                # 辅进程模式：跳过池回填（辅进程已在做，且会写同一份 hist_sentiment.json）
                pass
            else:
                # 回填目标：近60个交易日（今日除外——今日每轮重算覆盖）
                targets = cal[-60:]
                today_ds = cal[-1] if cal else None
                missing = [d for d in targets[:-1]
                           if d not in hist or not isinstance(hist[d], dict)]
                if today_ds and today_ds not in missing:
                    missing.append(today_ds)     # 今日总是重算
                filled = 0
                for d in missing:
                    if filled >= 6:      # 限速：每轮最多6天（4接口×6=24请求）
                        break
                    one = _hist_score_one(d, amt.get(d), idx.get(d))
                    if one is not None:
                        hist[d] = one
                        filled += 1
                        if d != today_ds:
                            time.sleep(0.6)
                if filled:
                    _hist_save(hist)
                    print(f"[hist] 回填{filled}天，累计{sum(1 for v in hist.values() if isinstance(v, dict))}/{len(targets)}", flush=True)
            # 极值拐点标签 → _REGIME（m2_loop 重建 m2 字典时随组装带出，防覆盖）
            regime, lvl, note = _regime_label(hist)
            if regime:
                with LOCK:
                    _REGIME.clear()
                    _REGIME.update({"tag": regime, "level": lvl, "note": note})
            # 多日K线形态 → WHOLE_A["hist"]（_m1_put 会重建 m1b 字典，须随组装带出）
            shapes = _HIST_STATE.get("shapes") or {}
            if shapes:
                with LOCK:
                    WHOLE_A["hist"] = {
                        "shapes": shapes, "ts": time.time(),
                        "src": _HIST_STATE.get("src"),
                        "n_hist": sum(1 for v in hist.values() if isinstance(v, dict))}
        except Exception as e:
            print(f"[hist] {e}", flush=True)
        time.sleep(1200)


# ============ 东财股吧人气榜（舆情板块，实测定稿接口） ============
_POP_NAMES = {}      # {sc: name} 名称缓存
_POP_SESS = None


def _pop_board(page_size=100):
    """东财股吧人气榜前N。返回 [{sc:"SZ002185", rk, rc(较昨变动)}]。"""
    try:
        r = _http().post(
            "https://emappdata.eastmoney.com/stockrank/getAllCurrentList",
            json={"appId": "appId01", "globalId": "786e4c21-70dc-435a-93bb-38",
                  "marketType": "", "pageNo": 1, "pageSize": page_size},
            timeout=10)
        return (r.json().get("data") or [])
    except Exception:
        return []


def _sc_to_tx(sc):
    """人气榜 sc(SZ002185) → 腾讯代码 sz002185。"""
    p = str(sc)[:2].lower()
    return p + str(sc)[2:] if p in ("sh", "sz", "bj") else None


def pop_loop():
    """每5min：人气榜前100 → 腾讯快照补名称 → 主线/涨停关联。
    输出 STATE["modules"]["m26"]。"""
    from datetime import date
    while True:
        try:
            data = _pop_board(100)
            if not data:
                time.sleep(300)
                continue
            # 补名称（增量：只拉缓存里没有的）
            need_tx = [_sc_to_tx(d["sc"]) for d in data
                       if d["sc"] not in _POP_NAMES and _sc_to_tx(d["sc"])]
            for i in range(0, len(need_tx), 50):
                got = _tencent_quotes(need_tx[i:i + 50])
                for tx, q in got.items():
                    _POP_NAMES[tx[:2].upper() + tx[2:]] = q["name"]
                time.sleep(0.4)
            # 主线票映射：code → 题材名（供人气榜与主线引擎联动）
            with LOCK:
                m25 = STATE.get("modules", {}).get("m25") or {}
                code_theme = {}
                for c in m25.get("cards", []):
                    for s in c.get("stocks", []):
                        code_theme.setdefault(s["code"], c["theme"])
            rows, theme_on, theme_stat = [], [], {}
            for d in data:
                sc = d["sc"]
                tx = _sc_to_tx(sc)
                code6 = str(sc)[2:]
                name = _POP_NAMES.get(sc) or _POP_NAMES.get(tx or "") or ""
                tn = code_theme.get(code6, "")
                row = {"code": code6, "name": name, "rk": d.get("rk"),
                       "rc": d.get("rc"), "theme": bool(tn), "theme_name": tn}
                rows.append(row)
                if tn:
                    theme_on.append(row)
                    theme_stat[tn] = theme_stat.get(tn, 0) + 1
            out = {"ts": time.time(), "n": len(rows),
                   "top": rows[:20], "theme_on": theme_on[:12],
                   "theme_on_n": len(theme_on), "theme_stat": theme_stat}
            with LOCK:
                STATE["modules"]["m26"] = out
        except Exception as e:
            print(f"[pop] {e}", flush=True)
        time.sleep(300)


_HERO_PATH = ROOT / "gator_v2" / "data" / "hero_engine.json"
_HERO_NOTE = {"note": ""}

# ============ 首板集群 / 集群聚合 / 集群选股 ============
# 原始涨停池（m2_loop 每轮写入；跨循环共享，勿直接写 STATE["modules"]）
_ZT_RAW = {"ts": 0.0, "pool": []}

# 东财二级行业 → 一级大类（"消费集群"这类跨细分共振的识别基础）
# 一只票可命中多个大类（如医药商业=医药+消费、消费电子=科技+消费）
_CAT_MAP = {
    "消费": ["休闲食品", "饮料乳品", "食品加工", "白酒", "非白酒", "啤酒", "软饮料",
             "一般零售", "专业连锁", "旅游零售", "商业百货", "酒店餐饮", "旅游服务",
             "纺织服装", "服装家纺", "家用轻工", "文娱用品", "美容护理", "个护用品",
             "化妆品", "珠宝首饰", "饰品", "农产品加工", "农牧饲渔", "饲料", "渔业",
             "小家电", "白色家电", "黑色家电", "家电零部件", "医药商业", "中药"],
    "医药": ["医药商业", "化学制药", "中药", "生物制品", "医疗器械", "医疗服务", "医药研发"],
    "科技": ["软件开发", "IT服务", "计算机设备", "通信设备", "通信服务", "半导体",
             "电子元件", "光学光电子", "消费电子", "元件", "游戏", "传媒", "出版",
             "广告包装", "互联网服务", "数字媒体", "计算机应用"],
    "高端制造": ["专用设备", "通用设备", "自动化设备", "汽车零部件", "汽车整车", "汽车服务",
                 "电机", "仪器仪表", "工程机械", "船舶制造", "航天航空", "轨交设备",
                 "电源设备", "电网设备", "风电设备", "光伏设备", "电池", "电力设备",
                 "包装印刷", "塑料", "金属制品"],
    "资源周期": ["工业金属", "小金属", "贵金属", "能源金属", "钢铁", "煤炭开采", "石油石化",
                 "炼化及贸易", "化学原料", "化学制品", "化学纤维", "橡胶",
                 "玻璃玻纤", "水泥", "建筑材料", "装修建材", "房地产", "工程建设",
                 "专业工程", "装修装饰", "有色", "化工"],
    "金融": ["银行", "证券", "保险", "多元金融"],
    "公用交运": ["电力", "燃气", "水务", "环保", "交通运输", "港口", "航运",
                 "航空机场", "物流", "铁路公路", "公用事业"],
    "其他": ["专业服务", "综合", "贸易", "教育", "多元金融"],
}
_HY2CAT = {}
for _cat, _hys in _CAT_MAP.items():
    for _h in _hys:
        _HY2CAT.setdefault(_h, []).append(_cat)


def _norm_hybk(hy):
    """行业名归一：去 Ⅱ/Ⅲ 后缀与空格（东财口径如 白酒Ⅱ / IT服务Ⅱ / 燃气Ⅱ）。"""
    s = (hy or "").strip()
    for suf in ("Ⅲ", "Ⅱ", "II", "III"):
        if s.endswith(suf):
            s = s[: -len(suf)].strip()
    return s or "未分类"


def _cats_of(hy):
    """行业→一级大类。注意：东财 hybk 只给 **4 个字**（"汽车零部""农产品加""家电零部"），
    所以必须前缀模糊匹配，否则大类聚合会把半个市场推进"未分类"。"""
    h = _norm_hybk(hy)
    if h in _HY2CAT:
        return _HY2CAT[h]
    out = []
    for k, v in _HY2CAT.items():
        if len(h) >= 2 and (k.startswith(h) or h.startswith(k)):
            out.extend(v)
    out = list(dict.fromkeys(out))
    return out or ["其他"]


def _zt_rows():
    """涨停池 → 统一行结构（供集群/选股共用）。"""
    with LOCK:
        pool = list(_ZT_RAW.get("pool") or [])
    rows = []
    for p in pool:
        try:
            lbc = int(p.get("lbc") or 1)
            tj = p.get("zttj") or {}
            days = int(tj.get("days") or lbc or 1)
            amt = float(p.get("amount") or 0)
            fund = float(p.get("fund") or 0)
            ltsz = float(p.get("ltsz") or 0)
            fbt = int(p.get("fbt") or 0)
            rows.append({
                "code": p.get("c"), "name": p.get("n"), "hy": _norm_hybk(p.get("hybk")),
                "cats": _cats_of(p.get("hybk")),
                "lbc": lbc, "days": days,
                # 首板：连续涨停1天且"几天几板"的天数也=1（排除断板反包的老票）
                "first_board": (lbc <= 1 and days <= 1),
                "pct": round(float(p.get("zdp") or 0), 2),
                "amt_yi": round(amt / 1e8, 2), "fund_yi": round(fund / 1e8, 2),
                "ltsz_yi": round(ltsz / 1e8, 1),
                "fbt": fbt, "zbc": int(p.get("zbc") or 0),
                "hs": round(float(p.get("hs") or 0), 2),
                "fcb": round(fund / amt, 1) if amt else 0.0,          # 封成比
                "fdzb": round(fund / ltsz * 100, 2) if ltsz else 0.0,  # 封单/流通市值%
            })
        except Exception:
            continue
    return rows


def _board_type(r):
    """板型判定（东财池无板型字段，用首封时间+炸板次数反推）。"""
    f = r["fbt"]
    if f and f <= 92600:
        return "T字板" if r["zbc"] > 0 else "一字板"
    if f and f <= 100000:
        return "早盘换手板"
    if f and f <= 113000:
        return "上午换手板"
    return "午后板"


def _lead_of(members):
    """集群领涨：优先连板高度 → 封单金额 → 首封时间早。"""
    return sorted(members, key=lambda r: (-r["lbc"], -r["fund_yi"], r["fbt"] or 999999))[0]


def _cluster_scan():
    """首板集群（细分行业）+ 集群聚合（一级大类）。
    首板集群 = 资金初步共识；聚类口径用「首板家数≥2」；大类聚合用≥3家。"""
    rows = _zt_rows()
    if not rows:
        return None
    fb = [r for r in rows if r["first_board"]]
    # 昨日档案：各行业首板数（判断"今日新集群"）
    prev_hy = {}
    try:
        arch = json.loads(_ARCH_PATH.read_text(encoding="utf-8"))
        ds = sorted(arch.keys())
        if len(ds) >= 2:
            for t in (arch[ds[-2]].get("hy_first") or []):
                if isinstance(t, dict):
                    prev_hy[t.get("hy")] = t.get("n") or 0
    except Exception:
        pass

    # —— 细分首板集群 ——
    by_hy = {}
    for r in rows:
        by_hy.setdefault(r["hy"], []).append(r)
    clusters = []
    for hy, ms in by_hy.items():
        fbm = [r for r in ms if r["first_board"]]
        if len(fbm) < 2:
            continue
        lead = _lead_of(ms)
        avg_fcb = round(sum(r["fcb"] for r in fbm) / len(fbm), 1)
        tot_fund = round(sum(r["fund_yi"] for r in ms), 2)
        cats = ms[0]["cats"]
        y = prev_hy.get(hy, 0)
        tag = "今日新集群" if y == 0 else ("扩容" if len(fbm) > y else "存量")
        # 集群强度：首板家数 + 连板加成 + 封单 + 封成比
        strength = round(min(len(fbm), 6) / 6 * 45
                         + min(sum(1 for r in ms if r["lbc"] >= 2), 3) / 3 * 20
                         + min(tot_fund, 5) / 5 * 20
                         + min(avg_fcb, 5) / 5 * 15, 1)
        clusters.append({
            "hy": hy, "cats": cats, "tag": tag,
            "fb_n": len(fbm), "lb_n": len(ms) - len(fbm), "zt_n": len(ms),
            "strength": strength, "avg_fcb": avg_fcb, "total_fund_yi": tot_fund,
            "prev_fb": y, "lead": _lead_of(fbm) if fbm else lead,
            "members": sorted(ms, key=lambda r: (-r["lbc"], r["fbt"] or 999999))[:10],
        })
    clusters.sort(key=lambda c: (-c["strength"], -c["fb_n"]))

    # —— 大类集群聚合 ——
    cat_stat = {}
    for r in rows:
        for cat in (r["cats"] or ["未分类"]):
            d = cat_stat.setdefault(cat, {"fb": 0, "lb": 0, "hys": {}, "fund": 0.0, "members": []})
            if r["first_board"]:
                d["fb"] += 1
            else:
                d["lb"] += 1
            d["hys"][r["hy"]] = d["hys"].get(r["hy"], 0) + 1
            d["fund"] += r["fund_yi"]
            d["members"].append(r)
    cats_out = []
    for cat, d in cat_stat.items():
        if d["fb"] < 3 and d["fb"] + d["lb"] < 5:
            continue
        ms = sorted(d["members"], key=lambda r: (-r["lbc"], r["fbt"] or 999999))
        lead = _lead_of(ms)
        # 大类共识度：首板广度（不同细分行业数）权重最高——跨细分共振才是真集群
        wide = len(d["hys"])
        cons = round(min(d["fb"], 10) / 10 * 40 + min(wide, 6) / 6 * 35
                     + min(d["lb"], 3) / 3 * 15 + min(d["fund"], 8) / 8 * 10, 1)
        cats_out.append({
            "cat": cat, "fb_n": d["fb"], "lb_n": d["lb"], "zt_n": d["fb"] + d["lb"],
            "width": wide, "consensus": cons,
            "total_fund_yi": round(d["fund"], 2),
            "subs": dict(sorted(d["hys"].items(), key=lambda kv: -kv[1])),
            "lead": lead,
            "members": [{"code": r["code"], "name": r["name"], "hy": r["hy"],
                         "lbc": r["lbc"], "fb": r["first_board"],
                         "fund_yi": r["fund_yi"], "fbt": r["fbt"]} for r in ms[:12]],
        })
    cats_out.sort(key=lambda c: (-c["consensus"], -c["fb_n"]))
    return {"ts": time.time(), "zt_n": len(rows), "fb_n": len(fb),
            "clusters": clusters, "cats": cats_out,
            "hy_first": [{"hy": h, "n": len([r for r in ms if r["first_board"]])}
                         for h, ms in by_hy.items()]}


def _pick_score(r, tech):
    """单票打分：量价(55) + 技术(45)。tech 缺失则技术分按中性 22.5 并标注。"""
    parts = {}
    # 1 封成比 15（= 封单金额 / 涨停成交额的倍数；实测分布 0.2~9，≥5 为强封）
    fcb = r["fcb"]
    parts["封成比"] = 15 if fcb >= 5 else 12 if fcb >= 2 else 9 if fcb >= 1 \
        else 6 if fcb >= 0.5 else 3
    # 2 封单/流通市值 12
    fz = r["fdzb"]
    parts["封单占比"] = 12 if fz >= 3 else 9 if fz >= 1.5 else 6 if fz >= 0.8 else 3
    # 3 首封时间 12（越早越有资金主动性）
    f = r["fbt"]
    parts["首封时间"] = 12 if f and f <= 93500 else 9 if f and f <= 100000 \
        else 6 if f and f <= 103000 else 4 if f and f <= 130000 else 2
    # 4 换手 8（换手板 2~8% 最健康）
    hs = r["hs"]
    parts["换手"] = 8 if 2 <= hs <= 8 else 6 if 8 < hs <= 15 else 4 if 15 < hs <= 25 \
        else 3 if hs < 2 else 2
    # 5 流通市值 8（20~80 亿弹性最佳）
    lt = r["ltsz_yi"]
    parts["流通盘"] = 8 if 20 <= lt <= 80 else 6 if 80 < lt <= 200 else 5 if 10 <= lt < 20 \
        else 3 if 200 < lt <= 500 else 2
    vol_price = sum(parts.values())
    # —— 技术面（辅进程产出的日K指标）——
    t = (tech or {}).get(r["code"]) or {}
    if t:
        near5 = t.get("vs_ma5")
        # 首板当日必偏离5日线，健康区间放宽到 0~8%；>15% 属乖离过大（鳄鱼派8-10%止盈口径）
        parts["距5日线"] = 10 if near5 is not None and 0 <= near5 <= 8 else \
            6 if near5 is not None and 8 < near5 <= 15 else \
            7 if near5 is not None and -2 <= near5 < 0 else \
            4 if near5 is not None and -5 <= near5 < -2 else 2
        near20 = t.get("vs_ma20")
        parts["距20日线"] = 10 if near20 is not None and near20 >= 0 else 4
        vr = t.get("vol_ratio20")
        parts["20日量比"] = 10 if vr is not None and vr >= 2 else 7 if vr and vr >= 1.5 \
            else 4 if vr and vr >= 1 else 2
        sp = t.get("to_high60")
        # to_high60 = 现价距60日最高价的空间；≈0 表示创新高→上方无套牢盘（最优，非最差）
        parts["距60日高"] = 8 if sp is not None and sp <= 1 else 6 if sp is not None and sp <= 6 \
            else 4 if sp is not None and sp <= 15 else 2
        chg20 = t.get("chg20")
        parts["20日位置"] = 7 if chg20 is not None and -10 <= chg20 <= 15 else \
            5 if chg20 is not None and 15 < chg20 <= 30 else 2
        tech_score = sum(v for k, v in parts.items()
                         if k in ("距5日线", "距20日线", "20日量比", "距60日高", "20日位置"))
        tech_ok = True
    else:
        tech_score = 22.5
        tech_ok = False
    total = round(vol_price + tech_score, 1)
    star = "首选" if total >= 75 else "次选" if total >= 60 else "观察" if total >= 45 else "回避"
    bt = _board_type(r)
    eligible = bt != "一字板"          # 一字板无筹码可打，只能竞价观察
    if r["zbc"] >= 3:
        play, play_note = "放弃", f"炸板{r['zbc']}次，封板质量差"
    elif bt == "一字板":
        play, play_note = "竞价定生死", "一字板无筹码可打，只能看竞价封单是否延续"
    elif bt == "T字板":
        play, play_note = "可打·需竞价强", "T字板次日竞价须红盘放量，否则放弃"
    elif bt == "早盘换手板":
        play, play_note = "首选打板", "早盘换手板资金主动性强，次日高开概率高"
    elif bt == "上午换手板":
        play, play_note = "可打", "上午换手板，需盯竞价量能"
    else:
        play, play_note = "谨慎", "午后板次日溢价通常较低"
    return {"code": r["code"], "name": r["name"], "hy": r["hy"], "lbc": r["lbc"],
            "board_type": bt, "fcb": fcb, "fdzb": fz, "fbt": f, "zbc": r["zbc"],
            "hs": hs, "ltsz_yi": lt, "fund_yi": r["fund_yi"], "amt_yi": r["amt_yi"],
            "risk": ("高位龙头·打板风险大，优先看竞价" if r["lbc"] >= 4
                     else "3板高位·只做竞价确认" if r["lbc"] == 3
                     else "2板晋级" if r["lbc"] == 2 else ""),
            "vol_price": round(vol_price, 1), "tech": round(tech_score, 1),
            "tech_ok": tech_ok, "total": total, "star": star, "eligible": eligible,
            "play": play, "play_note": play_note,
            "parts": parts}


def _grade(rank, p):
    """集群内相对分级（绝对分只作参考，选股必须收敛到 1~2 只）：
    · 炸板≥3次 → 一票否决（封板质量差，次日打板胜率低）
    · 一字板 → 不可打板，降一级
    · 同集群只有头名能当"首选"，第2~3名次选，之后观察"""
    if p["zbc"] >= 3:
        return "回避"
    base = p["star"]
    if p["board_type"] == "一字板":
        base = {"首选": "次选", "次选": "观察", "观察": "观察", "回避": "回避"}[base]
    if rank == 0:
        return base if base in ("首选", "次选", "观察") else "观察"
    if rank >= 1 and base == "首选":
        base = "次选"
    if rank >= 3:
        base = "观察"
    return base


def _cluster_picks(scan, tech, top=5):
    """对「首板集群 + 大类集群」分别选股：集群成员里做量价+技术打分。
    排除一字板不作为打板对象（仍列示但标竞价定生死）。"""
    if not scan:
        return []
    out = []
    seen = set()

    def _one(label, kind, members):
        picks = [_pick_score(r, tech) for r in members]
        picks.sort(key=lambda x: (x["zbc"] >= 3, -x["total"]))
        keys = []
        for p in picks:
            if p["code"] in seen:
                continue
            keys.append(p)
            if len(keys) >= top:
                break
        # 分级按「本集群入选后的展示顺序」重算（跨集群去重会让原 rank 错位）
        for i, p in enumerate(keys):
            p["rank"] = i + 1
            p["star"] = _grade(i, p)
        for p in keys:
            seen.add(p["code"])
        if keys:
            out.append({"cluster": label, "kind": kind, "picks": keys})

    for c in scan["clusters"][:6]:
        _one(c["hy"], "细分", c["members"])
    for c in scan["cats"][:4]:
        rows = []
        for r in _zt_rows():
            if c["cat"] in (r["cats"] or []):
                rows.append(r)
        _one(c["cat"] + "集群", "大类", rows)
    return out


def _sector_scan():
    """集群内「全票扫描」：读辅进程 90 日原始指标 → 打分 → 当日买/次日买分档。

    设计要点（专家小组口径）：
    · 集群是"板块被资金选中"的信号，**买点优先落在同板块尚未大涨的票**上；
    · 形态看 90 日（覆盖完整涨跌周期）：均线结构 + 60日分位 + 平台/均线依托；
    · 量价看结构不看单日：涨日均额/跌日均额、5日量/20日量、回调是否缩量；
    · 硬性排除：成交额<3000万、创60日新低、上市不足（<62根K线辅进程已筛）。
    """
    snap = _load_prod_snap()
    if not snap:
        return None
    pool = snap.get("pool_tech") or []
    if not pool:
        return None
    # 名称/涨跌幅：腾讯批量补（东财池只覆盖涨停票）。注意 _tx_code 对北交所返回 None，
    # 必须先过滤，否则 "a,b,None" 拼接抛错会让整批名称全部丢失（踩过）。
    codes = [r.get("full") or r.get("code") for r in pool]
    qt = {}
    tcodes = []
    for c in codes:
        t = _tx_code(str(c).split(".")[0])
        if t:
            tcodes.append((str(c).split(".")[0], t))
    for i in range(0, len(tcodes), 60):
        chunk = tcodes[i:i + 60]
        try:
            got = _tencent_quotes([t for _, t in chunk])
            for c6, t in chunk:
                if t in got:
                    qt[c6] = got[t]
        except Exception:
            pass
    with LOCK:
        zt_codes = {str(p.get("c")) for p in (_ZT_RAW.get("pool") or [])}
    # 盘中半日数据折算：量比/成交额按已交易时间还原成「全天预估」，
    # 否则量比中位数≈0.33，全市场被误判缩量、当日买条件永不成立。
    prog = _intraday_prog()
    adj = prog < 0.999
    hy2cluster = {}
    out = []
    for r in pool:
        code = r.get("code")
        q = qt.get(code) or {}
        pct = q.get("pct")
        amt_yi = q.get("amount_yi") or r.get("amt_yi") or 0
        amt_est = (amt_yi / prog) if (amt_yi and adj) else amt_yi
        vr_raw = r.get("vol_ratio20")
        vr = round(vr_raw / prog, 2) if (vr_raw is not None and adj) else vr_raw
        is_zt = code in zt_codes
        hard_out = None
        if amt_est and amt_est < 0.3:
            hard_out = "成交额<3000万"
        elif (r.get("to_low60") or 0) <= 0.5:
            hard_out = "创60日新低"
        parts = {}
        # A 趋势结构 25
        parts["均线结构"] = 10 if r.get("ma_multi") else 4
        parts["站上20日线"] = 8 if (r.get("vs_ma20") or -99) >= 0 else 3
        parts["站上60日线"] = 7 if (r.get("vs_ma60") or -99) >= 0 else 2
        # B 量价配合 25
        ud = r.get("up_dn_vol")
        parts["涨跌量比"] = 10 if ud and ud >= 1.5 else 8 if ud and ud >= 1.2 \
            else 5 if ud and ud >= 1 else 2
        vt = r.get("vol_trend5_20")
        parts["量能趋势"] = 8 if vt and 1 <= vt <= 2.5 else 5 if vt and 2.5 < vt <= 4 \
            else 6 if vt and 0.7 <= vt < 1 else 2 if vt and vt > 4 else 3
        parts["当日量比"] = 7 if vr and 1.2 <= vr <= 3 else 4 if vr and 3 < vr <= 5 \
            else 5 if vr and 0.6 <= vr < 1.2 else 2
        # C 位置 20（越低越好，避免追高）
        pos = r.get("pct_pos60")
        parts["60日位置"] = 20 if pos is not None and 30 <= pos <= 70 else \
            15 if pos is not None and 70 < pos <= 85 else \
            8 if pos is not None and 85 < pos <= 95 else \
            3 if pos is not None and pos > 95 else \
            14 if pos is not None and 15 <= pos < 30 else 6
        # D 形态买点 20
        parts["回调缩量"] = 10 if r.get("shrink_pull") else 0
        parts["平台突破"] = 10 if r.get("plat_break") else 0
        score = sum(parts.values())
        # E 风险扣分
        risk = []
        if (r.get("vs_ma5") or 0) > 15:
            score -= 8
            risk.append("5日线乖离>15%")
        if (r.get("chg5") or 0) > 15:
            score -= 6
            risk.append("5日涨超15%追高")
        score = max(0, min(100, round(score, 1)))
        # 买点分档
        if hard_out:
            tag, buy = "排除", hard_out
        elif is_zt:
            tag, buy = "涨停票", "次日回踩买：竞价强且不破5日线再介入"
        elif r.get("plat_break") and vr and 1.2 <= vr <= 3.5 and (r.get("vs_ma5") or 0) <= 8 \
                and pos is not None and pos <= 85 and score >= 58:
            tag, buy = "当日买", "突破+温和放量+乖离<8%；14:30 后确认不回落再介入（上午信号只观察）"
        elif r.get("shrink_pull") and vr and 0.4 <= vr <= 1.0 \
                and -4 <= (r.get("vs_ma5") or 99) <= 4 \
                and (r.get("vs_ma20") or -99) >= -2 and pos is not None and pos <= 85 \
                and score >= 55:
            tag, buy = "次日买", "缩量回踩不破均线；次日不破今日低点再进，破位即弃"
        elif score >= 55:
            tag, buy = "观察", "形态未完全成型，等量能或位置确认"
        else:
            tag, buy = "观察", "结构一般"
        out.append({
            "code": code, "name": q.get("name") or code, "pct": pct,
            "hy": r.get("hy"), "kind": r.get("kind"), "is_zt": is_zt,
            "score": score, "parts": parts, "risk": risk,
            "tag": tag, "buy": buy,
            "close": q.get("price") or r.get("close"),
            "pct_pos60": pos, "to_high60": r.get("to_high60"),
            "vs_ma5": r.get("vs_ma5"), "vs_ma20": r.get("vs_ma20"),
            "chg5": r.get("chg5"), "chg20": r.get("chg20"), "chg60": r.get("chg60"),
            "vol_ratio20": vr, "vol_trend5_20": vt, "up_dn_vol": ud,
            "amt_yi": round(amt_est, 2) if amt_est else None,
        })
    out.sort(key=lambda x: -x["score"])
    grp = lambda t: [x for x in out if x["tag"] == t]
    return {
        "ts": snap.get("ts"), "total": len(out), "prog": round(prog, 3), "adj": adj,
        "sectors": sorted({r.get("hy") for r in pool if r.get("hy")}),
        "today": grp("当日买")[:8], "next": grp("次日买")[:8],
        "watch": grp("观察")[:6], "zt": grp("涨停票")[:8],
        "out_n": len(grp("排除")),
    }


def _board_list(picks, top=10):
    """跨集群汇总「次日打板清单」：只保留可打板(非一字)且首选/次选的票，
    同票多集群命中取最高分并记录归属，按总分降序。回答"发现之后，明天打谁"。"""
    pool = {}
    for g in picks or []:
        for p in g.get("picks") or []:
            if not p.get("eligible") or p.get("star") not in ("首选", "次选"):
                continue
            k = p["code"]
            old = pool.get(k)
            if old is None or p["total"] > old["total"]:
                pool[k] = dict(p, cluster=g["cluster"], cluster_kind=g["kind"])
    return sorted(pool.values(), key=lambda x: -x["total"])[:top]


# ================= m28 候选池实时跟踪 =================
# 定位：m27 负责"发现"（选出当日买/次日买/涨停票），m28 负责"跟踪到出信号"。
# 三个时点：9:15-9:25 竞价跟踪 → 9:30-14:30 盘中跟踪 → 14:30 定点出信号。
_TRACK_PATH = ROOT / "gator_v2" / "data" / "tracklist.json"
_TRACK_HIST = ROOT / "gator_v2" / "data" / "track_hist"
_TRACK = {"items": {}, "date": None, "signal": None, "env": None}


def _dstr(d=None):
    return (d or datetime.now()).strftime("%Y%m%d")


def _track_load():
    """启动时从磁盘恢复（重启后跟踪清单与已出信号不丢）。"""
    try:
        obj = json.loads(_TRACK_PATH.read_text(encoding="utf-8"))
        with LOCK:
            _TRACK["items"] = obj.get("items") or {}
            _TRACK["date"] = obj.get("date")
            _TRACK["signal"] = obj.get("signal")
        return True
    except Exception:
        return False


def _track_save():
    try:
        _TRACK_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOCK:
            items = _TRACK.get("items") or {}
            # TICK 的 seq（60 点×3 数）纯属内存态，落盘只为重启恢复——
            # 带着它会让 tracklist.json 从 20KB 涨到 80KB+，每 5 分钟白写一次。剥掉。
            slim = {}
            for c, it in items.items():
                d = dict(it)
                tk = d.get("tick")
                if isinstance(tk, dict) and "seq" in tk:
                    d["tick"] = {k: v for k, v in tk.items() if k != "seq"}
                slim[c] = d
            obj = {"ts": time.time(), "date": _TRACK.get("date"),
                   "items": slim, "signal": _TRACK.get("signal")}
        _TRACK_PATH.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        print(f"[m28] 保存失败: {e}", flush=True)


def _track_sync(scan):
    """把 m27 全票扫描选出的票同步进跟踪清单。

    规则：只新增、**不覆盖**已记录的 pick_* 字段（保证"当初为什么选它"可追溯）；
    已 failed/expired 的不复活（防"破位后又拉回"骗人回场）；超 3 个自然日的清出。
    """
    if not scan:
        return 0
    today = _dstr()
    now = time.time()
    added = 0
    # 新入池票的「入选时」指标：scan 行自带就用；缺失的用 .day + 实时价真算补齐
    # （三轮复验 P0-3：禁止再写死 close/pct=None，算不出也必须写清 missing 原因）
    cand = []
    for key in ("today", "next", "zt"):
        for r in (scan.get(key) or []):
            c = str(r.get("code") or "")
            if c and c not in cand:
                cand.append(c)
    _quotes = {}
    if cand:
        try:
            _quotes = (_quote_snapshot(cand) or {}).get("quotes") or {}
        except Exception as e:
            print(f"[m28] 报价快照失败（指标将按 .day 兜底）: {e}", flush=True)
    with LOCK:
        items = _TRACK["items"]
        # 清理过期（只看 pick_date，超过 3 天的必然已失效）
        try:
            cut = datetime.now() - __import__("datetime").timedelta(days=3)
            for c in [c for c, v in items.items()
                      if str(v.get("pick_date") or "") < cut.strftime("%Y%m%d")]:
                items.pop(c, None)
            # 候选池表是「每票一行当前状态」，过期票同步清掉（历史在 track_snap/track_event）
            if STORE:
                _cc = STORE.conn()
                if _cc:
                    _cc.execute("DELETE FROM track_item WHERE pick_date < ?",
                                (cut.strftime("%Y%m%d"),))
        except Exception:
            pass
        for key in ("today", "next", "zt"):
            for r in (scan.get(key) or []):
                code = str(r.get("code") or "")
                if not code or code in items:
                    continue
                vals = {"pick_price": r.get("close"), "pick_pct": r.get("pct"),
                        "pos60": r.get("pct_pos60"), "vs_ma5": r.get("vs_ma5"),
                        "vr": r.get("vol_ratio20")}
                mres = None
                if any(v is None for v in vals.values()):
                    try:
                        mres = QM.compute(code, _quotes.get(code), today=today)
                    except Exception as e:
                        mres = {"ok": False, "missing": [f"compute_err:{type(e).__name__}"],
                                "src": "none", "as_of": None, "method": str(e)}
                if mres:
                    for k, mk in (("pick_price", "close"), ("pick_pct", "pct"),
                                  ("pos60", "pos60"), ("vs_ma5", "vs_ma5"), ("vr", "vr")):
                        if vals[k] is None and mres.get(mk) is not None:
                            vals[k] = mres[mk]
                items[code] = {
                    "code": code, "name": r.get("name"), "hy": HYN.display(r.get("hy")),
                    "tag": r.get("tag"), "score": r.get("score"),
                    "pick_ts": now, "pick_date": today,
                    "pick_price": vals["pick_price"], "pick_pct": vals["pick_pct"],
                    "pos60": vals["pos60"], "vs_ma5": vals["vs_ma5"],
                    "vr": vals["vr"], "amt_yi": r.get("amt_yi"),
                    "metric_src": (mres or {}).get("src") if mres else "m27_scan",
                    "metric_as_of": (mres or {}).get("as_of") if mres else None,
                    "metric_missing": (mres or {}).get("missing") if mres else [],
                    "metric_method": (mres or {}).get("method") if mres else None,
                    "pick_low": None, "pick_vwap": None,
                    "buy_rule": r.get("buy"), "state": "watching",
                    "state_note": "已入选，等待跟踪", "state_ts": now,
                    "hist": [], "last": None, "auction": None,
                }
                added += 1
        _TRACK["date"] = today
    if added:
        print(f"[m28] 新入跟踪 {added} 只", flush=True)
        _track_save()
        if STORE:
            for c in [c for c, v in (_TRACK.get("items") or {}).items()
                      if v.get("pick_date") == today]:
                STORE.upsert_item(_TRACK["items"][c])
    return added


def _track_env():
    """环境快照，供否决用：温度卡总分 / 跌停家数 / 跌超5% / 全A量能比。"""
    with LOCK:
        m2 = STATE.get("modules", {}).get("m2") or {}
        wa = dict(WHOLE_A)
    return {"temp": m2.get("total"), "rating": m2.get("rating"),
            "ld": m2.get("limit_down"), "dn5": m2.get("dn5"),
            "vol_ratio": wa.get("ratio"), "vol_grade": wa.get("grade")}


def _track_env_block(env):
    """环境是否构成否决。返回 (等级, 说明)，等级 ∈ None/soft/hard。
    soft = 降级（信号照出但标不可买）；hard = 系统性杀跌（直接 failed）。"""
    if not env:
        return None, ""
    ld, dn5, temp = env.get("ld"), env.get("dn5"), env.get("temp")
    if isinstance(ld, (int, float)) and isinstance(dn5, (int, float)) and (ld >= 40 or dn5 >= 300):
        return "hard", f"系统性杀跌（跌停{ld}家/跌超5%{dn5}家）"
    why = []
    if isinstance(ld, (int, float)) and ld >= 20:
        why.append(f"跌停{ld}家≥20")
    if isinstance(temp, (int, float)) and temp < 30:
        why.append(f"温度{temp}分<30")
    vr = env.get("vol_ratio")
    if isinstance(vr, (int, float)) and vr < 0.7:
        why.append(f"量能萎缩至昨日的{vr*100:.0f}%")
    if why:
        return "soft", "环境不利：" + "/".join(why) + "，信号仅观察"
    return None, ""


def _auction_grade(amt_yi, base_amt_yi):
    """竞价额分档评级。基准＝入选日成交额（已折算全天口径）。
    绝对下限 1500 万：低于此不论占比都算无效（小票一次大单就能骗人）。"""
    if not amt_yi:
        return None, ""
    if amt_yi < 0.15:
        return "无效", f"竞价额{amt_yi:.2f}亿<1500万·无人接"
    r = (amt_yi / base_amt_yi * 100) if base_amt_yi else None
    if r is None:
        return "无效", f"竞价额{amt_yi:.2f}亿"
    if r >= 8:
        return "强抢", f"竞价额{amt_yi:.2f}亿·占昨日{r:.1f}%·资金真抢"
    if r >= 4:
        return "积极", f"竞价额{amt_yi:.2f}亿·占昨日{r:.1f}%"
    if r >= 1.5:
        return "正常", f"竞价额{amt_yi:.2f}亿·占昨日{r:.1f}%"
    return "清淡", f"竞价额{amt_yi:.2f}亿·仅占昨日{r:.1f}%，承接不足"


def _track_eval(it, q, env, hm):
    """单票判定 → (state, note, checks)。状态单向流转，failed/expired 一旦成立锁定。"""
    state = it.get("state") or "watching"
    if state in ("failed", "expired"):
        return state, it.get("state_note"), None
    tag = it.get("tag")
    price, vwap = q.get("price"), q.get("vwap")
    low, high, pct = q.get("low"), q.get("high"), q.get("pct")
    vr = q.get("vr")
    pick_low = it.get("pick_low") or low
    pick_price = it.get("pick_price")
    is_t = it.get("pick_date") == _dstr()      # 是否仍在入选当天

    lvl, why = _track_env_block(env)
    if lvl == "hard":
        return "failed", why, None

    # 盘前 / 竞价期
    if hm < 555:
        return "watching", "盘前，等待竞价", None
    if 555 <= hm < 570:
        fake = hm < 560
        if pct is None:
            return "watching", "竞价中", None
        # 涨停票是例外：它的买点本身就在竞价（打板/接力），必须在这里判定，
        # 不能被"竞价期只记录不判定"一刀切拦掉（否则该档永远出不了信号）。
        if tag == "涨停票" and not fake and pct >= 3:
            if lvl == "soft":
                return "degraded", f"{why}｜竞价高开{pct:+.2f}%≥3%", None
            return "confirmed", f"竞价高开{pct:+.2f}%≥3%·真实口径（9:20后），竞价接力成立", None
        return "watching", f"竞价{'假单期' if fake else '真实口径'} 高开{pct:+.2f}%", None

    # 破位失效（跌破入选日低点 0.5%）
    if low is not None and pick_low and low < pick_low * 0.995:
        return "failed", f"跌破入选日低点{pick_low}（现最低{low}）", None

    # —— 分档判定 ——
    if tag == "当日买":
        if not is_t:
            return "expired", "当日买窗口已过（T日14:30未确认）", None
        if hm < 870:
            return "watching", f"等 14:30 定点确认（现{pct:+.2f}%）" if pct is not None \
                else "等 14:30 定点确认", None
        checks = []
        if price and vwap:
            checks.append((price >= vwap, f"{'站上' if price >= vwap else '跌破'}均价{vwap}"))
        if price and high:
            gap_hi = (price / high - 1) * 100
            checks.append((gap_hi >= -3, f"距日高{gap_hi:+.1f}%"))
        if pick_low and low:
            checks.append((low >= pick_low * 0.995, f"日低{low}未破入选低点{pick_low}"))
        if vr:
            checks.append((0.8 <= vr <= 4.0, f"量比{vr}"))
        else:
            checks.append((True, "量比缺失"))
        if pct is not None:
            checks.append((pct <= 7, f"涨幅{pct:+.1f}%≤7%"))
        # TICK：只用**明确方向**的标签加减分，不用裸比例——
        # 主动买占比 45~55% 是常态噪声，拿它当判据会让判定随机翻转。
        # 「多空均衡/无量」= 没有信息，不加项，保持分母稳定。
        tk = it.get("tick") or {}
        _tkt = tk.get("tag")
        if _tkt in ("主动砸盘", "承接受阻", "对倒换手"):
            checks.append((False, f"TICK {_tkt}"))
        elif _tkt in ("主力扫货", "惜售抗跌"):
            checks.append((True, f"TICK {_tkt}"))
        ok = sum(1 for c, _ in checks if c)
        bad = len(checks) - ok
        detail = "、".join(("✓" if c else "✗") + s for c, s in checks)
        if bad >= 2:
            return "failed", f"14:30确认失败（{ok}/{len(checks)}）{detail}", checks
        if bad == 1:
            return "watching", f"14:30仅差1项（{ok}/{len(checks)}）{detail}", checks
        if lvl == "soft":
            return "degraded", f"{why}｜{detail}", checks
        return "confirmed", f"14:30确认通过｜{detail}", checks

    if tag == "次日买":
        if is_t:
            return "watching", "T日入选，次日起跟踪买点", None
        if pct is None:
            return "watching", "无行情", None
        # 次日：低开不破入选日低点 → 直接确认；高开 → 等回踩
        if pct < 0:
            if pick_low and low and low >= pick_low * 0.995:
                if lvl == "soft":
                    return "degraded", f"{why}｜低开{pct:+.1f}%未破入选低点", None
                return "confirmed", f"低开{pct:+.1f}%且未破入选日低点{pick_low}，回踩买点成立", None
            return "failed", f"低开{pct:+.1f}%并跌破入选日低点{pick_low}", None
        # 高开：需回踩不破5日线（用入选时 vs_ma5 近似当日5线位置）
        vs5 = it.get("vs_ma5")
        if vs5 is not None and price and it.get("pick_price"):
            ma5 = it["pick_price"] / (1 + vs5 / 100)
            if price >= ma5:
                if lvl == "soft":
                    return "degraded", f"{why}｜高开{pct:+.1f}%站在5线{ma5:.2f}上", None
                return "confirmed", f"高开{pct:+.1f}%且站上5日线{ma5:.2f}，等回踩不破再进", None
            return "watching", f"高开{pct:+.1f}%但已跌破5日线{ma5:.2f}，等回踩企稳", None
        return "watching", f"高开{pct:+.1f}%，等回踩确认", None

    if tag == "涨停票":
        if is_t:
            return "watching", "T日涨停，次日竞价判定接力", None
        if pct is None:
            return "watching", "无行情", None
        if pct >= 3:
            if lvl == "soft":
                return "degraded", f"{why}｜竞价高开{pct:+.1f}%≥3%", None
            return "confirmed", f"竞价高开{pct:+.1f}%≥3%，可打板/竞价接力", None
        if pct >= 0:
            return "watching", f"竞价高开{pct:+.1f}%，力度不足（需≥3%）", None
        return "watching", f"竞价低开{pct:+.1f}%，等回封或放弃", None

    return "watching", "", None


def _tick_brief(tk):
    """TICK 精简版：挂到跟踪项上，只保留判定必需字段 + 短序列。
    整个 seq（240点）塞进 tracklist.json 会让文件从 20KB 涨到 1MB+，所以截尾 60 点。"""
    if not tk:
        return None
    f = tk.get("flow") or {}
    w1 = tk.get("w1") or {}
    w5 = tk.get("w5") or {}
    cu = tk.get("cumul") or {}
    su = tk.get("surge") or {}
    dv_ = tk.get("diverge") or {}
    return {"tag": f.get("tag"), "lvl": f.get("lvl"), "note": f.get("note"),
            "ratio": f.get("ratio"), "above_vwap": f.get("above_vwap"),
            "net": w1.get("net"), "dv": w1.get("dv"), "amp": w1.get("amp"),
            "pct1": w1.get("pct"), "pct5": w5.get("pct"),
            "zangsu": tk.get("zangsu"), "vwap": tk.get("vwap"),
            "sealed": tk.get("sealed"), "opened": tk.get("opened"),
            "seal_vol": tk.get("seal_vol"), "seal": f.get("seal"),
            "vs_pick": tk.get("vs_pick"),
            # 全天累计（精简：不带 curve，避免 tracklist.json 膨胀）
            "cum": {"ratio": cu.get("ratio"), "net": cu.get("net"),
                    "amt_yi": cu.get("amt_yi"),
                    "ratio_trend": cu.get("ratio_trend"),
                    "ratio_base": cu.get("ratio_base"),
                    "note": cu.get("note")} if cu else None,
            # 累计vs窗口背离（转向信号，比单看任一边都早）
            "diverge": {"tag": dv_.get("tag"), "lvl": dv_.get("lvl"),
                        "note": dv_.get("note")} if dv_ else None,
            # 异动（急拉/急跌）
            "surge": {"tag": su.get("tag"), "lvl": su.get("lvl"),
                      "chg": su.get("chg"), "dur": su.get("dur"),
                      "speed": su.get("speed"), "hm": su.get("hm"),
                      "heavy": su.get("heavy"), "note": su.get("note")} if su else None,
            "seq": (tk.get("seq") or [])[-60:], "ts": tk.get("ts")}


def _track_round(force=False):
    """一轮跟踪：拉快照 → 逐票判定 → 定点出信号（14:30 只出一次）。

    —— 已结案的票仍然拉行情（重要）——
    `failed/expired` 只冻结**判定结论**（不复活、不给买入信号），但价格、TICK、
    盘口必须继续实时刷新。否则「系统性杀跌」一刀把全池锁死之后，跟踪页就是一屏
    死数据——恰恰在杀跌当天，最需要看的是「跌下来有没有资金接、谁先回封」。
    结案票走 `_terminal` 分支：只更新 last/tick，不碰 state/state_note/state_ts。
    """
    with LOCK:
        items = dict(_TRACK["items"])
    if not items:
        return {"n": 0}
    now = datetime.now()
    hm = now.hour * 60 + now.minute
    today = _dstr()
    # 结案票：仅刷新行情，不参与状态流转
    terminal = {c for c, v in items.items() if v.get("state") in ("failed", "expired")}
    live = items                     # 全量都拉，结案票也要价格
    tcodes = []
    for c in live:
        t = _tx_code(c)
        if t:
            tcodes.append((c, t))
    # —— 行情源：本地 TQ 优先，腾讯只补 TQ 给不了的字段 ——
    # 腾讯是外网 HTTP，会静默失败（见 _tq_rich 说明）；TQ 走 dll 稳定。
    # 顺序：先 TQ 铺底 → 腾讯回来只填 None 的字段（换手率/涨停价/流通市值/真实量比），
    # 这样即使腾讯彻底挂掉，核心判定字段（价/涨幅/均价/量比/高低）依然是全的。
    qt = _tq_rich(list(live.keys()))
    for i in range(0, len(tcodes), 60):
        chunk = tcodes[i:i + 60]
        got = _tencent_rich([t for _, t in chunk])
        for c6, t in chunk:
            if t not in got:
                continue
            row = got[t]
            if c6 in qt:
                for k, v in row.items():
                    if v is not None and qt[c6].get(k) is None:
                        qt[c6][k] = v
            else:
                qt[c6] = row
    env = _track_env()
    with LOCK:
        _TRACK["env"] = env
    # TICK（辅进程 3s 采样，锁外取好再进循环）
    tmap = _tick_items()
    # 诊断计数：跟踪「不动」时，要能区分是「没发出请求」还是「请求没返回数据」。
    # 这两种都表现为 last 冻结，但解法完全不同（前者是代码/代码格式问题，
    # 后者是数据源问题），没有这组数就只能靠猜。
    with LOCK:
        _TRACK["diag"] = {"hm": now.strftime("%H:%M:%S"), "live": len(live),
                          "terminal": len(terminal),
                          "codes": len(tcodes), "qt": len(qt), "tick": len(tmap)}
    # 竞价额：9:15-9:25 用当前成交额当竞价额（竞价期成交额≈竞价累计）
    in_auction = 555 <= hm < 570
    changed = 0
    snap_rows, auc_rows, evt_rows = [], [], []
    with LOCK:
        for c, it in live.items():
            q = qt.get(c)
            if not q:
                continue
            # 首次拿到快照时补记入选日低点/均价（作为后续失效基准）
            if it.get("pick_low") is None and q.get("low"):
                it["pick_low"] = q["low"]
            if it.get("pick_vwap") is None and q.get("vwap"):
                it["pick_vwap"] = q["vwap"]
            if in_auction:
                g, gtxt = _auction_grade(q.get("amount_yi"), it.get("amt_yi"))
                it["auction"] = {"gap": q.get("pct"), "amt_yi": q.get("amount_yi"),
                                 "grade": g, "note": gtxt, "hm": now.strftime("%H:%M:%S"),
                                 "fake": hm < 560}
                auc_rows.append({"code": c, "gap": q.get("pct"), "amt_yi": q.get("amount_yi"),
                                 "grade": g, "fake": hm < 560, "note": gtxt})
            # TICK 必须在 _track_eval 之前挂上——当日买 14:30 确认要用它加分/扣分
            it["tick"] = _tick_brief(tmap.get(c))
            last = {"price": q.get("price"), "pct": q.get("pct"),
                    "high": q.get("high"), "low": q.get("low"),
                    "vwap": q.get("vwap"), "vr": q.get("vr"),
                    "amt_yi": round(q.get("amount_yi") or 0, 2),
                    "turnover": q.get("turnover"),
                    "hm": now.strftime("%H:%M:%S")}
            if c in terminal:
                # 结案票：行情/TICK 照常刷新（盘中还能看承接、看回封、看异动），
                # 但 state / state_note / state_ts 一律不动——「失效不可复活」这条
                # 规则锁的是**判定**，不是**数据**。checks 也保留失效当时的那份，
                # 否则前端会看到「已失效」却配一组重新算出来的勾叉，自相矛盾。
                it["last"] = last
                snap_rows.append(dict(last, code=c, state=it.get("state")))
                continue
            st, note, checks = _track_eval(it, q, env, hm)
            if st != it.get("state"):
                prev = it.get("state")
                it.setdefault("hist", []).append(
                    {"ts": time.time(), "hm": now.strftime("%H:%M:%S"),
                     "from": prev, "to": st, "note": note})
                it["state"] = st
                evt_rows.append((c, prev, st, note))
                changed += 1
            it["state_note"] = note
            it["state_ts"] = time.time()
            it["checks"] = [{"ok": cc, "label": ss} for cc, ss in (checks or [])]
            it["last"] = last
            snap_rows.append(dict(last, code=c, state=st))
    # —— 落库（锁外，DB 慢也不能卡住盯盘线程）——
    if STORE:
        try:
            for c, f_, t_, n_ in evt_rows:
                STORE.log_event(c, f_, t_, n_)
                it = live.get(c)
                if it:
                    STORE.upsert_item(it)      # 状态变更时同步 item 表
            if auc_rows:
                STORE.log_auction(auc_rows)
            # 快照节流 5 分钟一次（20 票 × 48 轮/天 ≈ 960 条，足够回看盘中走势）
            if snap_rows and time.time() - float(_TRACK.get("last_snap_ts") or 0) >= 300:
                STORE.log_snap(snap_rows)
                with LOCK:
                    _TRACK["last_snap_ts"] = time.time()
        except Exception as e:
            print(f"[m28] 落库异常: {e}", flush=True)
    # —— 14:30 定点信号（只出一次，落盘） ——
    sig_now = None
    if force or (870 <= hm <= 895):
        with LOCK:
            already = (_TRACK.get("signal") or {}).get("date") == today
        if not already:
            sig_now = _track_signal(env)
            with LOCK:
                _TRACK["signal"] = sig_now
            _track_archive(sig_now)
            if STORE:
                STORE.log_signal(sig_now)
            print(f"[m28] 14:30 信号已出：确认 {len(sig_now.get('confirmed') or [])} 只 / "
                  f"降级 {len(sig_now.get('degraded') or [])} / 失效 {len(sig_now.get('failed') or [])}",
                  flush=True)
    # JSON 热备降频：有了 SQLite 存完整历史，JSON 只需保证"重启能快速恢复"，
    # 改为状态变化时立即写 + 其余每 5 分钟写一次（原来每 60s 整份重写 13KB 纯属浪费 IO）。
    if changed or sig_now or time.time() - float(_TRACK.get("last_save_ts") or 0) >= 300:
        _track_save()
        with LOCK:
            _TRACK["last_save_ts"] = time.time()
    return {"n": len(live), "changed": changed, "signal": bool(sig_now)}


def _track_signal(env):
    """生成 14:30 定点信号快照：现在能买的 / 降级的 / 已失效的。"""
    with LOCK:
        items = dict(_TRACK["items"])
    confirmed, degraded, failed, waiting = [], [], [], []
    for c, it in items.items():
        row = {"code": c, "name": it.get("name"), "hy": it.get("hy"),
               "tag": it.get("tag"), "score": it.get("score"),
               "price": (it.get("last") or {}).get("price"),
               "pct": (it.get("last") or {}).get("pct"),
               "vwap": (it.get("last") or {}).get("vwap"),
               "vr": (it.get("last") or {}).get("vr"),
               "note": it.get("state_note"),
               "checks": it.get("checks") or [],
               "buy_rule": it.get("buy_rule")}
        st = it.get("state")
        (confirmed if st == "confirmed" else
         degraded if st == "degraded" else
         failed if st in ("failed", "expired") else
         waiting).append(row)
    confirmed.sort(key=lambda r: -(r.get("score") or 0))
    degraded.sort(key=lambda r: -(r.get("score") or 0))
    lvl, why = _track_env_block(env)
    return {"ts": time.time(), "date": _dstr(),
            "hm": datetime.now().strftime("%H:%M:%S"),
            "env": env, "env_block": why,
            "confirmed": confirmed, "degraded": degraded,
            "failed": failed, "waiting": waiting[:10],
            "verdict": (f"14:30 定点复核：可买 {len(confirmed)} 只"
                        + (f"（已降级 {len(degraded)} 只因{why}）" if degraded else "")
                        + (f"，失效 {len(failed)} 只" if failed else ""))}


def _track_archive(sig):
    try:
        _TRACK_HIST.mkdir(parents=True, exist_ok=True)
        p = _TRACK_HIST / f"{_dstr()}.json"
        obj = {"signal": sig}
        if p.exists():
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                obj["signal"] = sig
            except Exception:
                pass
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        print(f"[m28] 归档失败: {e}", flush=True)


def _score_m28():
    """输出模块：跟踪清单 + 14:30 信号 + 环境。"""
    with LOCK:
        items = dict(_TRACK["items"])
        sig = _TRACK.get("signal")
        env = _TRACK.get("env") or {}
    # 旧日信号不能挂到今日：tracklist.json 里恢复的 signal 带 date，
    # 不校验日期会出现「今天 12:12 页面写 14:30 信号已出（14:36:04）」。
    today = _dstr()
    sig_today = sig if (isinstance(sig, dict) and str(sig.get("date") or "") == today) else None
    rows = []
    for c, it in items.items():
        # state_hm 跨日消歧：结案状态（failed/expired）可能留在昨天，只给 HH:MM
        # 会被读成「今天 13:51」。非今天的加 MM-DD 前缀。
        _sts = it.get("state_ts")
        _state_hm = None
        if _sts:
            _dt = datetime.fromtimestamp(_sts)
            _state_hm = (_dt.strftime("%m-%d %H:%M") if _dt.date() != datetime.now().date()
                         else _dt.strftime("%H:%M:%S"))
        rows.append({
            "code": c, "name": it.get("name"), "hy": it.get("hy"),
            "tag": it.get("tag"), "score": it.get("score"),
            "pick_date": it.get("pick_date"), "pick_price": it.get("pick_price"),
            "pick_pct": it.get("pick_pct"), "pos60": it.get("pos60"),
            "vs_ma5": it.get("vs_ma5"), "vr": it.get("vr"),
            "amt_yi": it.get("amt_yi"), "buy_rule": it.get("buy_rule"),
            "state": it.get("state"), "state_note": it.get("state_note"),
            "state_hm": _state_hm,
            "last": it.get("last"), "checks": it.get("checks") or [],
            "auction": it.get("auction"), "hist": (it.get("hist") or [])[-5:],
            # TICK 主力行为（候选池实时盯盘）：选股模块也吃内外盘，
            # 不只看价格够不够，还要看「有没有人真在主动买」
            "tick": it.get("tick"),
        })
    order = {"confirmed": 0, "degraded": 1, "watching": 2, "failed": 3, "expired": 4}
    rows.sort(key=lambda r: (order.get(r["state"], 9), -(r.get("score") or 0)))
    cnt = {}
    for r in rows:
        cnt[r["state"]] = cnt.get(r["state"], 0) + 1
    return {"title": "候选池跟踪", "ts": time.time(),
            "hm": datetime.now().strftime("%H:%M:%S"),
            "items": rows, "stat": cnt, "signal": sig_today, "signal_stale": sig if not sig_today else None,
            "env": env,
            # 行情源故障要露在接口里：否则前端只会看到一屏「不动」的票，
            # 用户会以为是市场不动、而不是数据断了（见 _tx_fail 说明）
            "tx_err": _TX_ERR["msg"],
            # 诊断：live/codes/qt/tick 四个计数，跟踪不动时一眼看出卡在哪一环
            "diag": _TRACK.get("diag"),
            "note": ("14:30 前只跟踪不判定（当日买须等定点复核）；"
                     "失效一旦成立不再复活") if not sig_today else
                    ("14:30 信号已出（%s）" % (sig_today.get("hm") or ""))}


def track_loop():
    """m28 主循环：9:15-9:25 竞价 10s / 连续竞价 60s / 收盘后归档一次。"""
    _track_load()
    # 启动时把已恢复的跟踪清单全量同步进 item 表（重启后 _track_sync 不会重复加票，
    # 不补这一步会导致库里的 track_item 一直为空）
    if STORE and STORE.init():
        try:
            for _it in (_TRACK.get("items") or {}).values():
                STORE.upsert_item(_it)
            print(f"[m28] 启动同步 {len(_TRACK.get('items') or {})} 只进库", flush=True)
        except Exception as _e:
            print(f"[m28] 启动同步失败: {_e}", flush=True)
    def _publish():
        """算完再写 STATE（_score_m28 内部要拿 LOCK，不能在锁内调，Lock 不可重入）。"""
        out = _score_m28()
        with LOCK:
            STATE["modules"]["m28"] = out
            STATE["sources"]["m28"] = "tencent+em"
    while True:
        try:
            now = datetime.now()
            hm = now.hour * 60 + now.minute
            wd = now.weekday()
            if wd >= 5:
                _publish()
                time.sleep(300)
                continue
            if 545 <= hm < 570:            # 9:05-9:30 竞价期（含盘前预热）
                _track_round()
                _publish()
                time.sleep(10)
                continue
            if 570 <= hm <= 900:           # 9:30-15:00 连续竞价
                # 20s 一档：TICK 是 3s 采的，m28 若还是 60s 刷，
                # 前端看到的「主力行为」就永远滞后——候选池跟踪的价值正在时效。
                _track_round()
                _publish()
                time.sleep(20)
                continue
            if 900 < hm <= 960:            # 15:00-16:00 收盘归档（只做一次）
                with LOCK:
                    done = (_TRACK.get("signal") or {}).get("date") == _dstr()
                if not done and _TRACK.get("items"):
                    _track_round()
                _publish()
                time.sleep(600)
                continue
            _publish()
            time.sleep(300)
        except Exception as e:
            print(f"[m28] 异常: {e}", flush=True)
            time.sleep(20)



# ================= m29 持仓股实时跟踪 =================
# 定位：全套系统里唯一「有仓位」的模块。选股模块错了代价是错过，持仓模块错了代价是亏钱，
# 所以取向相反——选股可激进筛选，持仓必须保守预警。
# 板块数据全部走本地 TQ（get_relation 给行业+概念+地区，含成分股数），不依赖外网行业接口。
_POS = {"rel": {}, "blk": {}, "blk_ts": 0, "mem": {}, "mem_ts": 0,
        "ind": {}, "ind_ts": 0, "spot": {}}
_POS_HY_CACHE_MAX = 400

# —— TICK 产出读取（辅进程 gator_v2/tick_engine.py 写，主服务只读）——
# v5.9.3 起主服务也连正式版（get_market_snapshot 可直接用），但 TICK 引擎仍在
# 辅进程跑：它 3s 一轮独占式逐只采样，与主服务的 15s 循环分开互不拖累；
# 一份文件服务所有池：持仓(pos) / 当日买·涨停票(hot) / 次日买·观察(watch|track) / 涨停池(zt)
_TICK_PATH = ROOT / "gator_v2" / "data" / "tick_feed.json"
_TICK = {"data": None, "ts": 0, "ttl": 40}


def _pos_tick_read():
    """读 TICK 快照（全池共用）。TTL 40s：辅进程 3s 一轮，超过 40s 说明辅进程挂了/收盘。
    返回 {} 而非 None，调用方无需判空。"""
    now = time.time()
    if _TICK["data"] is not None and now - _TICK["ts"] < _TICK["ttl"]:
        return _TICK["data"]
    try:
        st = _TICK_PATH.stat()
        # 文件 mtime 太老 = 辅进程停了，别拿陈数据当实时
        if now - st.st_mtime > 120:
            return {}
        d = json.loads(_TICK_PATH.read_text(encoding="utf-8"))
        _TICK["data"] = d
        _TICK["ts"] = now
        return d
    except Exception:
        return _TICK["data"] or {}


def _tick_items():
    """{code6: tick_item}。所有模块共用这一个入口。"""
    return (_pos_tick_read() or {}).get("items") or {}


def _tqc(code6):
    """6 位代码 → TQ 代码（600519 → 600519.SH）。

    **不能用于 ETF**：159647 以 1 开头会落到默认 .SH，但 159 是深市 ETF。
    见 `_etf_tqc`。
    """
    c = str(code6).split(".")[0].strip()
    if len(c) != 6:
        return str(code6)
    if c.startswith(("6", "9")):
        return c + ".SH"
    if c.startswith(("0", "2", "3")):
        return c + ".SZ"
    if c.startswith(("4", "8")):
        return c + ".BJ"
    return c + ".SH"


def _etf_tqc(code6):
    """ETF 代码后缀：5 开头沪市（51x/56x/58x），1 开头深市（159/150）。

    与股票规则不同的原因：股票 1 开头不存在，ETF 的 159 却在深市。
    直接复用 `_tqc` 会把 159647 派到上交所，取数静默为空。
    """
    c = str(code6).split(".")[0].strip()
    if len(c) != 6:
        return str(code6)
    if c.startswith("5"):
        return c + ".SH"
    if c.startswith(("1", "0", "2", "3")):
        return c + ".SZ"
    return _tqc(c)


def _bench_of(code):
    """按代码前缀选基准指数（与 m1 indices 的 key 对齐）。
    创业板票拿去和上证比会天天"跑赢"，超额是失真的——所以必须分开选。"""
    c = str(code)
    if c.startswith("688"):
        return "科创50"
    if c.startswith("30"):
        return "创业板指"
    if c.startswith(("8", "4")):
        return "中证1000"
    if c.startswith("60"):
        return "上证指数"
    return "深证成指"


def _pos_relation(code6):
    """TQ 反查板块归属（本地，无网络依赖）→
    {hy, hy_code, concepts:[{name,code,n}], region}。结果缓存（板块归属一天内不变）。"""
    code6 = str(code6).split(".")[0]
    if code6 in _POS["rel"]:
        return _POS["rel"][code6]
    if not TQ_OK:
        return None
    try:
        r = _tq_call(tq.get_relation, _tqc(code6)) or []
        out = {"hy": None, "hy_code": None, "concepts": [], "region": None}
        for b in r:
            if not isinstance(b, dict):
                continue
            bt, name, bc = b.get("BlockType"), b.get("BlockName"), b.get("BlockCode")
            try:
                n = int(b.get("GPNume") or 0)
            except Exception:
                n = 0
            if bt == "行业" and not out["hy"]:
                out["hy"], out["hy_code"] = name, bc
            elif bt == "概念" and bc and str(bc) != "0":
                out["concepts"].append({"name": name, "code": bc, "n": n})
            elif bt == "地区":
                out["region"] = name
        # 概念按成分股数排序：成分股越多越可能是真主线（太小的概念噪声大）
        out["concepts"].sort(key=lambda x: -x["n"])
        if len(_POS["rel"]) > _POS_HY_CACHE_MAX:
            _POS["rel"].clear()
        _POS["rel"][code6] = out
        return out
    except Exception as e:
        print(f"[m29] get_relation({code6}) 失败: {e}", flush=True)
        return None


def _blk_spot(codes):
    """批量拉板块指数日K → {block_code: {pct, chg5, close, n}}。
    pct 用「今日/昨收」，chg5 用「今日/5日前」看板块中期强弱。"""
    codes = [c for c in codes if c]
    if not codes or not TQ_OK:
        return {}
    out = {}
    try:
        md = _tq_call(tq.get_market_data, field_list=["Close"], stock_list=codes,
                      count=6, period="1d", dividend_type="none") or {}
        cl = md.get("Close")
        if cl is None:
            return {}
        for c in codes:
            try:
                s = cl[c]
                v = [float(x) for x in s.tolist() if x == x]
                if len(v) < 2:
                    continue
                # iloc[-1]=今日，iloc[-2]=昨收
                pct = round((v[-1] / v[-2] - 1) * 100, 2) if v[-2] else None
                chg5 = round((v[-1] / v[0] - 1) * 100, 2) if len(v) >= 6 and v[0] else None
                out[c] = {"pct": pct, "chg5": chg5, "close": round(v[-1], 2)}
            except Exception:
                continue
    except Exception as e:
        print(f"[m29] 板块日K失败: {e}", flush=True)
    return out


def _pos_rank(code6, blk_code, blk_cache):
    """个股在板块内的涨幅排名分位（0=最强，100=最弱）。
    这是东财行业接口给不了的：光知道"板块涨了"不够，要知道"你在板块里排第几"。"""
    key = blk_code
    mem = _POS["mem"].get(key)
    if mem is None:
        try:
            mem = _tq_call(tq.get_stock_list_in_sector, blk_code, 0) or []
        except Exception:
            mem = []
        _POS["mem"][key] = mem
    mem = [str(x) for x in mem if x]
    # 成分股太多时截断（>400 只的板块排名参考意义下降，且 TQ 拉取变慢）
    if len(mem) > 400:
        return None, len(mem)
    if not mem:
        return None, 0
    if key not in blk_cache:
        pcts = {}
        try:
            md = _tq_call(tq.get_market_data, field_list=["Close"], stock_list=mem,
                          count=2, period="1d", dividend_type="none") or {}
            cl = md.get("Close")
            for m in mem:
                try:
                    v = [float(x) for x in cl[m].tolist() if x == x]
                    if len(v) >= 2 and v[-2]:
                        pcts[str(m).split(".")[0]] = round((v[-1] / v[-2] - 1) * 100, 2)
                except Exception:
                    continue
        except Exception:
            pass
        blk_cache[key] = pcts
    pcts = blk_cache.get(key) or {}
    my = pcts.get(str(code6).split(".")[0])
    if my is None or len(pcts) < 5:
        return None, len(pcts)
    better = sum(1 for v in pcts.values() if v > my)
    return round(better / len(pcts) * 100, 1), len(pcts)


def _pos_ind(code_list):
    """持仓股日K指标（MA/位置/量价），5 分钟缓存。持仓股数量少，开销可控。"""
    now = time.time()
    if now - _POS.get("ind_ts", 0) < 300 and _POS.get("ind"):
        return _POS["ind"]
    if not TQ_OK or not code_list:
        return _POS.get("ind") or {}
    # 直接从纯计算模块取，**不要** import prod_worker：
    # prod_worker 顶层会 _tqchan.load(prefer="prod") + tq.initialize()，
    # 重复 initialize 无必要且历史上曾把主服务通道切走（v5.9.2 前主服务连测试版，
    # 会被切成正式版丢掉 get_pricevol——现在主服务本身就是正式版，但禁令保留）。
    try:
        from gator_v2.calc import ind90 as _ind90
    except Exception:
        _ind90 = None
    tqc = [_tqc(c) for c in code_list]
    out = {}
    try:
        md = _tq_call(tq.get_market_data, field_list=["Close", "High", "Low", "Amount"],
                      stock_list=tqc, count=90, period="1d", dividend_type="none") or {}
        cl_all = md.get("Close")
        if cl_all is None:
            return _POS.get("ind") or {}
        for c6, t in zip(code_list, tqc):
            try:
                cl = [float(x) for x in cl_all[t].tolist() if x == x]
                hi = [float(x) for x in md["High"][t].tolist() if x == x]
                lo = [float(x) for x in md["Low"][t].tolist() if x == x]
                am = [float(x) for x in md["Amount"][t].tolist() if x == x]
                if _ind90 and len(cl) >= 62:
                    out[c6] = _ind90(cl, hi, lo, am)
                elif len(cl) >= 2:
                    out[c6] = {"close": cl[-1]}
            except Exception:
                continue
    except Exception as e:
        print(f"[m29] 持仓日K失败: {e}", flush=True)
    if out:
        _POS["ind"] = out
        _POS["ind_ts"] = now
    return out


def _pos_analyze(p, q, ctx, tk=None):
    """单只持仓的五层分析 + 综合结论。返回 dict（供前端直接渲染）。
    tk = 辅进程 TICK 数据（内外盘/主力行为），缺失时降级为纯日线+快照分析。"""
    code = str(p.get("code"))
    cost = p.get("cost")
    price = q.get("price")
    pct = q.get("pct")
    vr = q.get("vr")
    rel = ctx["rel"].get(code) or {}
    ind = ctx["ind"].get(code) or {}
    bench = p.get("bench") or _bench_of(code)
    mkt = ctx["mkt"]
    mkt_pct = (mkt.get(bench) or {}).get("pct")
    hs300 = (mkt.get("沪深300") or {}).get("pct")
    hy_code = rel.get("hy_code")
    blk = (ctx["blk"].get(hy_code) or {}) if hy_code else {}
    sec_pct = blk.get("pct")
    sec_chg5 = blk.get("chg5")
    rank, sec_n = (None, None)
    if hy_code:
        rank, sec_n = _pos_rank(code, hy_code, ctx["blk_pcts"])

    # —— L1 损益 ——
    pnl_pct = round((price / cost - 1) * 100, 2) if price and cost else None
    pnl_amt = None
    if pnl_pct is not None and p.get("shares"):
        try:
            pnl_amt = round((price - cost) * float(p["shares"]), 2)
        except Exception:
            pnl_amt = None
    days = None
    if p.get("open_date"):
        try:
            from datetime import datetime as _dt
            days = (_dt.now() - _dt.strptime(str(p["open_date"]), "%Y%m%d")).days
        except Exception:
            pass
    zone = None
    lo_, hi_ = p.get("cost_low"), p.get("cost_high")
    if price and (lo_ or hi_):
        if lo_ and price < lo_:
            zone = "低于成本区下沿"
        elif hi_ and price > hi_:
            zone = "高于成本区上沿"
        else:
            zone = "成本区内"

    # —— L2 相对大盘 ——
    excess_mkt = round(pct - mkt_pct, 2) if pct is not None and mkt_pct is not None else None
    excess_hs = round(pct - hs300, 2) if pct is not None and hs300 is not None else None

    # —— L3 相对板块 ——
    excess_sec = round(pct - sec_pct, 2) if pct is not None and sec_pct is not None else None
    sec_vs_mkt = round(sec_pct - mkt_pct, 2) if sec_pct is not None and mkt_pct is not None else None

    # —— L4 技术 ——
    vs_ma5, vs_ma20, vs_ma60 = ind.get("vs_ma5"), ind.get("vs_ma20"), ind.get("vs_ma60")
    pos60 = ind.get("pct_pos60")
    ma_multi = ind.get("ma_multi")
    to_high60 = ind.get("to_high60")

    # —— L5 量能 ——
    ud = ind.get("up_dn_vol")

    # —— 风险信号（宁多报不漏报）——
    risks = []
    if vs_ma5 is not None and vs_ma5 < -2:
        risks.append({"k": "破5日线", "lvl": "warn", "n": f"距5日线{vs_ma5}%，短线走坏"})
    if pnl_pct is not None and pnl_pct <= -5:
        risks.append({"k": "成本破位", "lvl": "high", "n": f"浮亏{pnl_pct}%，已超-5%"})
    if vr and pct is not None and vr > 2 and pct < -3:
        risks.append({"k": "放量下跌", "lvl": "high", "n": f"量比{vr}、跌{pct}%，出货嫌疑"})
    if vs_ma5 is not None and vs_ma5 > 10:
        risks.append({"k": "乖离过大", "lvl": "warn", "n": f"距5日线{vs_ma5}%（鳄鱼派8-10%该止盈）"})
    if excess_sec is not None and excess_sec < -3:
        risks.append({"k": "板块内落后", "lvl": "warn", "n": f"跑输板块{excess_sec}%"})
    if sec_vs_mkt is not None and sec_vs_mkt > 2 and pct is not None and pct < 0:
        risks.append({"k": "板块领涨个股跌", "lvl": "high", "n": "板块内被抛弃，重点警惕"})
    if sec_vs_mkt is not None and sec_vs_mkt < -2:
        risks.append({"k": "板块弱于大盘", "lvl": "info", "n": f"板块跑输大盘{abs(sec_vs_mkt)}%"})

    # —— L6 TICK 主力行为（辅进程 3s 采样内外盘；缺失时整段跳过）——
    tflow = (tk or {}).get("flow") or {}
    tw1 = (tk or {}).get("w1") or {}
    tw5 = (tk or {}).get("w5") or {}
    ttag = tflow.get("tag")
    tnote = tflow.get("note")
    tratio = tflow.get("ratio")
    tauc = (tk or {}).get("auction")
    if ttag == "主动砸盘":
        risks.append({"k": "主力砸盘", "lvl": "high", "n": tnote})
    elif ttag == "承接受阻":
        risks.append({"k": "承接受阻", "lvl": "warn", "n": tnote})
    elif ttag == "对倒换手":
        risks.append({"k": "对倒换手", "lvl": "warn", "n": tnote})
    elif ttag == "主力扫货":
        risks.append({"k": "主力扫货", "lvl": "good", "n": tnote})

    # —— 组合情形（纪要里的四格矩阵）——
    if pct is None or mkt_pct is None:
        case, case_n = "数据不足", "缺行情"
    elif pct < 0 and mkt_pct < 0 and (sec_pct or 0) < 0:
        case, case_n = "系统性回撤", "个股跌+大盘跌+板块跌，随大势，可等修复"
    elif pct < 0 and mkt_pct > 0 and (sec_pct or 0) > 0:
        case, case_n = "个股自身问题", "大盘板块都涨它独跌，警惕个股利空"
    elif pct > 0 and mkt_pct < 0:
        case, case_n = "逆势走强", "大盘跌它涨，真强势"
    elif pct < 0 and sec_vs_mkt is not None and sec_vs_mkt > 2:
        case, case_n = "板块内被抛弃", "板块领涨而个股下跌，资金在选别人"
    elif pct > 0 and excess_sec is not None and excess_sec > 2:
        case, case_n = "板块内领涨", "强于板块，龙头特征"
    else:
        case, case_n = "同步波动", "与大势基本同步"

    # —— 综合结论 ——
    # 注意：hard_n 只数 warn/high。info（如板块略弱于大盘）和 good（主力扫货）
    # 不该阻断「持有/可加仓」——否则一条无害提示就把结论压回观察。
    hard_n = sum(1 for r in risks if r["lvl"] in ("warn", "high"))
    cost_broken = pnl_pct is not None and pnl_pct <= -5
    tech_broken = vs_ma5 is not None and vs_ma5 < -2
    if cost_broken and tech_broken:
        verdict, vtxt = "止损", "成本与技术同时破位，两个条件都成立"
    elif any(r["lvl"] == "high" and r["k"] in ("放量下跌", "板块领涨个股跌", "主力砸盘")
             for r in risks):
        verdict, vtxt = "减仓", "出现放量下跌/板块内被抛弃/主力砸盘，先降风险"
    elif vs_ma5 is not None and vs_ma5 > 10:
        verdict, vtxt = "减仓", "乖离过大，按鳄鱼派纪律止盈一部分"
    elif (sec_vs_mkt or 0) > 1 and vs_ma5 is not None and -1 <= vs_ma5 <= 2 \
            and (pnl_pct or 0) > 0 and hard_n == 0:
        verdict, vtxt = "可加仓", "板块领涨+回踩5线不破+有安全垫" \
            + ("+主力主动扫货" if ttag == "主力扫货" else "")
    elif (excess_mkt or 0) > 0 and hard_n == 0 and (vs_ma5 is None or vs_ma5 > 0):
        verdict, vtxt = "持有", "无风险信号且跑赢大盘" \
            + ("（主力主动买入）" if ttag == "主力扫货" else "")
    elif excess_mkt is not None and excess_mkt < -2:
        verdict, vtxt = "观察", "弱于大盘但未破位，等量能确认"
    else:
        verdict, vtxt = "持有", "无明确风险，按原计划持有"

    return {
        "code": code, "name": p.get("name") or (q.get("name") or code),
        "hy": rel.get("hy") or p.get("hy"), "hy_code": hy_code,
        "bench": bench,
        # L1
        "cost": cost, "cost_low": lo_, "cost_high": hi_,
        "price": price, "pct": pct, "pnl_pct": pnl_pct, "pnl_amt": pnl_amt,
        "days": days, "zone": zone, "shares": p.get("shares"),
        # L2
        "mkt_name": bench, "mkt_pct": mkt_pct, "excess_mkt": excess_mkt,
        "hs300_pct": hs300, "excess_hs": excess_hs,
        # L3
        "sec_pct": sec_pct, "sec_chg5": sec_chg5, "excess_sec": excess_sec,
        "sec_vs_mkt": sec_vs_mkt, "sec_rank": rank, "sec_n": sec_n,
        "concepts": [{"name": c["name"], "n": c["n"]} for c in (rel.get("concepts") or [])[:5]],
        # L4/L5
        "vs_ma5": vs_ma5, "vs_ma20": vs_ma20, "vs_ma60": vs_ma60,
        "pos60": pos60, "ma_multi": ma_multi, "to_high60": to_high60,
        "vr": vr, "up_dn_vol": ud, "turnover": q.get("turnover"),
        "high": q.get("high"), "low": q.get("low"), "vwap": q.get("vwap"),
        # L6 TICK 主力行为（None = 辅进程未产出，前端不渲染该块）
        "tick": {
            "tag": ttag, "note": tnote, "lvl": tflow.get("lvl"),
            "ratio": tratio, "big": tflow.get("big"),
            "above_vwap": tflow.get("above_vwap"),
            "w1": tw1, "w5": tw5,
            "vwap": (tk or {}).get("vwap"), "zangsu": (tk or {}).get("zangsu"),
            "seq": (tk or {}).get("seq") or [],
            "auction": tauc, "ts": (tk or {}).get("ts"),
            # 封板票专用：封单量 + 变化（撤单/被砸/死封/加强）
            "sealed": (tk or {}).get("sealed"), "opened": (tk or {}).get("opened"),
            "seal_vol": (tk or {}).get("seal_vol"),
            "seal": (tk or {}).get("seal"),
            # 全天累计（开盘至今）+ 累计vs窗口背离 + 异动（急拉/急跌）
            "cumul": (tk or {}).get("cumul"),
            "diverge": (tk or {}).get("diverge"),
            "surge": (tk or {}).get("surge"),
            "surges": (tk or {}).get("surges") or [],
        } if tk else None,
        # 结论
        "risks": risks, "case": case, "case_n": case_n,
        "verdict": verdict, "verdict_note": vtxt,
        "note": p.get("note"),
    }


def _pos_ctx():
    """组装分析上下文：大盘 / 板块 / 日K / 关系。"""
    with LOCK:
        m1 = STATE.get("modules", {}).get("m1") or {}
    mkt = {}
    for name, d in (m1.get("indices") or {}).items():
        mkt[name] = {"pct": d.get("pct"), "now": d.get("now")}
    spots = _POS.get("items") or []
    codes = [p.get("code") for p in spots]
    rel = {}
    for c in codes:
        r = _pos_relation(c)
        if r:
            rel[c] = r
    blk_codes = list({r.get("hy_code") for r in rel.values() if r.get("hy_code")})
    now = time.time()
    if now - _POS.get("blk_ts", 0) > 60 or not _POS.get("blk"):
        _POS["blk"] = _blk_spot(blk_codes)
        _POS["blk_ts"] = now
    return {"mkt": mkt, "rel": rel, "blk": _POS.get("blk") or {},
            "ind": _pos_ind(codes), "blk_pcts": _POS.setdefault("blk_pcts", {})}


def _score_m29():
    """输出模块：持仓概览 + 每只五层分析 + 风险汇总。"""
    if STORE is None:
        return {"title": "持仓股跟踪", "items": [], "note": "数据库不可用"}
    raw = STORE.pos_list() or []
    with LOCK:
        m1 = STATE.get("modules", {}).get("m1") or {}
    mkt = {n: {"pct": d.get("pct"), "now": d.get("now")}
           for n, d in (m1.get("indices") or {}).items()}
    if not raw:
        return {"title": "持仓股跟踪", "ts": time.time(), "items": [],
                "sum": {"n": 0}, "note": "尚无持仓，在上方输入代码添加"}
    codes = [str(p["code"]) for p in raw]
    tq_codes = []
    for c in codes:
        t = _tx_code(c)
        if t:
            tq_codes.append((c, t))
    qt = {}
    for i in range(0, len(tq_codes), 60):
        got = _tencent_rich([t for _, t in tq_codes[i:i + 60]])
        for c6, t in tq_codes[i:i + 60]:
            if t in got:
                qt[c6] = got[t]
    # 上下文（关系/板块/日K）
    rel = {}
    for c in codes:
        r = _pos_relation(c)
        if r:
            rel[c] = r
        # 首次拿到行业时回填数据库，避免每次都反查
        if r and r.get("hy") and not next((x for x in raw if str(x["code"]) == c and x.get("hy")), None):
            STORE.pos_set_hy(c, hy=r.get("hy"), bench=_bench_of(c))
    blk_codes = list({r.get("hy_code") for r in rel.values() if r.get("hy_code")})
    now_ts = time.time()
    if now_ts - _POS.get("blk_ts", 0) > 60 or not _POS.get("blk"):
        _POS["blk"] = _blk_spot(blk_codes)
        _POS["blk_ts"] = now_ts
    ctx = {"mkt": mkt, "rel": rel, "blk": _POS.get("blk") or {},
           "ind": _pos_ind(codes), "blk_pcts": _POS.setdefault("blk_pcts", {})}
    # TICK：辅进程 3s 采样的内外盘数据（含主力行为判定 + 分时序列）
    # 一份文件覆盖所有池，持仓只取 pool=pos 的（候选池/涨停池由 m28 自己取）
    tdata = _pos_tick_read() or {}
    tmap = tdata.get("items") or {}
    items = []
    for p in raw:
        c6 = str(p["code"])
        q = qt.get(c6) or {}
        try:
            items.append(_pos_analyze(p, q, ctx, tk=tmap.get(c6)))
        except Exception as e:
            print(f"[m29] {p.get('code')} 分析失败: {e}", flush=True)
    # 概览
    tot_cost = tot_mv = 0.0
    win = 0
    for it in items:
        if it.get("pnl_pct") is not None:
            win += 1 if it["pnl_pct"] > 0 else 0
        if it.get("shares") and it.get("cost") and it.get("price"):
            tot_cost += float(it["shares"]) * float(it["cost"])
            tot_mv += float(it["shares"]) * float(it["price"])
    ok_n = sum(1 for it in items if it.get("pnl_pct") is not None)
    avg_pnl = round(sum(it["pnl_pct"] for it in items if it.get("pnl_pct") is not None) / ok_n, 2) \
        if ok_n else None
    tot_pnl = round((tot_mv / tot_cost - 1) * 100, 2) if tot_cost else None
    order = {"止损": 0, "减仓": 1, "观察": 2, "持有": 3, "可加仓": 4}
    items.sort(key=lambda x: (order.get(x.get("verdict"), 9), -(x.get("pnl_pct") or -999)))
    risk_n = sum(1 for it in items if any(r["lvl"] == "high" for r in (it.get("risks") or [])))
    # 落库快照（5 分钟节流）
    if STORE and items and now_ts - _POS.get("snap_ts", 0) >= 300:
        try:
            STORE.pos_log_snap([{"code": it["code"], "price": it.get("price"),
                                 "pct": it.get("pct"), "pnl_pct": it.get("pnl_pct"),
                                 "excess_mkt": it.get("excess_mkt"),
                                 "excess_sec": it.get("excess_sec"),
                                 "state": it.get("verdict")} for it in items])
            _POS["snap_ts"] = now_ts
        except Exception:
            pass
    _notes = [str(it.get("note") or "") for it in items]
    if any("实盘私有持仓" in n for n in _notes):
        _cost_basis = "实盘私有持仓昨收基准（非真实成交成本，不含费用；股数不展示）"
    elif any("非真实成交成本" in n for n in _notes):
        _cost_basis = "watchlist 基准价（昨收，非真实成交成本）"
    elif any("手工" in n or "录入" in n for n in _notes):
        _cost_basis = "手工录入（非实际成交价，不含手续费印花税）"
    else:
        _cost_basis = "本地持仓表（以持仓 note 为准）"
    return {"title": "持仓股跟踪", "ts": time.time(),
            "hm": datetime.now().strftime("%H:%M:%S"),
            "date": datetime.now().strftime("%Y-%m-%d"),
            "cost_basis": _cost_basis,
            "source": "gator.db position + 腾讯行情 + 本地通达信板块",
            "items": items,
            "tick_meta": {"ok": bool(tmap), "ts": tdata.get("ts"),
                          "n": tdata.get("n"), "err": tdata.get("err"),
                          "src": tdata.get("channel")},
            "sum": {"n": len(items), "win": win, "loss": max(0, ok_n - win),
                    "avg_pnl": avg_pnl, "tot_pnl": tot_pnl,
                    "mv": round(tot_mv, 2), "cost_amt": round(tot_cost, 2),
                    "risk_n": risk_n,
                    "stop_n": sum(1 for it in items if it.get("verdict") == "止损"),
                    "cut_n": sum(1 for it in items if it.get("verdict") == "减仓"),
                    "buy_n": sum(1 for it in items
                                 if (it.get("tick") or {}).get("tag") == "主力扫货"),
                    "sell_n": sum(1 for it in items
                                  if (it.get("tick") or {}).get("tag") == "主动砸盘")},
            "mkt": mkt,
            "note": "成本口径见 cost_basis（手工录入或 watchlist 昨收基准，非真实成交成本）；"
                    "板块归属与板块内排名来自通达信本地板块数据；"
                    "内外盘（主力行为）来自 TQ 正式版 Level1 快照 3s 采样"}


def pos_loop():
    """m29 循环。TICK 由辅进程 3s 采样，主服务只需把它并入分析——
    所以盘中刷到 15s 一档（前端近乎实时），非交易时段 3min 一档。"""
    while True:
        try:
            now = datetime.now()
            hm = now.hour * 60 + now.minute
            wd = now.weekday()
            out = _score_m29()
            with LOCK:
                STATE["modules"]["m29"] = out
                STATE["sources"]["m29"] = "tq+tencent+snapshot"
            if wd >= 5:
                time.sleep(300)
            elif 555 <= hm <= 910:      # 含竞价 9:15 起
                time.sleep(15)
            elif 540 <= hm <= 920:
                time.sleep(60)
            else:
                time.sleep(300)
        except Exception as e:
            print(f"[m29] 异常: {e}", flush=True)
            time.sleep(30)


# ======================= m37 持仓竞价跟踪（v5.9.5） =======================
# 用户需求（2026-11-12）：持仓股要增加竞价跟踪模块。
#
# —— 为什么独立成模块，不并进 m28/m29 ——
#   · m28 的竞价采集挂在候选池上（track_item 空 → _track_round 首行直接 return），
#     持仓的竞价研判不能看候选池的脸色；
#   · mpre 盯的是「昨涨停梯队 + 主线龙头」（打板情绪），不是持仓；
#   · m29 是盘中持仓跟踪，竞价只是它附带的一行读数，没有「9:20 前后对比」这类研判。
#
# —— 竞价研判的核心口径（为什么按 9:20 切一刀）——
#   9:15-9:20 允许撤单：这段时间堆出来的量有水分，大单可以先挂后撤骗跟风；
#   9:20-9:25 不可撤单：这里的量才是真金白银。所以只看竞价总额会被骗，
#   必须把两段分开——**9:20 后还在增加的量才算有效承接**。
#
# 数据源：腾讯富字段快照（竞价期 price=竞价虚拟价、amount=竞价累计额），
# 落 auction_snap（复用同一张表，note 前缀「持仓」与其他池区分）。
_M37 = {"data": None, "ts": 0.0, "day": None}


def _m37_tx_code(c6):
    """6 位 → 腾讯代码。北交所腾讯不覆盖，返回 None。"""
    c = str(c6).strip()
    if len(c) != 6 or not c.isdigit():
        return None
    if c.startswith(("4", "8")):
        return None
    return ("sh" if c.startswith(("6", "9")) else "sz") + c


def _m37_series(day, codes):
    """读某日持仓股的竞价序列 → {code: [{hm,gap,amt_yi,ts}]}。

    **按 code 读、不按 note 前缀读**：m28 的候选池竞价也写同一张表，
    持仓票常常同时在里面（历史上每天都有）。按 note 前缀过滤会把 m28
    那部分真数据漏掉，昨日对比就永远是空的。
    """
    out = {}
    if not STORE or not codes or not day:
        return out
    try:
        ph = ",".join("?" * len(codes))
        rows = STORE.q(
            f"SELECT code,hm,gap,amt_yi,ts FROM auction_snap "
            f"WHERE day=? AND code IN ({ph}) ORDER BY ts", [day] + list(codes)) or []
        for r in rows:
            out.setdefault(r["code"], []).append(
                {"hm": r["hm"], "gap": r["gap"], "amt_yi": r["amt_yi"], "ts": r["ts"]})
    except Exception as e:
        print(f"[m37] 竞价序列读取失败: {e}", flush=True)
    return out


def _m37_prev_day(day, codes):
    """上一个有这些持仓竞价记录的交易日（从表里查，不猜日历）。"""
    if not STORE or not codes:
        return None
    try:
        ph = ",".join("?" * len(codes))
        r = STORE.q(f"SELECT MAX(day) d FROM auction_snap WHERE day<? AND code IN ({ph})",
                    [day] + list(codes))
        return (r[0]["d"] if r else None) or None
    except Exception:
        return None


def _m37_verdict(gap, shift, amt_yi, amt_ratio, phase):
    """竞价综合判定。返回 (tag, lvl, note)。

    shift = 9:20 后涨幅 − 9:20 前涨幅（百分点），代表「不可撤单期」的价格位移。

    —— 为什么不能拿「9:20 前后的竞价额」做对比（2026-11-12 实测否掉）——
    A 股集合竞价 9:15-9:25 是**虚拟撮合，全程不产生成交额**：昨日全池 504 条
    9:15-9:24 的 amt 全部为 0，9:25 撮合后才一次性出量（002703 0.08 亿）。
    所以 9:20 分界能对比的只有**价格**，量能只能等撮合后看。

    —— 那 9:20 分界还有什么用（这才是真口径）——
    9:20 前可以撤单，虚拟撮合价可能是大单挂出来撑场面、9:19 撤掉的假象；
    9:20 后不可撤单，价格更接近真实意图。所以 **9:20 后的价格位移**
    （px_post/px_pre-1）才是信号：
      · 价格被拉起 → 真资金进场抢筹
      · 价格被砸下 → 要么撤单、要么真有抛压
    9:25 撮合后，再用「撮合额 / 昨日竞价额」判承接强度。

    gap 为 None = 今天还没有竞价数据（9:15 前 / 停牌 / 数据源挂了）——
    必须单独返回「未开始」，不能落进 0% 分支冒充「平开」。
    """
    if gap is None:
        return "未开始", "info", "竞价 9:15 开始，暂无今日竞价数据"
    gap = float(gap)

    # —— 竞价期（9:15-9:30）：只有价格，没有量 ——
    if phase == "auction":
        if shift is not None and shift >= 1.0:
            return "20后拉升", "good", (f"竞价{gap:+.1f}%，9:20 后不可撤单仍拉升 {shift:+.1f}%，"
                                        f"资金真抢")
        if shift is not None and shift <= -1.0:
            return "20后跳水", "warn", (f"竞价{gap:+.1f}%，9:20 后回落 {shift:+.1f}%"
                                        f"——大单撤走或有抛压，别追")
        if gap >= 5:
            return "高开待验", "warn", (f"竞价高开{gap:+.1f}%，但 9:20 后价格没再动，"
                                        f"等 9:25 撮合量确认")
        if gap <= -3:
            return "低开", "high", f"竞价低开{gap:+.1f}%，看 9:25 撮合有没有资金低吸"
        return "竞价平稳", "info", (f"竞价{gap:+.1f}%，9:20 前后价格基本没动"
                                    f"（9:25 撮合后才出成交量）")

    # —— 撮合后/盘中：有量了，按量能分级 ——
    ar = amt_ratio
    heavy = ar is not None and ar >= 3
    thin = ar is not None and ar < 0.6
    if gap >= 3 and heavy:
        return "高开放量", "good", f"竞价{gap:+.1f}%，撮合量是昨日 {ar:.1f} 倍，真金白银"
    if gap >= 3 and thin:
        return "高开缩量", "warn", f"竞价{gap:+.1f}%，但撮合量仅昨日 {ar:.1f} 倍，虚"
    if gap >= 3:
        return "高开", "info", f"竞价{gap:+.1f}%，撮合量正常"
    if gap <= -3 and heavy:
        return "低开放量", "info", f"竞价{gap:+.1f}% 但撮合放量 {ar:.1f} 倍，有资金低吸"
    if gap <= -3:
        return "低开弱势", "high", f"竞价{gap:+.1f}%，无人接"
    if shift is not None and shift >= 1.0:
        return "竞价走高", "good", f"9:20 后拉起 {shift:+.1f}%，收在{gap:+.1f}%"
    if shift is not None and shift <= -1.0:
        return "高开走低", "warn", f"9:20 后回落 {abs(shift):.1f}%，收在{gap:+.1f}%"
    return "平开", "info", f"竞价{gap:+.1f}%，方向不明"


def _m37_round():
    """一轮：拉持仓快照 → 落 auction_snap → 组装研判。"""
    try:
        pos = (STORE.pos_list() if STORE else []) or []
    except Exception:
        pos = []
    now = datetime.now()
    hm = now.hour * 60 + now.minute
    day = _dstr()
    in_auc = 555 <= hm < 570          # 9:15-9:30
    locked = hm >= 560                # 9:20 后不可撤单
    out = {"title": "持仓竞价跟踪", "day": day, "hm": now.strftime("%H:%M:%S"),
           "phase": ("auction" if in_auc else ("pre" if hm < 555 else "done")),
           "items": [], "note": "", "frozen_hm": None}
    if not pos:
        out["note"] = "持仓为空（position 表无记录），先在 /position 添加持仓"
        return out
    td = {}
    for p in pos:
        t = _m37_tx_code(p["code"])
        if t:
            td[t] = p
    got = _tencent_rich(list(td.keys())) if td else {}
    # —— 昨日全天成交额（竞价评级的分母）——
    # position 表没这个字段，一天只拉一次，取倒数第二根（末根是今日占位K，值=昨收）。
    if _M37.get("base_day") != day:
        base = {}
        try:
            tqs = [x for x in (_tqc(p["code"]) for p in pos) if x]
            if tqs and TQ_OK:
                md = _tq_call(tq.get_market_data, field_list=["Amount"],
                              stock_list=tqs, count=2, period="1d",
                              dividend_type="none") or {}
                am = md.get("Amount")
                if am is not None:
                    for t in tqs:
                        if t in getattr(am, "columns", []):
                            vals = [float(x) for x in am[t]]
                            if len(vals) >= 2 and vals[-2]:
                                base[t.split(".")[0]] = round(vals[-2] / 1e4, 3)
        except Exception as e:
            print(f"[m37] 昨日额基准失败: {type(e).__name__} {e}", flush=True)
        _M37["base_amt"] = base
        _M37["base_day"] = day
    base_amt = _M37.get("base_amt") or {}
    auc_rows = []
    for t, p in td.items():
        c6 = str(p["code"])
        q = got.get(t) or {}
        price = q.get("price")
        lc = q.get("last_close")
        pct = q.get("pct")
        amt_yi = q.get("amount_yi")
        # 竞价期才落库（其他时段落进去会把全天成交额当成竞价额，污染复盘）
        if in_auc and q and price and lc:
            g, gtxt = _auction_grade(amt_yi, base_amt.get(c6))
            auc_rows.append({"code": c6, "gap": pct, "amt_yi": amt_yi,
                             "grade": g, "fake": not locked,
                             "note": f"持仓 {gtxt}"})
    if auc_rows and STORE:
        try:
            STORE.log_auction(auc_rows)
        except Exception as e:
            print(f"[m37] 竞价落库失败: {e}", flush=True)
    # —— 组装研判 ——
    codes = [str(p["code"]) for p in pos]
    ser = _m37_series(day, codes)
    prev_day = _m37_prev_day(day, codes)
    ser_prev = _m37_series(prev_day, codes) if prev_day else {}
    items = []
    for t, p in td.items():
        c6 = str(p["code"])
        q = got.get(t) or {}
        s = ser.get(c6) or []
        sp = ser_prev.get(c6) or []
        pre = [x for x in s if (x["hm"] or "") < "09:20:00"]
        post = [x for x in s if (x["hm"] or "") >= "09:20:00"]
        gap_pre = (pre[-1]["gap"] if pre else None)
        gap_post = (post[-1]["gap"] if post else None)
        cur_gap = gap_post if gap_post is not None else gap_pre
        # 9:20 后价格位移（百分点）——竞价期唯一有效的信号（量要到 9:25 撮合才有）
        shift = (round(gap_post - gap_pre, 2)
                 if (gap_pre is not None and gap_post is not None) else None)
        # 竞价额：9:25 撮合前恒为 0（虚拟撮合不成交），取序列里最后一个非零值
        cur_amt = None
        for x in reversed(s):
            if x.get("amt_yi"):
                cur_amt = x["amt_yi"]
                break
        first_gap = (s[0]["gap"] if s else None)
        if first_gap is not None and cur_gap is not None:
            trend = ("走高" if cur_gap - first_gap >= 0.5
                     else ("走低" if cur_gap - first_gap <= -0.5 else "震荡"))
        else:
            trend = "震荡"
        cost = p.get("cost")
        vs_cost = round((q["price"] / cost - 1) * 100, 2) if (q.get("price") and cost) else None
        yest_amt = None
        for x in reversed(sp):
            if x.get("amt_yi"):
                yest_amt = x["amt_yi"]
                break
        amt_ratio = (round(cur_amt / yest_amt, 2) if (cur_amt and yest_amt) else None)
        tag, lvl, vnote = _m37_verdict(cur_gap, shift, cur_amt, amt_ratio, out["phase"])
        items.append({
            "code": c6, "name": p.get("name") or q.get("name") or c6,
            "cost": cost, "shares": p.get("shares"), "hy": p.get("hy"),
            "price": q.get("price"), "pre_close": q.get("last_close"),
            "gap": cur_gap, "vs_cost": vs_cost,
            "amt_yi": round(cur_amt, 3) if cur_amt is not None else None,
            "pre920_amt": (pre[-1]["amt_yi"] if pre else None),
            "post920_amt": (post[-1]["amt_yi"] if post else None),
            "gap_pre920": gap_pre, "gap_post920": gap_post, "px_shift": shift,
            # 昨日竞价额保留 4 位：小额标的（如 002703 昨日 800 万）round 到 3 位
            # 只剩 0.080 两位有效数字，做分母会把 3.81 倍这种结论放大出 ±2% 误差。
            "yest_amt": round(yest_amt, 4) if yest_amt is not None else None,
            "yest_day": prev_day, "amt_ratio": amt_ratio,
            "trend": trend,
            "first_gap": first_gap,
            "n_snap": len(s),
            "tag": tag, "lvl": lvl, "note": vnote,
            "series": [[x["hm"], x["gap"], x["amt_yi"]] for x in s[-90:]],
            "src": "tencent" if q else None,
        })
    out["items"] = items
    if out["phase"] == "pre":
        out["note"] = "竞价 9:15 开始；以下是昨日竞价口径"
    elif out["phase"] == "auction":
        n_locked = "已锁定撮合期（9:20 后不可撤单）" if locked else "可撤单期（9:20 前，量有水分）"
        out["note"] = f"{n_locked} · 每 10 秒采样并落库"
    else:
        # 9:30 之后 auction_snap 不再落库（in_auc 守卫），series 冻结在最后一次采样。
        # 所以这里的 gap/amt 是**竞价结果**而不是实时行情——页面必须把这件事说出来，
        # 否则用户会把「竞价 +1.93%」当成现在的涨幅（同一张卡片里的「距成本」却是实时的）。
        last_hm = None
        for it in items:
            s = it.get("series") or []
            if s and (last_hm is None or s[-1][0] > last_hm):
                last_hm = s[-1][0]
        out["frozen_hm"] = last_hm
        if last_hm:
            out["note"] = (f"竞价已定格（最后采样 {last_hm[:5]}，9:25 撮合后不再更新）"
                           f"——下方涨幅/竞价额是竞价结果，盘中实时价看上方持仓卡片")
        else:
            out["note"] = "今日无竞价采样记录（9:15 前启动或持仓为空）"
    return out


# ---------------- 持仓 TICK 采集（测试版通道，v5.9.5 修正） ----------------
# **为什么不用 prod_worker 跑 tick**（2026-11-12 用户第二次实证）：
# tick_engine 跑在辅进程里、必须连正式版才有 Inside/Outside，而正式版正是
# 用户看盘的客户端——实测辅进程一开，正式版 TdxW 从 81% 涨到 125% 单核，
# 用户当场反馈「影响看盘了」。
#
# 所以主链路改走**主服务自己的测试版通道**：get_pricevol 批量拿 价/量/额，
# 5 秒一轮、只盯持仓 + 当日买（十几只），开销可以忽略。
# 代价是**没有内外盘**（get_market_snapshot 只有正式版有）——所以这里的
# 分析是「量价」而不是「主力主动买卖」，页面必须照实标，不能假装有内外盘。
_TKA = {"day": None, "fh": None, "ts": 0.0, "n": 0, "err": None,
        # —— 分钟分析状态（v5.9.5 补：用户要的「每分钟分析一次 TICK」）——
        "min": None,      # 当前分钟 "HH:MM"，跨分钟才判定
        "base": {},       # {code: {p,v}} 上一分钟末的价/累计量（本分钟增量的基准）
        "last_mv": {},    # {code: 上一分钟的分钟量} 算量比用
        "first": {},      # {code: 采集起点首价} 日内高低与全日涨幅的锚
        "hi": {}, "lo": {},
        "afh": None, "ana_day": None, "ana_n": 0,
        "sub": set(), "last_ana": None}


def _tka_codes():
    """采集清单：持仓（P0）+ 当日买/涨停票（P1）。测试版 pricevol 批量，不心疼。"""
    out = []
    try:
        for r in (STORE.pos_list() if STORE else []) or []:
            c = str(r.get("code") or "")
            if len(c) == 6:
                out.append(c)
    except Exception:
        pass
    try:
        rows = STORE.q("SELECT code,tag FROM track_item") if STORE else []
        for r in rows or []:
            if str(r.get("tag") or "") in ("当日买", "涨停票"):
                c = str(r.get("code") or "")
                if len(c) == 6 and c not in out:
                    out.append(c)
    except Exception:
        pass
    return out[:40]


def _tka_append(rows):
    """按日追加到 tick_archive（与 tick_engine 同一份格式，复盘时不用区分来源）。"""
    if not rows:
        return
    try:
        day = _dstr()
        d = ROOT / "gator_v2" / "data" / "tick_archive"
        if _TKA["day"] != day or _TKA["fh"] is None:
            try:
                if _TKA["fh"]:
                    _TKA["fh"].close()
            except Exception:
                pass
            d.mkdir(parents=True, exist_ok=True)
            _TKA["fh"] = open(d / f"{day}.jsonl", "a", encoding="utf-8")
            _TKA["day"] = day
            # 隔夜不能沿用：昨收的价/量当基准会把「今开跳空」算成「本分钟暴涨 X%」，
            # 昨天的日内高低也会污染今天的「创新高」判定。
            _TKA.update({"min": None, "base": {}, "last_mv": {},
                         "first": {}, "hi": {}, "lo": {}})
        _TKA["fh"].write("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows))
        _TKA["fh"].flush()
        _TKA["n"] += len(rows)
    except Exception as e:
        _TKA["err"] = f"{type(e).__name__}: {e}"


def _tka_notify(payload):
    """订阅回调：**必须是单参数具名函数**。

    TQ 在 C 层校验回调签名，`lambda *_: None` 这种可变参数、双参数、
    CFUNCTYPE 包装全部报 `ValueError: 回调函数格式错误`（tick_engine 也是这么写的）。
    这里不需要做任何事——我们本来就是 5 秒固定轮询，订阅只是为了解锁实时数据。
    """
    return None


def _tka_subscribe(codes):
    """把采集清单挂进订阅表——**订阅才让 get_pricevol 变成实时**。

    v5.2 做 ETF 时实测过这条（未订阅时同刻对拍系统性偏低），v5.9.5 又踩一次：
    不订阅时 `_tq_pv` 返回客户端本地缓存，同一分钟内 Now/Volume 一字不变
    （实测 12 轮采样 12 个完全相同值），后果是三连：
      · m_v 恒为 0 → 量比永远算不出来，全显示「量比待积累（首分钟）」；
      · 价格冻结 → 全池同分钟都判「横盘」；
      · p == hi 恒成立 → 每只票都挂「日内新高」。
    免费版订阅表 100 只，持仓 + 当日买/涨停票约 20~40 只，装得下。
    """
    try:
        sub = _TKA.get("sub") or set()
        add = []
        for c in codes:
            t = _tqc(c)
            if t and t not in sub:
                add.append(t)
        if add:
            _tq_call(tq.subscribe_hq, add, callback=_tka_notify)
            sub |= set(add)
            _TKA["sub"] = sub
            # 订阅前后是两套数据：订阅前 Volume 是冻结的缓存值，订阅后同一只票
            # 的累计量会直接跳到真实值。不重建基准的话，订阅生效那一分钟会被
            # 算成「量比 20 倍」的假放量，价格跳变还会误标「日内新高」。
            # 代价只是少一条判定（下一分钟重新建立基准），值得。
            _TKA.update({"base": {}, "last_mv": {}, "first": {}, "hi": {}, "lo": {}})
            print(f"[tka] 订阅 {len(add)} 只（累计 {len(sub)}）· 基准已重建", flush=True)
    except Exception as e:
        _TKA["err"] = f"订阅: {type(e).__name__}: {e}"
        print(f"[tka] 订阅失败: {_TKA['err']}", flush=True)


def _tka_ana_append(rows):
    """按日追加到 tick_analysis（与 tick_engine 同一目录、同一行格式，复盘时不用区分来源）。"""
    if not rows:
        return
    try:
        day = _dstr()
        if _TKA.get("ana_day") != day or _TKA.get("afh") is None:
            try:
                if _TKA.get("afh"):
                    _TKA["afh"].close()
            except Exception:
                pass
            _TICK_ANA_DIR.mkdir(parents=True, exist_ok=True)
            _TKA["afh"] = open(_TICK_ANA_DIR / f"{day}.jsonl", "a", encoding="utf-8")
            _TKA["ana_day"] = day
        _TKA["afh"].write("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows))
        _TKA["afh"].flush()
        _TKA["ana_n"] = (_TKA.get("ana_n") or 0) + len(rows)
    except Exception as e:
        _TKA["err"] = f"分析存档: {type(e).__name__}: {e}"


def _tka_min(rows):
    """跨分钟时对每只票做一次**量价**判定（用户要的「每分钟分析一次 TICK」）。

    与 tick_engine._ana_snapshot 的分工：那边有内外盘，能算主动买占比/净额/背离；
    测试版 get_pricevol 只有价与量，所以这里只回答两件事——
      · 这一分钟价格往哪走（m_pct）
      · 这一分钟的量相对上一分钟是放还是缩（r_v）
    两维交叉就是「放量拉升 / 缩量上翘 / 放量下杀 / 缩量回落 / 横盘」。
    **不假装有内外盘**，note 里也不出现「主力净买」这类词。

    判定用「本轮采样值」当分钟末值：5 秒一轮，跨分钟那一刻最多差 5 秒，可接受。
    """
    cur_min = datetime.now().strftime("%H:%M")
    prev_min = _TKA.get("min")
    if prev_min is None:
        _TKA["min"] = cur_min
        return
    if cur_min == prev_min:
        return
    _TKA["min"] = cur_min

    base = _TKA.get("base") or {}
    last_mv = _TKA.get("last_mv") or {}
    first = _TKA.get("first") or {}
    hi = _TKA.get("hi") or {}
    lo = _TKA.get("lo") or {}
    names = {}
    try:
        for r in (STORE.pos_list() if STORE else []) or []:
            names[str(r.get("code"))] = r.get("name")
        # 采集清单不止持仓：_tka_codes 还带「当日买/涨停票」，它们的名字只在
        # track_item 里。不补这一步，非持仓票会一片 None（实测 20 只里 18 只没名）。
        for r in (STORE.q("SELECT code,name FROM track_item") if STORE else []) or []:
            c = str(r.get("code") or "")
            if c and not names.get(c):
                names[c] = r.get("name")
    except Exception:
        pass

    out = []
    for r in rows:
        c, p, v = r.get("c"), r.get("p"), r.get("v")
        if not c or p is None or v is None:
            continue
        if c not in first:
            first[c] = p
        # 新高/新低必须拿「更新前的极值」比，且用严格大于/小于：
        # 价格一分钟没动时 p == hi 恒成立，用 >= 会让每只票都挂上「日内新高」，
        # 满屏假信号（实测未订阅时 Volume/Now 冻结，20 只全中）。
        prev_hi, prev_lo = hi.get(c), lo.get(c)
        is_new_hi = prev_hi is not None and p > prev_hi
        is_new_lo = prev_lo is not None and p < prev_lo
        hi[c] = p if prev_hi is None else max(prev_hi, p)
        lo[c] = p if prev_lo is None else min(prev_lo, p)
        b = base.get(c)
        if not b:
            base[c] = {"p": p, "v": v}
            continue
        bp, bv = b.get("p"), b.get("v")
        m_pct = round((p / bp - 1) * 100, 2) if bp else None
        m_v = round(v - bv, 0) if bv is not None else None
        pmv = last_mv.get(c)
        # 三种「没有量比」要分开说，否则一律显示「首分钟」，复盘时看不出是
        # 真的刚启动、还是这一分钟根本没成交（冷门票下午常见）。
        if m_v is None:
            r_v, vt = None, "无基准"
        elif m_v <= 0:
            r_v, vt = None, "本分钟无成交"
        elif not pmv:
            r_v, vt = None, "量比待积累（首分钟）"
        else:
            r_v = round(m_v / pmv, 2)
            vt = f"量是上分钟 {r_v:.1f} 倍"
        heavy = r_v is not None and r_v >= 1.5
        thin = r_v is not None and r_v <= 0.6
        if m_pct is None:
            tag, lvl, note = "无基准", "info", "上一分钟无采样，无法比较"
        elif m_pct >= 0.3 and heavy:
            tag, lvl, note = "放量拉升", "good", f"本分钟 {m_pct:+.2f}%，{vt}"
        elif m_pct >= 0.3 and thin:
            tag, lvl, note = "缩量上翘", "warn", f"本分钟 {m_pct:+.2f}%，但{vt}，承接存疑"
        elif m_pct <= -0.3 and heavy:
            tag, lvl, note = "放量下杀", "high", f"本分钟 {m_pct:+.2f}%，{vt}"
        elif m_pct <= -0.3 and thin:
            tag, lvl, note = "缩量回落", "info", f"本分钟 {m_pct:+.2f}%，{vt}，抛压不重"
        elif m_pct >= 0.3:
            tag, lvl, note = "温和上行", "good", f"本分钟 {m_pct:+.2f}%，{vt}"
        elif m_pct <= -0.3:
            tag, lvl, note = "温和回落", "warn", f"本分钟 {m_pct:+.2f}%，{vt}"
        else:
            tag, lvl, note = "横盘", "info", f"本分钟 {m_pct:+.2f}%，{vt}"
        # 日内新高/新低是复盘时最有用的两个标记，和分钟涨跌分开给
        if is_new_hi:
            note += " · 日内新高"
        elif is_new_lo:
            note += " · 日内新低"
        out.append({"t": round(time.time(), 1), "c": c, "n": names.get(c),
                    "pool": "pos", "p": p, "m_pct": m_pct, "m_v": m_v, "r_v": r_v,
                    "hi": hi.get(c), "lo": lo.get(c),
                    "tv": round(v, 0), "tag": tag, "lvl": lvl, "note": note})
        if m_v:
            last_mv[c] = m_v
        base[c] = {"p": p, "v": v}

    _TKA["base"] = base
    _TKA["last_mv"] = last_mv
    _TKA["first"] = first
    _TKA["hi"] = hi
    _TKA["lo"] = lo
    if out:
        _tka_ana_append(out)
        _TKA["last_ana"] = {"hm": cur_min, "ts": round(time.time(), 1), "rows": out}


def _tka_payload():
    """给 /position 页面的「TICK 分钟分析」区块（m38）。"""
    la = _TKA.get("last_ana") or {}
    rows = la.get("rows") or []
    # 排序：异动优先（good/high 在前），同级别按分钟涨跌绝对值降序
    rank = {"high": 0, "good": 1, "warn": 2, "info": 3}
    rows = sorted(rows, key=lambda x: (rank.get(x.get("lvl"), 9),
                                       -abs(x.get("m_pct") or 0)))[:20]
    return {"title": "TICK 分钟分析", "hm": la.get("hm"),
            "day": _dstr(), "rows": rows,
            "n_round": _TKA.get("ana_n") or 0,
            "note": ("" if rows else
                     "等待跨分钟判定（每采集满一分钟出一次；需 9:30 开盘后才有量价）"),
            "err": _TKA.get("err")}


def tick_arch_loop():
    """持仓 TICK 快照采集（测试版通道，5 秒一轮）。

    落盘字段沿用 tick_engine._arch_sample 的键（t/c/p/v/i/o/a/b/s/w），
    但**测试版 get_pricevol 只返回 Now/LastClose/Volume**，所以实际有效的只有
    t/c/p/v —— i/o（内外盘）、a（成交额）、b/s（买一卖一）、w 全部恒为 None。

    为什么不补额：日K 盘中不刷新（v5.2 ETF 那条实测），补不上 5 秒粒度的额；
    腾讯快照虽有 amount，但每 5 秒再打一次外网只为存一个用不上的字段不值。
    复盘浮层只用 p（价格线）和 v（每分钟量柱），额缺失不影响量价形态判断。
    **宁可字段空着，也不填 0 冒充**——0 会让人算出「成交额 0」这种假结论。
    """
    print("[tka] 持仓 TICK 采集启动（测试版通道 · 5s · 无内外盘）", flush=True)
    while True:
        t0 = time.time()
        try:
            codes = _tka_codes()
            if codes:
                _tka_subscribe(codes)
                # _tq_pv 吃 TQ 格式（600519.SH），返回也是 TQ 格式
                pv = _tq_pv([_tqc(c) for c in codes]) or {}
                rows = []
                now = time.time()
                for c6 in codes:
                    tq_c = _tqc(c6)
                    v = pv.get(tq_c) or pv.get(c6) or {}
                    if not isinstance(v, dict):
                        continue
                    try:
                        px = float(v.get("Now") or 0)
                        vol = float(v.get("Volume") or 0)
                    except (TypeError, ValueError):
                        continue
                    # 盘前 Now=0 是「还没撮合」，不是停牌——不落盘，免得整夜写 0 值
                    if px <= 0:
                        continue
                    amt = None
                    try:
                        amt = float(v.get("Amount") or 0) or None
                    except (TypeError, ValueError):
                        pass
                    rows.append({"t": round(now, 1), "c": c6, "p": px,
                                 "v": round(vol, 0), "i": None, "o": None,
                                 "a": amt, "b": None, "s": None, "w": None})
                _tka_append(rows)
                _tka_min(rows)
        except Exception as e:
            _TKA["err"] = f"{type(e).__name__}: {e}"
            print(f"[tka] 异常: {_TKA['err']}", flush=True)
        el = time.time() - t0
        time.sleep(max(1.0, 5.0 - el))


def m37_loop():
    """m37 循环：竞价期 10s 一档（采样密度决定 9:20 分界的可用性），
    盘中/盘后 60s（结果已固化，只需跟随展示）。"""
    while True:
        try:
            now = datetime.now()
            hm = now.hour * 60 + now.minute
            wd = now.weekday()
            if wd >= 5:
                time.sleep(300)
                continue
            out = _m37_round()
            with LOCK:
                STATE["modules"]["m37"] = out
            if 555 <= hm < 570:
                time.sleep(10)
            elif 540 <= hm < 900:
                time.sleep(60)
            else:
                time.sleep(300)
        except Exception as e:
            print(f"[m37] 异常: {type(e).__name__} {e}", flush=True)
            time.sleep(30)


def m38_loop():
    """m38 循环：只负责把最新一分钟的判定刷进 payload。

    判定本身在 tick_arch_loop 里做（`_tka_min` 跨分钟才触发），这里不复算——
    两个循环各算一遍必然算出两个数，页面就会在两次刷新之间跳来跳去。
    """
    while True:
        try:
            with LOCK:
                STATE["modules"]["m38"] = _tka_payload()
        except Exception as e:
            print(f"[m38] 异常: {type(e).__name__} {e}", flush=True)
        time.sleep(30)


_ANCHOR = {"ts": 0.0, "data": [], "day": None}


def _anchor_ctx(ttl=30, top=40, n=5, min_lbc=2):
    """断板锚池：最近 n 个交易日内涨停过、今天**确实没涨停**的票（2 板及以上）。

    为什么门槛是 2 板：**首板失败是滞后指标**——它出现时退潮已经在进行中，
    放进锚池只会制造噪音。真正有话可说的是中位断板（2~3 板）和高位断板（≥4 板）。

    为什么不能只扫"昨天涨停池 − 今天涨停池"：那只覆盖 T+1。大业股份 10-26 炸板、
    10-27 已经是断板次日，再过一天就彻底看不见了——必须靠台账才能一直跟着。

    **三层核对（缺一不可）**：
      ① 台账给「谁曾经涨停 + 断板第几天」——但台账 today 的行要 15:05 才追加，
         盘中「今天是否涨停」在台账里根本没有，必须靠实时行情补；
      ② TQ 实时行情判今日状态：涨幅 ≥ 涨停幅-0.3 → **今日涨停，不是断板，直接剔除**。
         赛福天 10-27 一字四板却被当成锚，就是因为只信台账、没做这一步；
      ③ 腾讯行情核对**名称**：台账是按「某日池子」落的，池子偶发错位会把
         603719 写成「赛福天 3板」（真身是良品铺子 1板）。名称不一致时以实时为准，
         并把台账原值留在 `name_ledger` 里，页面能看到「核对不符」而不是被悄悄改掉。
    """
    now = time.time()
    today = datetime.now().strftime("%Y%m%d")
    if (_ANCHOR["data"] is not None and _ANCHOR["day"] == today
            and now - _ANCHOR["ts"] < ttl):
        return _ANCHOR["data"]
    out, cands = [], []
    try:
        cands = LED.broken_on(LED.load(), today, n=n, min_lbc=min_lbc)[:top]
    except Exception as e:
        print(f"[anchor] 台账读取失败: {e}", flush=True)
    # 今日实时涨停池（东财池每轮刷新，用来做名称/状态的第二来源）
    with LOCK:
        ztp = {str(p.get("c")): p for p in (_ZT_RAW.get("pool") or []) if p.get("c")}
    if cands:
        q = _tq_rich([c["code"] for c in cands]) or {}
        # 腾讯只用来核对名称（TQ 不给 name），失败不影响锚池本身
        txc = []
        for c in cands:
            tc = _tx_code(c["code"])
            if tc:
                txc.append(tc)
        tn = _tencent_rich(txc) if txc else {}
        tn_by6 = {str(k)[2:]: v for k, v in tn.items()}
        prog = _prog_frac()
        for c in cands:
            qq = q.get(c["code"]) or {}
            if not qq.get("price"):
                continue
            pc0, pr0 = qq.get("last_close"), qq.get("price")
            lim = DB.limit_pct(c["code"], c["name"])
            live_pct = round((pr0 / pc0 - 1) * 100, 2) if (pc0 and pr0) else None
            # ② 今日涨停（含一字板）→ 不是断板，剔除
            if live_pct is not None and live_pct >= lim - 0.3:
                continue
            # ③ 名称核对：实时优先，台账原值留档
            name, name_ledger, mismatch = c["name"], None, False
            live_name = (tn_by6.get(c["code"]) or {}).get("name") \
                or (ztp.get(c["code"]) or {}).get("n")
            if live_name and str(live_name).replace(" ", "") != str(c["name"] or "").replace(" ", ""):
                name_ledger = c["name"]
                name = live_name
                mismatch = True
            r = DB.anchor_q(c["row_last"],
                            {**qq, "code": c["code"], "name": name}, prog)
            adj, strength = DB.anchor_adj(r["q"], c["lbc"], c["td"])
            # 今日状态：断板 / 跌停 / 炸板后收绿
            if live_pct is not None and live_pct <= -(lim - 0.3):
                tstate = "今日跌停"
            elif (ztp.get(c["code"]) or {}).get("zbc"):
                tstate = "今日炸板"
            else:
                tstate = "断板中"
            out.append({
                "code": c["code"], "name": name, "hy": c["hy"],
                "name_ledger": name_ledger, "name_mismatch": mismatch,
                "today_state": tstate, "live_pct": live_pct,
                "lbc": c["lbc"], "td": c["td"], "d_last": c["d_last"],
                "decay": DB.anchor_decay(c["td"]),
                "q": r["q"], "level": r["level"], "note": r["note"],
                "parts": r["parts"], "vr": r.get("vr"), "cp": r.get("cp"),
                "brk": r.get("brk"), "adj": adj, "strength": strength,
                "pct": qq.get("pct"), "price": qq.get("price"),
                "amount_yi": qq.get("amount_yi"),
            })
        out.sort(key=lambda x: -(x["q"] * (x["decay"] or 0)))
    _ANCHOR.update({"ts": now, "data": out, "day": today})
    return out


# ================= 板块体检（V4.2）：题材线 → 行业板指 → 量价/位置/形态 =================
_SEC_K = {"ts": 0.0, "data": {}, "err": None, "ms": None}
_SECTOR_MAP = {"ts": 0.0, "map": {}}

# 东财 hybk 二级行业 → 通达信 881 一级板（只补**确定**的归属）。
# 用途见 _sector_code_of：`{}` 之外的名字一律报「未匹配」，绝不按字面猜——
# 猜错板指会让整条线的量价/位置/风险结论一起错，比缺失更危险。
_HYBK_ALIAS = {
    "百货": "一般零售", "超市": "一般零售", "商贸零售": "一般零售",
    "专业连锁": "一般零售", "商业物业": "商业物业经营",
    "白酒": "酿酒", "啤酒": "酿酒", "黄酒": "酿酒", "其他酒类": "酿酒",
    "化学制剂": "化学制药", "原料药": "化学制药",
    "计算机设备": "IT设备", "计算机应用": "软件服务",
    "银行": "全国性银行",
    "保险": "保险", "证券": "证券", "多元金融": "多元金融",
    "电力": "电力", "燃气": "燃气", "水务": "水务",
}


def _sector_map():
    """{板名: 代码} 映射（128 个 881xxx 行业 + 459 个概念），缓存 30 分钟。

    实测 sector_map.json 的 881 行业名**不带 Ⅱ/Ⅲ 后缀**，而题材线的 subs 来自东财
    hybk（4 个字，如「汽车零部」）——所以匹配必须先归一、再前缀模糊，否则一半对不上。
    """
    now = time.time()
    if _SECTOR_MAP["map"] and now - _SECTOR_MAP["ts"] < 1800:
        return _SECTOR_MAP["map"]
    try:
        m = json.loads((ROOT / "gator_v2" / "data" / "sector_map.json")
                       .read_text(encoding="utf-8")).get("map") or {}
    except Exception as e:
        print(f"[sec] sector_map 读取失败: {e}", flush=True)
        m = _SECTOR_MAP["map"]
    if m:
        _SECTOR_MAP.update({"ts": now, "map": m})
    return _SECTOR_MAP["map"] or m


def _sector_code_of(ind_name):
    """行业名 → 881xxx 板指代码。精确归一 → 别名 → 前缀模糊 → 分词重试。

    为什么需要别名和分词（都是实测踩出来的）：
      · 东财 hybk 有时给**二级行业名**，通达信 881 体系里没有同名板——
        「百货」不在任何 881 板名前缀里，前缀模糊永远匹配不上，整条零售线体检直接失败。
        这类只能人工补**确定**的归属（_HYBK_ALIAS），宁可报「未匹配」也不猜：
        猜错的板指会把整条线的量价/风险结论一起带偏。
      · 有时给复合名「隔膜/材料」，按 `/` 拆开逐个试才可能命中。
    """
    if not ind_name:
        return None
    m = _sector_map()
    inds = {n: c for n, c in (m or {}).items() if str(c).startswith("881")}
    if not inds:
        return None
    h = BD.norm_hybk(ind_name)

    def _hit(key):
        if not key:
            return None
        for n, c in inds.items():
            if BD.norm_hybk(n) == key:
                return c
        for n, c in inds.items():
            nn = BD.norm_hybk(n)
            if len(key) >= 2 and (nn.startswith(key) or key.startswith(nn)):
                return c
        return None

    c = _hit(h)
    if c:
        return c
    alias = _HYBK_ALIAS.get(h)
    if alias:
        c = _hit(BD.norm_hybk(alias))
        if c:
            return c
    # 复合名：「隔膜/材料」「电子元件(ECU)」→ 拆词重试（长词优先，短词容易误中）
    toks = [t for t in re.split(r"[/、，,()（）\s]+", h) if len(t) >= 2]
    for t in sorted(toks, key=len, reverse=True):
        c = _hit(t) or _hit(BD.norm_hybk(_HYBK_ALIAS.get(t, "")))
        if c:
            return c
    return None


def _sector_kline(ttl=600):
    """128 个行业板指的 70 日 K（Close/High/Low/Amount），缓存 ttl 秒。

    **实测一次 1803ms**（128 只 × 70 天），绝不能塞进 15s 循环——这是慢变数据，
    10 分钟刷一次足够。当日实时涨跌幅另走 `_review_sector`（count=2，轻量）。
    单位：Amount 是**万元**，这里转成**亿元**给 board.py（board 统一吃亿元）。
    """
    now = time.time()
    if _SEC_K["data"] and now - _SEC_K["ts"] < ttl:
        return _SEC_K["data"]
    if not TQ_OK:
        return _SEC_K["data"]
    inds = {n: c for n, c in (_sector_map() or {}).items() if str(c).startswith("881")}
    if not inds:
        return _SEC_K["data"]
    t0 = time.time()
    try:
        md = _tq_call(tq.get_market_data,
                      field_list=["Close", "High", "Low", "Amount"],
                      stock_list=list(inds.values()), count=70,
                      period="1d", dividend_type="none") or {}
    except Exception as e:
        _SEC_K["err"] = f"{type(e).__name__}: {e}"
        print(f"[sec] 板指日K失败: {_SEC_K['err']}", flush=True)
        return _SEC_K["data"]
    close, high, low, amt = (md.get("Close"), md.get("High"),
                             md.get("Low"), md.get("Amount"))
    if close is None or close.empty:
        _SEC_K["err"] = "板指日K为空"
        return _SEC_K["data"]
    data = {}
    for _n, c in inds.items():
        if c not in getattr(close, "columns", []):
            continue
        try:
            cl = [float(v) for v in close[c].dropna().values]
        except Exception:
            continue
        if len(cl) < 25:
            continue
        def _col(df):
            if df is None or c not in getattr(df, "columns", []):
                return cl
            v = [float(x) for x in df[c].dropna().values]
            return v if len(v) == len(cl) else cl
        hi = _col(high)
        lo = _col(low)
        am = [round(x / 1e4, 4) for x in _col(amt)] if amt is not None else [0.0] * len(cl)
        dates = [t.strftime("%Y-%m-%d") for t in close.index]
        # 盘前 TQ 会先给每只票/每个板指建一根「今日空根」（close=0）。不剔掉的话：
        #   板指涨幅 = 0/昨收 − 1 = **−100%** → `_etf_board_pct` 输出 −100
        #   → `etf.dev_index` 分母 1+(−100)/100 = 0 → ZeroDivisionError，整轮 etf_loop 打挂；
        #   同时 board.line_check 会把「−100% 暴跌」当成真实的板块崩塌写进体检结论。
        # 2026-11-02 08:52 盘前实测踩到（日志零除栈 + 分组板指全 −100）。
        if cl and cl[-1] <= 0:
            cl = cl[:-1]
            for _a in (hi, lo, am):
                if len(_a) == len(cl) + 1:
                    _a.pop()
            if len(dates) == len(cl) + 1:
                dates = dates[:-1]
            if len(cl) < 25:
                continue
        data[c] = {"cl": cl, "hi": hi, "lo": lo, "am": am, "dates": dates}
    _SEC_K.update({"ts": now, "data": data, "err": None,
                   "ms": round((time.time() - t0) * 1000)})
    return data


def _line_board_check(line, zb_by_ind=None, zt_by_ind=None):
    """单条主线/支线的板块体检。

    链路：line["subs"]（{细分行业: 家数}）→ 取家数最多的行业 → 881xxx 板指代码
          → 70 日 K（缓存）→ BD.line_check（量价 + 位置 + 形态 + 线内炸板 + 风险标签）

    为什么用 subs 最多的那个行业而不是全部：一条题材线常跨 3~6 个细分行业，
    板指只能取一个代表。取**家数最多**的那个，等于「这条线的重心在哪」。
    全部行业的形态会在 subs 里一并列出（前端展示用），但风险标只挂重心那个。
    """
    subs = (line or {}).get("subs") or {}
    theme = (line or {}).get("theme")
    if not subs:
        return {"theme": theme, "ok": False, "why": "无细分行业（题材未归类）"}
    # 按家数降序遍历，取**第一个能匹配到 881 板指**的行业。
    # 不能只取家数最多的那个：题材线的 subs 里常混进「电子控制单元(ECU)」这类
    # 非标准行业名（东财会把概念当行业塞进 hybk），它匹配不上 881 板指，
    # 于是整条线体检直接失败——实测踩过（汽车零部件就是这么丢的）。
    ind, code = None, None
    tried = []
    for _ind in sorted(subs, key=lambda k: -(subs.get(k) or 0)):
        _c = _sector_code_of(_ind)
        tried.append(_ind)
        if _c:
            ind, code = _ind, _c
            break
    if not code:
        return {"theme": theme, "ok": False,
                "why": f"细分行业均未匹配到 881 板指（{('/'.join(tried[:3]))}）",
                "ind": subs and max(subs, key=lambda k: subs.get(k) or 0)}
    k = (_sector_kline() or {}).get(code)
    if not k:
        return {"theme": theme, "ok": False, "why": f"板指 {code} 日K缺失", "ind": ind}

    # 行业名的三套写法必须打通，否则「线内涨停 / 线内炸板 / 线内市值」会全是 0：
    #   ① line["subs"] 的 key —— 题材归类的产物，可能是东财二级行业名（百货 / 汽车零部）
    #   ② 涨停池·炸板池的 hybk —— 东财原始 4 字（一般零售 / 汽车零部）
    #   ③ 881 板指名           —— 通达信一级行业（一般零售 / 汽车零部件）
    # 同一个行业在这三处的名字经常不同（实测：线 subs 是「百货」，涨停池是「一般零售」，
    # 直接 get("百货") 拿到空列表 → 线内市值算不出来、线内炸板报 0）。
    # 所以按**板指代码**反查出一组等价名，再合并去重。
    _keys = {ind, BD.norm_hybk(ind)}
    _al = _HYBK_ALIAS.get(BD.norm_hybk(ind))
    if _al:
        _keys.add(_al)
    for _n, _c in (_sector_map() or {}).items():
        if _c == code:
            _keys.add(_n)
            _keys.add(BD.norm_hybk(_n))

    def _rows_of(m):
        out, seen = [], set()
        for kk in _keys:
            for r_ in ((m or {}).get(kk) or []):
                cc = str(r_.get("code") or "")
                if cc and cc not in seen:
                    seen.add(cc)
                    out.append(r_)
        return out

    # zt_by_ind 的值是**完整行列表**（不是计数）——线内市值分布要用到 ltsz。
    # 只拿计数就算不出「这条线炒的是小票还是大票」，而这正是用户第 8 条的诉求。
    zt_rows = _rows_of(zt_by_ind)
    zt_n = len(zt_rows) or line.get("zt_n") or 0
    zb_rows = _rows_of(zb_by_ind)
    mb = line.get("max_board") or 0
    # 龙头炸板：本线最高板的那只票今天在炸板池里
    leader = line.get("leader") or {}
    lcode = str((leader or {}).get("code") or (leader or {}).get("c") or "")
    leader_zb = bool(lcode) and any(str(r.get("code")) == lcode for r in zb_rows)
    # 广度：本线细分行业里涨停数 / (涨停+炸板)，作为「线内上涨占比」的近似
    breadth = None
    if zt_n + len(zb_rows) > 0:
        breadth = round(100.0 * zt_n / (zt_n + len(zb_rows)), 1)

    r = BD.line_check(theme, k["cl"], k["hi"], k["lo"], k["am"],
                      zt_n=zt_n, zb_rows=zb_rows, mb=mb,
                      leader_zb=leader_zb, breadth=breadth,
                      dates=k.get("dates"), level=line.get("level"))
    # 线内市值：这条线今天涨停的票是小票还是大票？
    # 分母用全市场存量占比（_BREADTH_CACHE["cap"]），与温度卡同一套基准，
    # 这样「全局中盘主导」和「某条线超大盘主导」才是可比的（都是超额倍数）。
    #
    # 三条必须写明的降级，否则会说出假话：
    #   ① min_n=2 —— 线内常只有 2~5 家涨停，用全局的自适应 min_n(盘初=1) 会让
    #      「1 家小盘 + 1 家大盘」直接判成主导，等于凭一只票给整条线定性。
    #   ② 基准缺失（宽度首轮还没跑完 / 新浪翻页被限流）→ 不判主导，只报分布。
    #      此时超额倍数算不出来，硬给「均衡」是在假装算过。
    #   ③ 样本 <2 家 → 明说样本不足。
    cap_dom = None
    if zt_rows:
        try:
            cap_cur = BD.cap_profile(
                [{"cap_yi": x.get("cap_yi"), "pct": x.get("pct"),
                  "is_zt": True, "hy": ind} for x in zt_rows])
            _base = _BREADTH_CACHE.get("cap")
            cap_dom = BD.cap_dominance(cap_cur, _base, min_n=2)
            cap_dom["base_ok"] = bool(_base)
            cap_dom["median_cap"] = (cap_cur.get("_all") or {}).get("median_cap")
            _n = (cap_cur.get("_all") or {}).get("n") or 0
            if _n < 2:
                cap_dom["text"] = f"线内仅{_n}家涨停，样本不足"
            elif not _base:
                _med = cap_dom.get("median_cap")
                cap_dom["text"] = ("基准缺失，暂不判主导"
                                   + (f"（线内中位{_med:.0f}亿）" if _med else ""))
            else:
                cap_dom["text"] = BD.cap_text(cap_dom)
        except Exception as e:
            print(f"[hero] 线内市值异常 {theme}: {e}", flush=True)
    r.update({"code": code, "ind": ind, "subs_n": len(subs),
              "subs": dict(sorted(subs.items(), key=lambda kv: -(kv[1] or 0))[:5]),
              "zt_n": zt_n, "zb_n": len(zb_rows), "cap": cap_dom})
    return r


def _hero_risk_summary(lines, zb_by_ind=None, zt_by_ind=None):
    """把各线风险收敛成一条「主线体检」摘要（/hero 顶部用）。

    F 专家的红线：同屏红色超过 3 个 = 标失效。所以摘要只提炼最坏的那条，
    其余计数呈现。
    """
    checked = []
    for ln in lines:
        try:
            c = _line_board_check(ln, zb_by_ind, zt_by_ind)
        except Exception as e:
            print(f"[hero] 体检异常 {ln.get('theme')}: {e}", flush=True)
            c = {"theme": ln.get("theme"), "ok": False, "why": str(e)}
        checked.append(c)
    okc = [c for c in checked if c.get("ok")]
    hi = [c for c in okc if c.get("mark") == "high"]
    mid = [c for c in okc if c.get("mark") == "mid"]
    good = [c for c in okc if c.get("mark") == "good"]
    zb_total = sum(c.get("zb_n") or 0 for c in okc)
    worst = None
    if hi:
        worst = max(hi, key=lambda c: sum(1 for r in (c.get("risk") or []) if r["lv"] == "high"))
    elif mid:
        worst = mid[0]
    text = ""
    if worst:
        text = f"{worst['theme']}：{worst['verdict']}"
    elif okc:
        text = f"主线体检无高危信号（{len(good)}条健康 / 共{len(okc)}条）"
    return {
        "n": len(checked), "ok_n": len(okc),
        "high_n": len(hi), "mid_n": len(mid), "good_n": len(good),
        "zb_total": zb_total,
        "worst": ({k: worst.get(k) for k in
                   ("theme", "level", "ind", "mark", "verdict", "risk_top",
                    "board", "pos", "vp", "line", "risk", "levels", "kshape",
                    "cap")}
                  if worst else None),
        "text": text,
    }


def _zb_zt_by_ind():
    """炸板池 / 涨停池 按**归一行业**分组，供主线体检算「线内炸板」与「线内市值」。

    为什么要按行业分组而不是按题材：题材线是 AI 归出来的（一个题材跨多个行业），
    而炸板票只带 hybk 行业。所以两边通过「行业」对齐——line["subs"] 里的行业名
    与这里分组用的行业名都走同一个 BD.norm_hybk() 归一，才能对得上。

    zt_by 返回**完整行**（不是计数）：线内市值分布要用到 ltsz，只给计数就算不了。
    """
    zb_rows = _zb_rows_of(_em_pool("ZB", _dstr()) or [])
    zb_by = {}
    for r in zb_rows:
        zb_by.setdefault(BD.norm_hybk(r.get("hybk")), []).append(r)
    zt_by = {}
    for p in (_ZT_RAW.get("pool") or []):
        if not isinstance(p, dict):
            continue
        ind = BD.norm_hybk(p.get("hybk"))
        try:
            cap_yi = round(float(p.get("ltsz") or 0) / 1e8, 2)
        except (TypeError, ValueError):
            cap_yi = None
        try:
            zdp = float(p.get("zdp") or 0)
        except (TypeError, ValueError):
            zdp = None
        zt_by.setdefault(ind, []).append({
            "code": str(p.get("c") or ""), "name": p.get("n"),
            "cap_yi": cap_yi, "pct": zdp, "is_zt": True, "hy": ind,
            "lbc": p.get("lbc"),
        })
    return zb_by, zt_by


def _hero_engine():
    """主线引擎：五维评分把 20 张题材卡收敛为 主线/候选/支线/观察 四级。
    五维（用本地历史数据）：持续性30（近5交易日archive出现天数）+ 高度25（连板）
    + 扩散20（细分广度+涨停环比）+ 人气15（东财股吧人气榜上榜）+ 梯队10（321完整性）。
    口径：主线≠唯一，但也不是20条——通常1~2条主线+2~4条候选。"""
    with LOCK:
        m25 = STATE.get("modules", {}).get("m25") or {}
        m26 = STATE.get("modules", {}).get("m26") or {}
    cards = m25.get("cards") or []
    theme_stat = m26.get("theme_stat") or {}
    # 注意：题材卡为空也要继续——首板集群/集群选股只依赖涨停池行业，不走 AI 归类，
    # 盘初 m25 未就绪时依然要能出集群（这是"先发现集群、再找机会"的入口）。
    if not cards:
        cards = []
    # 历史档案：近5日题材出现记录 + 昨日涨停数（环比）
    hist_days, prev_zt = [], {}
    try:
        arch = json.loads(_ARCH_PATH.read_text(encoding="utf-8"))
        for d in sorted(arch.keys(), reverse=True):
            th = arch[d].get("themes")
            if isinstance(th, list):
                hist_days.append({t["theme"]: t for t in th if isinstance(t, dict)})
                for t in th:
                    if isinstance(t, dict) and t.get("theme"):
                        prev_zt.setdefault(t["theme"], t.get("zt_n") or 0)
            if len(hist_days) >= 5:
                break
    except Exception:
        pass
    n_arch = len(hist_days)
    prev_norm = {_norm_theme(k): (v or 0) for k, v in prev_zt.items()}
    out_lines = []
    for c in cards:
        tn = c["theme"]
        # 1 持续性（档案天数不足时按现有天数归一并打6折，标注积累中；满5日足额）
        d_seen = sum(1 for day in hist_days if _norm_theme(tn) in {_norm_theme(k) for k in day})
        persist = round(d_seen / max(n_arch, 1) * 30 * (1.0 if n_arch >= 5 else 0.6), 1) if n_arch else 0.0
        # 2 高度
        height = round(min(c.get("max_board") or 0, 6) / 6 * 25, 1)
        # 3 扩散：细分广度 + 涨停环比增量
        sp_sub = min(len(c.get("subs") or {}), 6) / 6 * 10
        dz = c["zt_n"] - prev_norm.get(_norm_theme(tn), 0)
        sp_dz = max(0.0, min(dz, 5)) / 5 * 10
        spread = round(sp_sub + sp_dz, 1)
        # 4 人气（人气榜前100中该题材上榜家数）
        pop = round(min(theme_stat.get(tn, 0), 4) / 4 * 15, 1)
        # 5 梯队 321 完整性
        lad = c.get("ladder") or {}
        lad_score = (4 if any(int(b) >= 3 for b in lad) else 0) \
            + (3 if lad.get("2") else 0) + (3 if (lad.get("1") or 0) >= 3 else 0)
        score = round(persist + height + spread + pop + lad_score, 1)
        mb = c.get("max_board") or 0
        if score >= 60 and mb >= 3 and (c["zt_n"] >= 4 or d_seen >= 2):
            level = "主线"
        elif score >= 45:
            level = "候选主线"
        elif score >= 30:
            level = "支线"
        else:
            level = "观察"
        out_lines.append({
            "theme": tn, "level": level, "score": score,
            "parts": {"persist": persist, "height": height, "spread": spread,
                      "pop": pop, "ladder": lad_score},
            "persist_days": d_seen, "arch_days": n_arch,
            "zt_n": c["zt_n"], "strong_n": c["strong_n"], "max_board": mb,
            "leader": c.get("leader"), "subs": c.get("subs"),
            "ladder": lad, "role_stat": c.get("role_stat"),
            "diff": c.get("diff"),
            "pop_n": theme_stat.get(tn, 0),
            "top_stocks": [s for s in c.get("stocks", [])][:8]})

    # —— 断板锚：断板票只给「否决权 + 修正权」，永不给「入选权」——
    # 它能把一条线从 A 打到 C，但不能把一条不存在的线抬成存在，所以这里只做加减分修正，
    # 不去改「主线成立」的条件（zt_n / max_board 那些硬指标照旧）。
    anchors = []
    try:
        anchors = _anchor_ctx()
        amap = DB.fill_anchors(anchors, out_lines) if anchors else {}
        for ln in out_lines:
            a = amap.get(ln["theme"])
            if not a:
                continue
            base = ln["score"]
            s2 = round(max(0.0, min(100.0, base + a["adj"])), 1)
            ln["score_base"] = base
            ln["score"] = s2
            ln["anchor"] = {k: a.get(k) for k in
                            ("code", "name", "hy", "lbc", "td", "q", "level",
                             "note", "decay", "adj", "strength", "pct",
                             "amount_yi", "brk")}
            ln["anchor_adj"] = a["adj"]
            # 续命指数：这条线有多少分是靠一只断板票撑着（透明比精确重要）
            ln["anchor_l"] = round(max(0.0, a["adj"]) / s2 * 100, 1) if s2 else 0.0
            mb2 = ln["max_board"]
            if s2 >= 60 and mb2 >= 3 and (ln["zt_n"] >= 4 or ln["persist_days"] >= 2):
                ln["level"] = "主线"
            elif s2 >= 45:
                ln["level"] = "候选主线"
            elif s2 >= 30:
                ln["level"] = "支线"
            else:
                ln["level"] = "观察"
            if ln["anchor_l"] > 35:
                ln["anchor_warn"] = "靠锚续命"
    except Exception as e:
        print(f"[hero] 断板锚异常: {e}", flush=True)

    order = {"主线": 0, "候选主线": 1, "支线": 2, "观察": 3}
    out_lines.sort(key=lambda x: (order[x["level"]], -x["score"]))
    note = ""
    if n_arch < 5:
        note = f"持续性维度数据积累中（档案{n_arch}/5日），评分以高度/扩散/人气为主"
    lv = [x["level"] for x in out_lines]
    # —— 首板集群 / 集群聚合 / 集群选股（不依赖 m25 题材卡，直接扫涨停池行业）——
    scan, picks, scan_all = None, [], None
    try:
        scan = _cluster_scan()
        if scan:
            tech = (_load_prod_snap() or {}).get("tech") or {}
            picks = _cluster_picks(scan, tech)
            scan_all = _sector_scan()      # 集群内全票扫描（当日买/次日买）
    except Exception as e:
        print(f"[hero] 集群扫描异常: {e}", flush=True)

    # —— 板块体检（V4.2）：主线/支线 → 行业板指 → 量价 + 位置 + K线形态 + 线内炸板 ——
    # 只对前 8 条做（主线+候选+靠前的支线）。观察类有几十条，全算既慢又没人看。
    risk_sum = {"n": 0, "ok_n": 0, "high_n": 0, "mid_n": 0, "good_n": 0,
                "zb_total": 0, "worst": None, "text": "体检未执行"}
    try:
        zb_by, zt_by = _zb_zt_by_ind()
        for _i, ln in enumerate(out_lines):
            # 主线/候选/支线都算；观察类只算前 8 条（几十条观察线既慢又没人看）
            if order.get(ln.get("level"), 9) <= 2 or _i < 8:
                ln["board_check"] = _line_board_check(ln, zb_by, zt_by)
        risk_sum = _hero_risk_summary(out_lines[:8], zb_by, zt_by)
    except Exception as e:
        print(f"[hero] 板块体检异常: {e}", flush=True)
        risk_sum["text"] = f"体检异常: {type(e).__name__} {e}"

    return {"ts": time.time(), "lines": out_lines,
            "risk": risk_sum,
            "stats": {"hero_n": lv.count("主线"), "cand_n": lv.count("候选主线"),
                      "sub_n": lv.count("支线"), "watch_n": lv.count("观察")},
            "clusters": (scan or {}).get("clusters") or [],
            "cats": (scan or {}).get("cats") or [],
            "picks": picks,
            "board_list": _board_list(picks),
            "scan": scan_all,
            "anchors": anchors[:12],
            "anchor_stat": {"n": len(anchors),
                            "s": sum(1 for a in anchors if a.get("level") == "S"),
                            "a": sum(1 for a in anchors if a.get("level") == "A"),
                            "d": sum(1 for a in anchors if a.get("level") == "D")},
            "cluster_stat": {"zt_n": (scan or {}).get("zt_n"),
                             "fb_n": (scan or {}).get("fb_n"),
                             "cluster_n": len((scan or {}).get("clusters") or []),
                             "cat_n": len((scan or {}).get("cats") or [])},
            "note": note}


_POS_C = {"ts": 0.0, "key": "", "data": {}}


def _pos_map(codes, days=130, ttl=240):
    """位置体检表 {code: position_check 结果}（TQ 日K，独立于任何池字段）。

    和 `_tq_rich` 分开的原因：`_tq_rich` 只给末值（价/涨幅/量比），而位置体检要
    **历史序列**（20/60 日涨幅、60 日分位、MA60 乖离）。拿末值算不出来。
    缓存键含代码集合：首板池每分钟在变，只按时间缓存会把上一分钟的票当成这一分钟的。

    位置口径是 **60 日**（用户：「改看 60 天的位置吧」），250 日分位只留作参照列。
    涨停幅传进去是因为 20cm 票的 MA60 乖离天然大一倍，阈值不能和 10cm 共用。
    """
    codes = [str(c) for c in (codes or []) if c]
    if not codes or not TQ_OK:
        return {}
    key = hashlib.md5(",".join(sorted(codes)).encode()).hexdigest()[:12]
    now = time.time()
    if _POS_C["key"] == key and now - _POS_C["ts"] < ttl:
        return _POS_C["data"]
    ser = _tq_series(codes, days=days)
    out = {}
    for c, s in ser.items():
        try:
            p = DB.position_check(s, lp=LED.limit_pct(c))
            if p.get("ok"):
                out[c] = p
        except Exception:
            continue
    _POS_C.update({"ts": now, "key": key, "data": out})
    return out


_LV_C = {"ts": 0.0, "key": "", "data": {}}


def _lv_map(codes, days=130, ttl=240):
    """90 日压力支撑 + 前置波次 {code: {"lv": levels_90, "prior": prior_wave}}。

    两件事一起算是因为共用同一份日K序列（`_tq_series` 已按 code 缓存），
    而且它们回答的是同一个问题的两半：
      · `prior_wave`  → 「这是第几波的首板」（前面涨过几轮才算接力）
      · `levels_90`   → 「上方还有几道梁、下方还有几层托」（空间和破位在哪）

    只用于**今日首板/一进二**（首板之后还没 K 线，`wave_state` 在这里永远返回
    「第一波进行中」，没有信息量）；历史首板的事件跟踪走 `_fb_watch` 里的 `wave_state`。
    """
    codes = [str(c) for c in (codes or []) if c]
    if not codes or not TQ_OK:
        return {}
    key = hashlib.md5(",".join(sorted(codes)).encode()).hexdigest()[:12]
    now = time.time()
    if _LV_C["key"] == key and now - _LV_C["ts"] < ttl:
        return _LV_C["data"]
    ser = _tq_series(codes, days=days)
    out = {}
    for c, s in ser.items():
        cl = s.get("c") or []
        if not cl:
            continue
        try:
            lp = LED.limit_pct(c)
            out[c] = {"lv": DB.levels_90(s, price=cl[-1]),
                      "prior": DB.prior_wave(s, len(cl) - 1, lp=lp)}
        except Exception:
            continue
    _LV_C.update({"ts": now, "key": key, "data": out})
    return out


def _lvs(row, top=3):
    """把 levels_90 压成前端好用的几列。"""
    lv = (row or {}).get("lv") or {}
    res = [{"px": x["px"], "dist": x["dist"], "kinds": x["kinds"], "touch": x["touch"]}
           for x in (lv.get("res") or [])[:top]]
    sup = [{"px": x["px"], "dist": x["dist"], "kinds": x["kinds"], "touch": x["touch"]}
           for x in (lv.get("sup") or [])[:top]]
    return {"lv_res": res, "lv_sup": sup,
            "lv_hi90": lv.get("hi90"), "lv_lo90": lv.get("lo90"),
            "lv_pos90": lv.get("pos90"),
            "lv_room": res[0]["dist"] if res else None,      # 距最近压力
            "lv_cushion": sup[0]["dist"] if sup else None,   # 距最近支撑
            "lv_note": lv.get("note")}


_FBW = {"ts": 0.0, "day": "", "data": None, "err": None}


def _fb_watch(n_days=20, ttl=180, cap=200):
    """首板 30 日跟踪池：近 N 个交易日所有**首板**，跟到 T+20，并做回调判定。

    为什么按「首板事件」而不是按「票」：同一只票一个月内可能两次首板，
    「只做第一次回调」这条规则只有在事件维度上才有意义。
    同一只票若多次首板，只保留最近一次——更早的已经被新的覆盖。

    数据：台账给「谁哪天首板 + 首板日的量价基准」，TQ 日K序列给「之后怎么走」。
    纯计算在 daban.py（node_perf / pullback_state），可单测。
    """
    now = time.time()
    today = datetime.now().strftime("%Y%m%d")
    if (_FBW["data"] is not None and _FBW["day"] == today
            and now - _FBW["ts"] < ttl):
        return _FBW["data"]
    out = []
    try:
        days = LED.load()
        ds = LED.days_sorted(days)
        win = [d for d in ds if d < today][-n_days:]
        fb = {}
        for d in win:
            for c, r in (days.get(d) or {}).items():
                if r.get("is_fb"):
                    prev = fb.get(c)
                    if not prev or d > prev["d"]:
                        fb[c] = r
        if fb:
            # 今日各细分行业涨停家数：回调第 2 条加分（逻辑没散）
            with LOCK:
                zt = list(_ZT_RAW.get("pool") or [])
            hy_n = collections.Counter(_norm_hybk(p.get("hybk")) for p in zt)
            codes = list(fb)[:cap]
            ser = _tq_series(codes, days=130)     # 130 日：回调用尾部，位置/波次/90日压力要 90+
            for c in codes:
                r0 = fb[c]
                s = ser.get(c) or {}
                dlist = s.get("d") or []
                if r0["d"] not in dlist:
                    continue
                i_fb = dlist.index(r0["d"])
                hy = _norm_hybk(r0.get("hy"))
                px = s["c"][-1] if s.get("c") else None
                lp = LED.limit_pct(c, r0.get("n"))
                pb = DB.pullback_state(r0, s, i_fb, price=px,
                                       sec_zt_n=hy_n.get(hy, 0))
                np_ = DB.node_perf(s, i_fb)
                ps = DB.position_check(s, lp=lp) or {}
                # 波次：首板之后走了几波（这里 i_fb 是历史首板日，序列到今天）
                ws = DB.wave_state(s, i_fb, price=px, lp=lp)
                # 首板之前走了几波：芒果 10-09 那个「首板」其实是第二波，必须能识别
                pw = DB.prior_wave(s, i_fb, lp=lp)
                wo = DB.wave_opp(ws, lu20=ps.get("lu20"), fb_low=r0.get("l"),
                                 px=px, prior=pw, pos_level=ps.get("level"))
                lv = DB.levels_90(s, price=px)
                out.append({
                    "code": c, "name": r0.get("n"), "hy": hy,
                    "d_fb": r0["d"], "bars": np_.get("bars", 0),
                    "fb_close": np_.get("base"), "fb_amt_yi": round((r0.get("amount") or 0) / 1e8, 2),
                    "lbc": r0.get("lbc"), "fbt_hm": _hhmmss(r0.get("fbt")),
                    "node": {k: np_.get(k) for k in ("t1", "t3", "t5", "t10", "t20")},
                    "max_up": np_.get("max_up"), "max_dd": np_.get("max_dd"),
                    "px": pb.get("price"), "pb_ok": pb.get("ok"),
                    "pb_n": pb.get("pass_n"), "dd": pb.get("dd"),
                    "pb_note": pb.get("note"), "conds": pb.get("conds"),
                    "plus": pb.get("plus"), "ma10": pb.get("ma10"),
                    "pos_level": ps.get("level"), "pos_tag": ps.get("tag"),
                    "pos_why": ps.get("why"), "chg20": ps.get("chg20"),
                    "chg60": ps.get("chg60"), "pos_pct": ps.get("pos_pct"),
                    "pos250": ps.get("pos250"),
                    "from_high": ps.get("from_high"), "bias60": ps.get("bias60"),
                    "lu20": ps.get("lu20"),
                    # —— 波次（第一波 / 回调 / 第二波）——
                    "w_wave": ws.get("wave"), "w_phase": ws.get("phase"),
                    "w_tag": ws.get("tag"), "w_bars": ws.get("bars"),
                    "w1_up": ws.get("w1_up"), "w_dd1": ws.get("dd1"),
                    "w2_up": ws.get("w2_up"), "w_peak1": ws.get("peak1"),
                    "w_low1": ws.get("low1"), "w_vpb": ws.get("vpb"),
                    "prior_n": pw.get("n"), "prior_tag": pw.get("tag"),
                    "prior_base": pw.get("base"), "prior_up": pw.get("now_up"),
                    "opp": wo.get("opp"), "opp_rank": wo.get("rank"),
                    "opp_tag": wo.get("tag"), "opp_why": wo.get("why"),
                    # —— 90 日压力/支撑 ——
                    "lv_res": lv.get("res"), "lv_sup": lv.get("sup"),
                    "lv_hi90": lv.get("hi90"), "lv_lo90": lv.get("lo90"),
                    "lv_note": lv.get("note"),
                })
    except Exception as e:
        _FBW["err"] = f"{type(e).__name__}: {e}"
        print(f"[m32] 首板跟踪异常: {_FBW['err']}", flush=True)
    # 排序：**波次机会 A→B1→B2 优先**（用户目标：先抓第一波，不好抓再做回调后的第二波）
    # → 回调条件通过数 → 位置低的优先 → 最大涨幅
    _PR2 = {"brk": 0, "low": 1, "mid": 2, "high": 3}
    out.sort(key=lambda x: (x.get("opp_rank") if x.get("opp_rank") is not None else 9,
                            0 if x["pb_ok"] else 1, -(x["pb_n"] or 0),
                            _PR2.get(x.get("pos_level"), 3), -(x["max_up"] or -99)))
    _FBW.update({"ts": now, "day": today, "data": out})
    return out


def _orank(r):
    """机会等级排序键：A=0 / B1=1 / B2=2 / 低位未突破=3 / 其余压到 4。

    **不能用 `r.get("opp_rank") or 9`**：A 档的 rank 就是 0，`0 or 9` 在 Python 里
    等于 9，于是「第一波第一时间」会被排到最后——这个坑静默且致命（列表看着正常，
    只是顺序反了，没有任何报错）。
    """
    v = r.get("opp_rank") if isinstance(r, dict) else None
    try:
        v = int(v)
    except Exception:
        return 4
    return min(max(v, 0), 4)


_DABAN_PATH = ROOT / "gator_v2" / "data" / "daban_pool.json"


def _hhmmss(v):
    """东财 fbt 是 93500 这种整数 → '09:35'。"""
    try:
        v = int(v or 0)
    except Exception:
        return "--"
    if v <= 0:
        return "--"
    return f"{v // 10000:02d}:{(v // 100) % 100:02d}"


def _daban_build():
    """打板专项（m32）：今日首板池打分 + 一进二跟踪 + 断板锚。

    **宽松模式**（用户口径）：只做否决，不做分数门槛——所有通过否决的首板都入池，
    分数只用于排序。理由：阈值（75/60、封单占比分档）全部未回测，先用真实样本校准，
    急着卡名单只会把真机会筛掉。
    """
    today = datetime.now().strftime("%Y%m%d")
    hm = datetime.now().hour * 60 + datetime.now().minute
    with LOCK:
        zt = list(_ZT_RAW.get("pool") or [])
    fb_rows = {}
    for p in zt:
        lbc = int(p.get("lbc") or 1)
        days = int((p.get("zttj") or {}).get("days") or lbc or 1)
        if lbc <= 1 and days <= 1:                 # 首板口径：连续1板且几天几板=1（排除反包）
            c = str(p.get("c") or "")
            if c:
                fb_rows[c] = p

    hy_n = collections.Counter(_norm_hybk(p.get("hybk")) for p in zt)
    first_hy = {}
    for c, p in fb_rows.items():
        hy = _norm_hybk(p.get("hybk"))
        t = int(p.get("fbt") or 999999)
        if hy not in first_hy or t < first_hy[hy]:
            first_hy[hy] = t

    q = _tq_rich(list(fb_rows)) if fb_rows else {}
    # **成交额必须折算成全天预估**：东财池的 amount 是「到此刻累计」，而否决项
    # 「成交额不足2亿」说的是**全天**。10:39 量能只走完 48%，用累计额卡全天门槛
    # 会把 26 只正常首板否掉 19 只（实测）——这不是票不合格，是分母少了一半。
    prog = _prog_frac()
    posm = _pos_map(list(fb_rows))
    lvm = _lv_map(list(fb_rows))
    rows = []
    for c, p in fb_rows.items():
        qq = q.get(c) or {}
        hy = _norm_hybk(p.get("hybk"))
        amt = float(p.get("amount") or 0)
        amt_est = amt / max(prog, 0.05) if amt else 0.0
        fund = float(p.get("fund") or 0)
        ltsz = float(p.get("ltsz") or 0)
        o_, h_, l_, cl_ = qq.get("open"), qq.get("high"), qq.get("low"), qq.get("price")
        # 一字板：开盘即封、全天不打开。这类票成交额天然小（买不到），
        # 用「成交额不足」否决它理由就是错的——单独标注、豁免该条否决。
        one_word = bool(o_ and h_ and l_ and abs(h_ - l_) < 0.005 and abs(o_ - h_) < 0.005)
        ps = posm.get(c) or {}
        lm = lvm.get(c) or {}
        pw = lm.get("prior") or {}
        # 今日首板的「机会」判定：`wave_state` 在这里没有后续K线、永远返回
        # 「第一波进行中」，所以只能靠 `prior_wave`（首板之前走过几轮）+ 位置。
        # 芒果 10-09 那个首板就是这样被认出来的：位置 mid、prior=2 → 非介入。
        ws_today = {"ok": True, "wave": 1, "phase": "run", "bars": 0,
                    "leg_up": qq.get("pct"), "px": cl_}
        wo = DB.wave_opp(ws_today, lu20=ps.get("lu20"), fb_low=l_,
                         px=cl_, prior=pw, pos_level=ps.get("level"))
        r = {"c": c, "n": p.get("n"), "hy": hy,
             "o": o_, "h": h_, "l": l_, "cl": cl_,
             "amount": amt_est,               # 给打分卡用全天预估，不用累计
             "ltsz": ltsz, "hs": p.get("hs"),
             "zbc": p.get("zbc"), "fbt": p.get("fbt"), "lbt": p.get("lbt"),
             "fund": fund, "vr": qq.get("vr"),
             # 位置体检字段，供 VETO 判「20日已涨超50%」「已在60日最高位且涨幅过大」
             "chg20": ps.get("chg20"), "chg60": ps.get("chg60"),
             "pos_pct": ps.get("pos_pct")}
        veto = [v for v in DB.veto_reasons(r)
                if not (one_word and v == "成交额不足2亿")]
        sc = DB.score_first_board(r, hy_n.get(hy, 1), first_hy.get(hy) == int(p.get("fbt") or 999999))
        rows.append({
            "code": c, "name": p.get("n"), "hy": hy,
            "score": sc["score"], "band": sc["band"], "parts": sc["parts"],
            "veto": veto, "ok": not veto,
            "pct": qq.get("pct"), "price": cl_,
            "amount_yi": round(amt / 1e8, 2),                 # 截至此刻（页面标注时点）
            "amount_est_yi": round(amt_est / 1e8, 2),         # 全天预估
            "fund_yi": round(fund / 1e8, 2),
            "ltsz_yi": round(ltsz / 1e8, 1),
            "hs": p.get("hs"), "zbc": int(p.get("zbc") or 0),
            "vr": qq.get("vr"),
            "fbt_hm": _hhmmss(p.get("fbt")), "lbt_hm": _hhmmss(p.get("lbt")),
            "one_word": one_word or sc["one_word"], "t_fbt": sc["t_fbt"],
            # —— 位置（60 日口径，历史K线核对，与分数完全独立）——
            "pos_level": ps.get("level"), "pos_tag": ps.get("tag"), "pos_why": ps.get("why"),
            "chg20": ps.get("chg20"), "chg60": ps.get("chg60"),
            "pos_pct": ps.get("pos_pct"), "pos250": ps.get("pos250"),
            "from_high": ps.get("from_high"), "bias60": ps.get("bias60"),
            "lu20": ps.get("lu20"),
            # —— 波次：这是第几波的首板 + 属于哪类机会 ——
            "d_fb": today,
            "prior_n": pw.get("n"), "prior_tag": pw.get("tag"),
            "prior_base": pw.get("base"), "prior_up": pw.get("now_up"),
            "opp": wo.get("opp"), "opp_rank": wo.get("rank"),
            "opp_tag": wo.get("tag"), "opp_why": wo.get("why"),
            # —— 90 日压力支撑 ——
            **_lvs(lm),
            "fb": 1,
        })
    # **band 用当日分位数，不用固定 70/55 切线**：盘中各维度会同时虚高
    # （封单/成交额在早盘天然比值大），固定切线实测 26 只里 25 只都是"强"，
    # 分档就失去排序意义。改成相对分位后，"强"永远是当日最强的那 1/4。
    # **必须在位置排序之前算**：band 只回答「封板质量排第几」，
    # 若按位置排序后的顺序算分位，77 分的票会被标成"弱"，看着像打分出错。
    rows.sort(key=lambda x: -x["score"])
    n_r = len(rows)
    for i, r in enumerate(rows):
        r["band"] = ("强" if i < max(1, n_r // 4) else
                     "中" if i < max(2, n_r * 3 // 4) else "弱")
    # **位置与波次优先于分数排序**：一个 90 分的第二波首板和一个 70 分的
    # 第一波首板，该先看的是后者——分数只回答「封得好不好」，
    # 位置回答「这个价还能不能进」，波次回答「这是第几次机会」。
    _PR = {"brk": 0, "low": 1, "mid": 2, "high": 3}
    rows.sort(key=lambda x: (_orank(x),
                             _PR.get(x.get("pos_level"), 4), -x["score"]))
    ok_rows = [r for r in rows if r["ok"]]

    # —— 一进二：昨日首板今日跟踪（台账 + 实时情形，只认 9:45 / 10:00 两个硬时点）——
    nxt = []
    try:
        days = LED.load()
        ds = LED.days_sorted(days)
        prev_d = None
        for d in reversed(ds):
            if d < today:
                prev_d = d
                break
        if prev_d:
            yfb = {c: r for c, r in (days.get(prev_d) or {}).items() if r.get("is_fb")}
            qq2 = _tq_rich(list(yfb)) if yfb else {}
            posm2 = _pos_map(list(yfb))
            lvm2 = _lv_map(list(yfb))
            for c, r0 in yfb.items():
                q2 = qq2.get(c) or {}
                if not q2.get("price"):
                    continue
                cs = DB.next_day_case(r0, {**q2, "code": c, "name": r0.get("n")}, hm)
                ps = posm2.get(c) or {}
                lm = lvm2.get(c) or {}
                pw = lm.get("prior") or {}
                # 一进二同样要过「这是第几波」：昨日首板若本身是第二波的接力板，
                # 次日就算情形判成「可跟踪」也不该按第一波的目标做。
                ws1 = {"ok": True, "wave": 1, "phase": "run", "bars": 0,
                       "leg_up": q2.get("pct"), "px": q2.get("price")}
                wo = DB.wave_opp(ws1, lu20=ps.get("lu20"), fb_low=r0.get("l"),
                                 px=q2.get("price"), prior=pw, pos_level=ps.get("level"))
                nxt.append({
                    "code": c, "name": r0.get("n"), "hy": r0.get("hy"),
                    "fb_day": prev_d, "case": cs.get("case"),
                    "case_name": DB.CASES.get(cs.get("case") or "", ""),
                    "label": cs.get("label"), "why": cs.get("why"),
                    "pct": q2.get("pct"),
                    "price": q2.get("price"),
                    "open_pct": round((q2["open"] / q2["last_close"] - 1) * 100, 2)
                    if (q2.get("open") and q2.get("last_close")) else None,
                    "amount_yi": q2.get("amount_yi"), "vr": q2.get("vr"),
                    "a1_low": r0.get("l"), "a2_close": r0.get("cl"),
                    # 位置：一进二最该看的就是「首板之前已经涨了多少」
                    "pos_level": ps.get("level"), "pos_tag": ps.get("tag"),
                    "pos_why": ps.get("why"), "chg20": ps.get("chg20"),
                    "chg60": ps.get("chg60"), "pos_pct": ps.get("pos_pct"),
                    "from_high": ps.get("from_high"), "bias60": ps.get("bias60"),
                    "lu20": ps.get("lu20"),
                    # 波次 + 90 日压力支撑
                    "prior_n": pw.get("n"), "prior_tag": pw.get("tag"),
                    "prior_up": pw.get("now_up"),
                    "opp": wo.get("opp"), "opp_rank": wo.get("rank"),
                    "opp_tag": wo.get("tag"), "opp_why": wo.get("why"),
                    **_lvs(lm),
                })
            # 排序：**机会等级优先**，再位置低的先看，最后按今日涨幅。
            # 高位票不排前面，否则页面第一屏全是「已经涨了 60%」的票。
            _PR3 = {"brk": 0, "low": 1, "mid": 2, "high": 3}
            nxt.sort(key=lambda x: (_orank(x),
                                    _PR3.get(x.get("pos_level"), 4), -(x["pct"] or -99)))
    except Exception as e:
        print(f"[m32] 一进二异常: {e}", flush=True)

    anchors = _anchor_ctx()
    lb = {"可跟踪": 0, "观察": 0, "转弱": 0, "失效": 0, "待定": 0}
    for x in nxt:
        lb[x.get("label") or "待定"] = lb.get(x.get("label") or "待定", 0) + 1

    # —— 首板 30 日跟踪 + 回调（用户：「有时候首板回调反而好把握」）——
    watch = []
    try:
        watch = _fb_watch()
    except Exception as e:
        print(f"[m32] 首板跟踪读取失败: {e}", flush=True)

    # —— 收盘后「次日操作建议」：15:00 后才有意义（盘中价格还在变）——
    advice = {"ready": False, "rows": [], "note": "15:00 收盘后生成"}
    if hm >= 900:
        try:
            amap = {}
            for a in anchors:
                amap.setdefault(a.get("hy"), a)
            cands = [r for r in rows if r["ok"] and r.get("pos_level") != "high"][:15]
            cands += [{"code": x["code"], "name": x["name"], "hy": x.get("hy"),
                       "price": x.get("price"), "band": None, "score": None,
                       "pct": x.get("pct"), "d_fb": x.get("fb_day"),
                       "pos_level": x.get("pos_level"), "pos_tag": x.get("pos_tag"),
                       "pos_why": x.get("pos_why"), "chg20": x.get("chg20"),
                       "opp": x.get("opp"), "opp_tag": x.get("opp_tag"),
                       "opp_why": x.get("opp_why")}
                      for x in nxt
                      if x.get("label") in ("可跟踪", "观察")
                      and x.get("pos_level") != "high"][:10]
            for r in cands:
                pb = {"pos": {"level": r.get("pos_level"), "tag": r.get("pos_tag"),
                              "why": r.get("pos_why"), "chg20": r.get("chg20")},
                      "wave": {"opp": r.get("opp"), "tag": r.get("opp_tag"),
                               "why": r.get("opp_why")}}
                # 匹配首板事件必须**同日**：同一只票一个月内可能两次首板，
                # 只按代码匹配会把 10 天前那次的首板形态套到今天的头上。
                if r.get("code"):
                    for w in watch:
                        if w["code"] == r["code"] and w.get("d_fb") == r.get("d_fb"):
                            pb.update({"ok": w["pb_ok"], "pass_n": w["pb_n"],
                                       "dd": w["dd"], "bars": w["bars"],
                                       "ma10": w["ma10"], "note": w["pb_note"],
                                       "wave": {"opp": w.get("opp"), "tag": w.get("opp_tag"),
                                                "why": w.get("opp_why")}})
                            break
                advice["rows"].append(DB.next_day_advice(r, pb, amap.get(r.get("hy"))))
            advice["ready"] = True
            advice["note"] = "只给纪律不给买卖建议；分档=当日分位，非绝对阈值"
        except Exception as e:
            advice["note"] = f"生成失败: {type(e).__name__}: {e}"

    out = {
        "title": "打板专项", "hm": datetime.now().strftime("%H:%M:%S"), "date": today,
        "prog": round(prog, 3),
        "first_board": {"n": len(rows), "ok_n": len(ok_rows),
                        "veto_n": len(rows) - len(ok_rows),
                        "strong": sum(1 for r in rows if r["band"] == "强"),
                        "low_n": sum(1 for r in rows if r.get("pos_level") == "low"),
                        "brk_n": sum(1 for r in rows if r.get("pos_level") == "brk"),
                        "mid_n": sum(1 for r in rows if r.get("pos_level") == "mid"),
                        "high_n": sum(1 for r in rows if r.get("pos_level") == "high"),
                        "opp_a": sum(1 for r in rows if r.get("opp") == "A"),
                        "rows": rows[:80]},
        "next": {"n": len(nxt), "labels": lb,
                 "low_n": sum(1 for x in nxt if x.get("pos_level") == "low"),
                 "brk_n": sum(1 for x in nxt if x.get("pos_level") == "brk"),
                 "high_n": sum(1 for x in nxt if x.get("pos_level") == "high"),
                 "opp_a": sum(1 for x in nxt if x.get("opp") == "A"),
                 "rows": nxt[:40]},
        "watch30": {"n": len(watch),
                    "pb_n": sum(1 for w in watch if w["pb_ok"]),
                    "opp_a": sum(1 for w in watch if w.get("opp") == "A"),
                    "opp_b1": sum(1 for w in watch if w.get("opp") == "B1"),
                    "opp_b2": sum(1 for w in watch if w.get("opp") == "B2"),
                    "rows": watch[:40],
                    "note": ("近 20 个交易日的全部首板事件，跟到 T+20。"
                             "回调=5 条必要条件全过才算成立（回撤8~20% / 不吞实体 / "
                             "守实体半分位 / 不破首板低点且≥MA10 / ≤20日且首次回调）。"
                             "**波次优先**：A=第一波第一时间 / B1=第一波回调到位等第二波 / "
                             "B2=第二波启动初期；同一只票首板之前已走过一轮波段的（prior≥2），"
                             "形态再好也是接力，直接判「非介入」。")},
        "advice": advice,
        "anchors": anchors[:10],
        "anchor_stat": {"n": len(anchors),
                        "s": sum(1 for a in anchors if a.get("level") == "S"),
                        "a": sum(1 for a in anchors if a.get("level") == "A"),
                        "d": sum(1 for a in anchors if a.get("level") == "D")},
        "note": (f"成交额否决按全天预估口径（当前量能进度{prog * 100:.0f}%，"
                 "amount_yi=截至此刻 / amount_est_yi=全天预估）。"
                 "位置=60 日口径（pos_pct 是 60 日分位，pos250 仅参照），"
                 "分位高≠高位——突破创新高那天分位必然 100%，方向看涨幅。"
                 "波次=ZigZag（10cm 阈值6%/20cm 12%，只用收盘价），"
                 "prior_n≥2 即判接力不做。宽松模式：只做否决，分数仅用于排序。"),
        # 自检：落库状态与首板跟踪取数错误（监视窗口不重定向时日志看不到，只能走这里）
        # **zt_pool_n=0 而 m2.limit_up>0 是必须能看出来的**：那说明东财池这一次
        # 返回了空列表（≠ 0 家涨停），页面会显示"今日无首板"——不标出来就会误读成
        # "今天真的没有首板"，和「数据源死了」长得一模一样。
        "store": dict(_DBAN_LOG), "fbw_err": _FBW.get("err"),
        "src": {"zt_pool_n": len(zt), "fb_rows_n": len(fb_rows),
                "pos_hit": len(posm), "lv_hit": len(lvm),
                "watch_n": len(watch)},
    }
    # 供 TICK 引擎排队（辅进程读文件）：
    #   0 = 一进二候选（二板成败就在开盘半小时，必须每轮必采）
    #   1 = 首板强档   2 = 首板中/弱档
    try:
        tier = {}
        for x in nxt:
            if x.get("code"):
                tier[str(x["code"])] = 0
        for r in ok_rows:
            tier.setdefault(r["code"], 1 if r["band"] == "强" else 2)
        _atomic_write(_DABAN_PATH, {"ts": time.time(), "date": today,
                                    "hm": datetime.now().strftime("%H:%M:%S"),
                                    "codes": list(tier.keys())[:160],
                                    "tier": dict(list(tier.items())[:160])})
    except Exception as e:
        print(f"[m32] 写 daban_pool 失败: {type(e).__name__} {e}", flush=True)
    return out


_DBAN_APPEND = {"day": ""}
_DBAN_LOG = {"ts": 0.0}


def _ledger_append_once():
    """15:05 后用**独立进程**追加当日台账。

    为什么必须是独立进程：`ledger._tq_load()` 会 `_tqchan.load(prefer=...)` 重新
    initialize tqcenter。tqcenter 是模块级 dll 单例——重复 initialize 无必要，
    且 v5.9.2 前会把通道从「测试版」切成「正式版」，主服务随即丢掉 `get_pricevol`
    （模块1 指数条直接空）。这和「主服务禁止 import prod_worker」是同一条铁律
    （v5.9.3 主服务已连正式版，但独立进程追加的隔离设计保留）。
    """
    import subprocess
    today = datetime.now().strftime("%Y%m%d")
    if _DBAN_APPEND["day"] == today:
        return
    _DBAN_APPEND["day"] = today
    try:
        p = subprocess.Popen([sys.executable, "-X", "utf8", "-m", "gator_v2.ledger", "--append"],
                             cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"[m32] 台账增量追加已启动 pid={p.pid} day={today}", flush=True)
    except Exception as e:
        print(f"[m32] 台账追加启动失败: {type(e).__name__} {e}", flush=True)
        _DBAN_APPEND["day"] = ""      # 允许下一轮重试


def daban_loop():
    """打板专项线程：竞价 15s / 9:30-10:00 关键窗 30s / 其余 60s。

    9:30-10:00 是"一进二"的判定窗口，两个硬时点（9:45 / 10:00）都在里面，
    所以这一段刷新最密；10:00 之后情形已定，退回 60s 只做数据刷新。
    """
    while True:
        try:
            hm = datetime.now().hour * 60 + datetime.now().minute
            d = _daban_build()
            with LOCK:
                STATE["modules"]["m32"] = d
            STATE["ts"] = datetime.now().strftime("%H:%M:%S")
            # 15:05~16:00 之间把当天台账并进 zt_ledger.jsonl（断板锚的原料）
            if 905 <= hm <= 960:
                _ledger_append_once()
            # 落库：5 分钟一次（PK 是 day+code，重复写是覆盖，不会膨胀）
            if STORE and time.time() - _DBAN_LOG["ts"] > 300:
                _DBAN_LOG["ts"] = time.time()
                try:
                    res = STORE.log_daban(d["date"], d) or {}
                    _DBAN_LOG.update({"ok": True, "at": datetime.now().strftime("%H:%M:%S"),
                                      "n": _DBAN_LOG.get("n", 0) + 1, "res": res,
                                      "err": "; ".join((res.get("err") or [])[:2])})
                except Exception as e:
                    _DBAN_LOG.update({"ok": False, "at": datetime.now().strftime("%H:%M:%S"),
                                      "err": f"{type(e).__name__}: {e}"})
                    print(f"[m32] 落库失败: {type(e).__name__} {e}", flush=True)
            if 555 <= hm < 570:
                time.sleep(15)
            elif 570 <= hm <= 600:
                time.sleep(30)
            else:
                time.sleep(60)
        except Exception as e:
            print(f"[m32] 异常: {e}", flush=True)
            time.sleep(30)


def m27_loop():
    """每5min：主线引擎评分 → STATE["modules"]["m27"]；收盘后写 hero_engine.json 每日快照。"""
    from datetime import date
    while True:
        try:
            r = _hero_engine()
            if r:
                # 主线集群同样由涨停池聚合而来，盘前拿到的是上一交易日的池子。
                # 优先沿用 m2 已判定的 data_day / pool_stale——同一份数据源在
                # 温度卡上标了日期、在主线引擎上没标，等于白标。
                # 但有启动竞态：m27 可能在 m2 首轮之前就算完（m2 要等 57 页宽度扫描）。
                # 此时不能直接取 _dstr() 当「今天」，自己按 TQ 日K最后一根兜一层。
                with LOCK:
                    _m2s = STATE.get("modules", {}).get("m2") or {}
                if _m2s.get("pool_stale") is not None:
                    r["pool_stale"] = bool(_m2s.get("pool_stale"))
                    r["data_day"] = _m2s.get("data_day") or _dstr()
                else:
                    _bar = (AUX.get("999999.SH") or {}).get("bar_day")
                    if _bar and _bar != _dstr():
                        r["pool_stale"], r["data_day"] = True, _bar
                    else:
                        r["pool_stale"], r["data_day"] = False, _dstr()
                # R9：行业名输出前展开全名；体检摘要补「中性」计数（已检-高危-留意-健康）
                r = HYN.fix_tree(r)
                _rk = r.get("risk")
                if isinstance(_rk, dict):
                    _okn = int(_rk.get("ok_n") or 0)
                    _none = max(0, _okn - int(_rk.get("high_n") or 0)
                                - int(_rk.get("mid_n") or 0) - int(_rk.get("good_n") or 0))
                    _rk["none_n"] = _none
                    _rk["unchecked_n"] = max(0, int(_rk.get("n") or 0) - _okn)
                with LOCK:
                    STATE["modules"]["m27"] = r
                # m28：选出来的票立即进跟踪清单（入选即跟踪，不等收盘）
                try:
                    if r.get("scan"):
                        _track_sync(r["scan"])
                    elif r.get("board_list"):
                        # prod_snapshot 过期（辅进程未跑）时 _sector_scan 为空，
                        # 但首板集群的「次日打板清单」仍是当日真实产出 → 直接同步进候选池，
                        # 否则 m28 会一直停在上一批旧票，页面把旧票当今日机会池。
                        # 只传扫描产出字段；close/pct/pos60/vs_ma5/vr 由 _track_sync 用
                        # 实时报价 + 本地通达信 .day 真算（不再硬编码 None）
                        _track_sync({"today": [], "zt": [], "next": [
                            {"code": x.get("code"), "name": x.get("name"),
                             "hy": HYN.display(x.get("hy")),
                             "tag": "次日买", "score": x.get("total"),
                             "buy": x.get("play_note"),
                             "amt_yi": x.get("amt_yi")}
                            for x in (r.get("board_list") or []) if x.get("code")]})
                except Exception as e:
                    print(f"[m28] 同步失败: {e}", flush=True)
                ds = date.today().strftime("%Y%m%d")
                now = datetime.now()
                if 15 <= now.hour < 23:   # 收盘后固化当日快照
                    arch = {}
                    try:
                        arch = json.loads(_HERO_PATH.read_text(encoding="utf-8"))
                    except Exception:
                        pass
                    if ds not in arch:
                        arch[ds] = {"ts": time.time(),
                                    "lines": [{"theme": x["theme"], "level": x["level"],
                                               "score": x["score"]} for x in r["lines"]],
                                    "clusters": [{"hy": c["hy"], "fb_n": c["fb_n"],
                                                  "strength": c["strength"], "tag": c["tag"]}
                                                 for c in (r.get("clusters") or [])],
                                    "cats": [{"cat": c["cat"], "fb_n": c["fb_n"],
                                              "lb_n": c["lb_n"], "consensus": c["consensus"],
                                              "width": c["width"], "subs": c["subs"]}
                                             for c in (r.get("cats") or [])]}
                        _HERO_PATH.parent.mkdir(exist_ok=True)
                        tmp = _HERO_PATH.with_suffix(".tmp")
                        tmp.write_text(json.dumps(arch, ensure_ascii=False, indent=1), encoding="utf-8")
                        tmp.replace(_HERO_PATH)
                        print(f"[hero] {ds} 主线快照已存档", flush=True)
        except Exception as e:
            print(f"[m27] {e}", flush=True)
        # 集群尚未就绪（涨停池未进内存，常见于刚启动/盘初）→ 缩短重试间隔
        _cs = ((STATE.get("modules", {}) or {}).get("m27") or {}).get("cluster_stat") or {}
        time.sleep(120 if _cs.get("zt_n") else 20)


# ============ 恐贪指数精简版（本地TQ自算口径，不对齐官方） ============
_FG_STATE = {}
_FG_PANEL = r"E:\恐贪指数设计\data\panel_full.pkl"


def _fg_full_panel():
    """检查本地全A面板可用性 → (panel dict or None, 最后日期, 数据年龄秒)。"""
    try:
        import os
        if not os.path.exists(_FG_PANEL):
            return None, None, None
        mtime = time.time() - os.path.getmtime(_FG_PANEL)
        import pandas as _pd
        panel = _pd.read_pickle(_FG_PANEL)
        cl = panel.get("close")
        if cl is None or cl.empty:
            return None, None, mtime
        return panel, cl.index[-1].strftime("%Y%m%d"), mtime
    except Exception:
        return None, None, None


def _fg_calc():
    """恐贪指数（本地TQ自算，复用恐贪工程 official 五因子权重结构，不对接官方接口）：
    f5 股债差（0.396）+ f4 期指基差（0.357，if_panel 本地缓存）+ f7 量能偏离（0.039）。
    缺失因子（f3创新高需全A面板/f1波动率无源）按 score_official 的 avail_w 自动归一。
    官方口径量能权重仅3%——首版给量能50%导致单日放量误回中性（2026-10-23 官方8 vs 自算42.6
    的偏差根因），已改为官方权重结构。"""
    if not TQ_OK:
        return None
    md = _tq_call(tq.get_market_data, field_list=["Close", "Amount"],
                  stock_list=["999999.SH", "399106.SZ", "000300.SH", "000012.SH"],
                  count=1600, period="1d", dividend_type="none") or {}
    close, amount = md.get("Close"), md.get("Amount")
    if close is None or close.empty or amount is None:
        return None
    if "000012.SH" not in close.columns:
        return {"error": "国债指数000012.SH无数据"}
    if r"E:\恐贪指数设计" not in sys.path:
        sys.path.insert(0, r"E:\恐贪指数设计")
    from feargreed import factors as F, score as FGSCORE
    amt = (amount["999999.SH"].astype(float) + amount["399106.SZ"].astype(float)) / 1e4
    f7 = amt / amt.rolling(20).mean()
    stk = close["000300.SH"].astype(float) if "000300.SH" in close.columns \
        else close["999999.SH"].astype(float)
    bond = close["000012.SH"].astype(float)
    f5 = (stk.pct_change(20) - bond.pct_change(20)) * 100

    # —— 完整版优先：本地全A面板就绪 → 五因子（f1-f7）+ 宽度融合 ——
    panel, panel_last, panel_age = _fg_full_panel()
    if panel is not None:
        try:
            import pandas as pd
            from feargreed import pipeline as FGP
            ifp = pd.read_pickle(r"E:\恐贪指数设计\data\if_panel.pkl")
            global_raw = FGP.build_global_factors(panel, if_panel=ifp, verbose=False)
            res = FGP.run_market(panel, global_raw=global_raw, alpha=0.7, verbose=False)
            # 主分数 = raw official（官方权重加权分位，未校准）。
            # 弃用 official_cal 做主分数：校准 s=1.407 绕50拉伸在低位连续破0
            # （10-16~10-23 连续 clip 0），而 raw 5.8/7.3 与官方 2/8 量级吻合（2026-10-23 用户抓出）。
            score = float(res["official"].iloc[-1])
            calv = float(res["official_cal"].iloc[-1])
            blendv = float(res["blend"].iloc[-1]) if len(res["blend"]) else None
            bread = float(res["breadth"].iloc[-1]) if len(res["breadth"]) else None
            fxs = {}
            for cname in res["raw"].columns:
                try:
                    spec = FGSCORE.official_spec()
                    s_ = res["raw"][cname].astype(float) * spec[cname]["dir"]
                    p_ = F.rolling_percentile(s_, window=spec[cname]["window"])
                    if not pd.isna(p_.iloc[-1]):
                        fxs[cname] = round(float(p_.iloc[-1]), 1)
                except Exception:
                    pass
            stale = panel_last != datetime.now().strftime("%Y%m%d")
            level = ("极度恐惧" if score < 20 else "恐惧" if score < 40 else
                     "中性" if score < 60 else "贪婪" if score < 80 else "极度贪婪")
            return {"score": round(score, 1), "raw": round(score, 1), "cal": round(calv, 1),
                    "level": level,
                    "mode": "full", "blend": round(blendv, 1) if blendv else None,
                    "breadth": round(bread, 1) if bread is not None else None,
                    "factors": fxs,
                    "panel_last": panel_last, "panel_stale": stale,
                    "last_date": str(close.index[-1])[:10], "ts": time.time(),
                    "note": f"官方五因子加权分位·未校准（拉伸校准低位破0仅作参考）"
                            f"· 宽度{'%.0f' % bread if bread is not None else '--'}"
                            f"· 面板截至{panel_last}"
                            + ("（当日待更新）" if stale else "（已含今日）")}
        except Exception as e:
            print(f"[fg] 完整版失败，降级三因子: {e}", flush=True)

    # —— 降级版：三因子（f5+f4+f7，官方权重结构，缺 f3/f1 按可用权重归一） ——
    import pandas as pd
    raw = pd.DataFrame({"f5_stock_bond": f5, "f7_amount_dev": f7})
    # f4 基差：本地 if_panel（次月滚动 + 年化升贴水10日均）
    f4_ok = False
    try:
        ifp = pd.read_pickle(r"E:\恐贪指数设计\data\if_panel.pkl")
        fut, _left, _picks = F.roll_next_month_future(ifp)
        if len(fut.dropna()) > 300:
            raw["f4_basis"] = F.futures_basis_annualized(fut, stk)
            f4_ok = True
    except Exception as e:
        print(f"[fg] f4跳过: {e}", flush=True)
    sc, _detail = FGSCORE.score_official(raw)
    cal = FGSCORE.apply_calibration(sc)          # 校准仅作参考（低位破0失真）
    score = float(sc.iloc[-1])                   # 主分数 = raw 加权分位
    calv = float(cal.iloc[-1]) if hasattr(cal, "iloc") else float(cal)
    if pd.isna(score):
        return {"error": "历史样本不足（分位NaN）"}
    level = ("极度恐惧" if score < 20 else "恐惧" if score < 40 else
             "中性" if score < 60 else "贪婪" if score < 80 else "极度贪婪")
    # 因子分位明细（可用项）
    fxs = {}
    try:
        from feargreed.factors import rolling_percentile as _rp
        spec = FGSCORE.official_spec()
        for cname in raw.columns:
            s_ = raw[cname].astype(float) * spec[cname]["dir"]
            p_ = _rp(s_, window=spec[cname]["window"])
            if not pd.isna(p_.iloc[-1]):
                fxs[cname] = round(float(p_.iloc[-1]), 1)
    except Exception:
        pass
    return {"score": round(score, 1), "raw": round(score, 1), "cal": round(calv, 1),
            "level": level,
            "mode": "fallback", "factors": fxs, "f4_on": f4_ok,
            "missing": [k for k in ("f3_new_high", "f1_vol") if k not in raw.columns],
            "last_date": str(close.index[-1])[:10], "ts": time.time(),
            "note": "三因子降级·官方权重加权分位·未校准（缺f3/f1按可用权重归一）"
                    "· 全A面板未就绪，重建后自动切完整五因子"
                    + ("" if f4_ok else " · f4基差暂缺")}


def fg_loop():
    """每10min：恐贪精简版读数（本地TQ，当日盘中额实时变动）。"""
    while True:
        try:
            r = _fg_calc()
            if r:
                with LOCK:
                    _FG_STATE.clear()
                    _FG_STATE.update(r)
                    STATE["modules"]["mfg"] = dict(_FG_STATE)
        except Exception as e:
            print(f"[fg] {e}", flush=True)
        time.sleep(600)


def _m1_cb(data_str):
    _m1_event.set()


def m1_loop():
    """推送驱动 + 2s 兜底。"""
    if TQ_OK:
        try:
            tq.subscribe_hq([c for c, _, _ in M1_INDICES], callback=_m1_cb)
        except Exception:
            pass
    while True:
        _m1_event.wait(timeout=2.0)
        _m1_event.clear()
        try:
            m1_update()
        except Exception:
            time.sleep(2)


# ================= m31 潜伏主线 =================
# 定位：人工研究写进 latent_themes.json 的分级清单（哪几只、几线、什么催化、什么条件失效），
# 系统负责**从竞价开始实时验证**：分级涨幅/涨停/放量/炸板、关联板块指数、龙头状态，
# 再由 latent.theme_state 判定「潜伏 → 启动 → 发酵 → 回踩 → 退潮」走到哪一步。
# 边界：只做状态描述与观察点提示，**不给买卖建议**（研究结论由人维护，系统只回答「兑现没有」）。
_LATENT_PATH = ROOT / "gator_v2" / "data" / "latent_themes.json"
_LATENT = {"cfg": None, "ts": 0.0, "sec": {}, "sec_ts": 0.0}


def _latent_cfg(ttl=120):
    """读潜伏主线配置（120s 缓存，改完 json 两分钟内自动生效，不用重启）。"""
    now = time.time()
    if _LATENT["cfg"] and now - _LATENT["ts"] < ttl:
        return _LATENT["cfg"]
    try:
        cfg = json.loads(_LATENT_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[m31] 读 latent_themes.json 失败: {type(e).__name__} {e}", flush=True)
        return _LATENT["cfg"] or {"themes": []}
    _LATENT["cfg"], _LATENT["ts"] = cfg, now
    return cfg


def _latent_sector_pct(names):
    """关联板块指数涨幅 + 成交额环比（TQ 板块日K）。

    板块名 → 代码走 sector_map.json（587 个，含概念板块：车联网 880552 / 智能交通 880580
    / 无人驾驶 880944 / ETC概念 880713）。先精确匹配，再退回「名字包含」模糊匹配。
    拉不到的板块不编数字，直接不出现在结果里（降级不缺席，由前端标注）。
    """
    if not TQ_OK or not names:
        return {}
    now = time.time()
    # 55s：盘中循环是 60s，TTL 不能比它长。原来 120s 会让板块涨幅/量能
    # 每两分钟才动一次，和旁边的个股明细（每 60s 刷新）对不上，看着像卡死。
    if _LATENT["sec"] and now - _LATENT["sec_ts"] < 55:
        cached = _LATENT["sec"]
        if all(n in cached for n in names):
            return cached
    try:
        smap = json.loads((ROOT / "gator_v2" / "data" / "sector_map.json")
                          .read_text(encoding="utf-8")).get("map") or {}
    except Exception:
        smap = {}
    want = {}
    for n in names:
        if n in smap:
            want[n] = smap[n]
        else:
            hit = [(k, v) for k, v in smap.items() if n in k or k in n]
            if hit:
                want[n] = hit[0][1]
    if not want:
        return {}
    try:
        md = _tq_call(tq.get_market_data, field_list=["Close", "Amount"],
                      stock_list=list(want.values()), count=2, period="1d",
                      dividend_type="none") or {}
    except Exception as e:
        _tx_fail(e)
        return _LATENT["sec"] or {}
    close, amt = md.get("Close"), md.get("Amount")
    _today = datetime.now().date()

    def _fresh(series):
        """末根 bar 是否就是今天。板块日K在开盘后几分钟内常常还只有昨日那根，
        此时 am[-1] 是昨天、am[-2] 是前天 → 环比算出来 0.8 倍「看着很正常」，
        涨幅也是昨天的涨幅。不发 stale 标记的话，这种陈旧数据和实时数据无法区分。"""
        try:
            idx = series.index[-1]
            d = idx.date() if hasattr(idx, "date") else None
            return d is None or d == _today
        except Exception:
            return True

    out = dict(_LATENT["sec"] or {})
    for n, code in want.items():
        try:
            _s = close[code]
            cl = [float(v) for v in _s.dropna().values]
        except Exception:
            continue
        if len(cl) < 2 or not cl[-2]:
            continue
        if not _fresh(_s):
            out[n] = {"pct": None, "amt_ratio": None, "code": code, "stale": True}
            continue
        amt_ratio = None
        try:
            am = [float(v) for v in amt[code].dropna().values]
            if len(am) >= 2 and am[-2]:
                # 量能环比必须按盘中进度折算：今日本来就只有 1 分钟成交（实测开盘 1 分钟
                # 占比 0.04），不折算会显示成「0.04 倍极度缩量」，与真实放量方向完全相反。
                amt_ratio = round((am[-1] / am[-2]) / max(_prog_frac(), 0.05), 2)
        except Exception:
            pass
        out[n] = {"pct": round((cl[-1] / cl[-2] - 1) * 100, 2),
                  "amt_ratio": amt_ratio, "code": code}
    _LATENT["sec"], _LATENT["sec_ts"] = out, now
    return out


def _latent_rows(codes):
    """一批标的的实时行情（TQ 主源，腾讯只补 TQ 缺的）。含 gap / 日内高低幅。"""
    rows, tx_map = {}, {}
    for c in codes:
        t = _tx_code(c)
        if t:
            tx_map[t] = c
    # days 必须 ≥6：_tq_rich 算量比要 vol[-6:-1] 作基准，days=2 时 len(vol)<3 → 量比恒 None
    # → 全级「放量家数」永远 0，状态机的启动门（均涨≥2 且放量≥1）直接失效（踩过）。
    q = _tq_rich(codes) or {}
    miss = [c for c in codes if not (q.get(c) or {}).get("pct")]
    snap = _tencent_rich([t for t, c in tx_map.items() if c in miss]) if miss else {}
    for c in codes:
        d = dict(q.get(c) or {})
        t = _tx_code(c)
        if not d.get("pct") and t:
            f = snap.get(t) or {}
            if f:
                d = {"price": f.get("price"), "pct": f.get("pct"),
                     "open": f.get("open"), "high": f.get("high"), "low": f.get("low"),
                     "vr": f.get("vr"), "amount_yi": f.get("amount_yi"),
                     "last_close": round(f["price"] / (1 + f["pct"] / 100), 2)
                     if f.get("price") and f.get("pct") is not None else None}
        if not d.get("pct"):
            continue
        lc = d.get("last_close")
        # gap：竞价/开盘用「今开 vs 昨收」；9:25 前没有开盘价，用最新价近似（并标竞价格）
        base = d.get("open") if (d.get("open") or 0) > 0 else d.get("price")
        d["gap"] = round((base / lc - 1) * 100, 2) if (base and lc) else None
        d["high_pct"] = round((d["high"] / lc - 1) * 100, 2) if (d.get("high") and lc) else None
        d["low_pct"] = round((d["low"] / lc - 1) * 100, 2) if (d.get("low") and lc) else None
        d["code"] = c
        rows[c] = d
    return rows


def latent_loop():
    """潜伏主线跟踪：竞价期 15s / 盘中 60s / 其余 300s。"""
    from gator_v2 import latent as LT
    while True:
        hm = datetime.now().hour * 60 + datetime.now().minute
        try:
            cfg = _latent_cfg()
            out = []
            for th in (cfg.get("themes") or []):
                tiers = th.get("tiers") or []
                codes = [str(s.get("code")) for t in tiers for s in (t.get("stocks") or [])
                         if s.get("code")]
                if not codes:
                    continue
                rows = _latent_rows(list(dict.fromkeys(codes)))
                stats, by_code, tiers_out = {}, {}, []
                for t in tiers:
                    lv = int(t.get("level") or 1)
                    trs = []
                    for s in (t.get("stocks") or []):
                        c = str(s.get("code"))
                        r = rows.get(c)
                        if not r:
                            continue
                        r = dict(r)
                        r["name"] = s.get("name")          # TQ 日K不带名字，用配置里的
                        r["role"] = s.get("role")
                        trs.append(r)
                        by_code[c] = r
                    trs.sort(key=lambda x: -(x.get("pct") or -99))
                    stats[lv] = LT.tier_stat(trs)
                    tiers_out.append({"level": lv, "label": t.get("label"),
                                      "note": t.get("note"), "stat": stats[lv],
                                      "stocks": [{k: r.get(k) for k in
                                                  ("code", "name", "role", "price", "pct",
                                                   "gap", "high_pct", "vr", "amount_yi")}
                                                 for r in trs]})
                secs = _latent_sector_pct(th.get("sectors") or [])
                sec_pct = {k: v.get("pct") for k, v in secs.items()
                           if v.get("pct") is not None}
                st = LT.theme_state(stats, sec_pct, th.get("leader"), by_code,
                                    hm=datetime.now().hour * 60 + datetime.now().minute)
                out.append({
                    "id": th.get("id"), "name": th.get("name"), "short": th.get("short"),
                    "stage": th.get("stage"), "thesis": th.get("thesis"),
                    "catalysts": th.get("catalysts") or [], "risks": th.get("risks") or [],
                    "trigger": th.get("trigger"), "invalidate": th.get("invalidate"),
                    "leader": th.get("leader"),
                    "sectors": [{"name": k, **v} for k, v in secs.items()],
                    "tiers": tiers_out, "state": st,
                    "watch": LT.watch_points(stats, st, sec_pct),
                    "n_stock": len(rows),
                })
            with LOCK:
                STATE["modules"]["m31"] = {
                    "title": "潜伏主线", "hm": datetime.now().strftime("%H:%M:%S"),
                    "n": len(out), "themes": out, "updated": cfg.get("updated"),
                    "note": "研究清单由人维护（latent_themes.json）；系统只做实时验证与阶段判定，不构成买卖建议",
                }
                STATE["sources"]["m31"] = "tq"
        except Exception as e:
            print(f"[m31] {type(e).__name__}: {e}", flush=True)
        time.sleep(15 if 555 <= hm <= 570 else (60 if 555 <= hm <= 900 else 300))


# ================= m3 盘中异动识别 + 预警流 =================
# 判据全在 alert.py（纯计算、可单测）；这里只做取数 → 差分 → 冷却 → 落库 → 分发。
#
# 数据源分工（实测见 docs/异动识别_预警版面_专家小组方案_v1.md §3）：
#   新浪全市场 5576 只 / 56 页，8 线程并发 1.6~6.4s → 主源（两轮快照差分出速度）
#   东财盘口异动 pagesize=500 → 28ms          → 独立第二源（事件级，用于印证与补漏）
#
# 为什么不全市场做 TICK：5180 只 × 8.2ms ≈ 42.5 秒/轮，物理上做不到 3s 级。
# 逐笔只给池子（P0~P5），全市场只能快照差分。这条是算术结论，不是设计偏好。

_AL_WEB = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "Market_Center.getHQNodeData")
_AL_EM = "https://push2ex.eastmoney.com/getAllStockChanges"
_AL_UT = "7eea3edcaed734bea9cbfc24409ed989"
# 只采信语义高可信的类型：4 封涨停板 / 8 封跌停板 / 16 打开涨停 / 32 打开跌停 / 8201 火箭发射。
# 其余 type 的语义是按样本涨跌方向**逆推**的（无权威文档），只当标签，不参与任何判定。
_AL_EM_TYPES = "4,8,16,32,8201"
_AL_PAGES = 58
_AL_EM_PS = 500

_AL_SESS = {"s": None}


def _al_session():
    """扫描专用 Session（独立连接池）。

    不复用 `_http()`：那个 Session 被十几个循环共用，56 页并发会把它的连接池打满，
    连带影响 m1/m2 的取数。**独立池 + pool_maxsize=16** 是这里唯一要保证的事。
    仍然 `trust_env=False`（系统代理会挡掉全部外网源，踩过）。
    """
    if _AL_SESS["s"] is None:
        import requests
        from requests.adapters import HTTPAdapter
        s = requests.Session()
        s.trust_env = False
        s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                          "Referer": "https://finance.sina.com.cn"})
        ad = HTTPAdapter(pool_connections=4, pool_maxsize=16, max_retries=1)
        s.mount("https://", ad)
        s.mount("http://", ad)
        _AL_SESS["s"] = s
    return _AL_SESS["s"]


_SWEEP = {"snap": {}, "seal": {}, "ts": 0.0, "ok": False, "err": None,
          "ms": 0, "n": 0, "fail": 0, "pages": 0}
_AL_FLOW_MAX = 400
_AL = {"seq": 0, "flow": [], "dedup": AL.Dedup(), "day": None,
       "stat": {}, "n": 0,
       "em": {"ok": False, "ts": 0.0, "n": 0, "tc": {}, "err": None, "ms": 0},
       "xver": {"both": 0, "self": 0, "em": 0},
       # 板块预警本轮结果（V4.2 S4）：n=条数、kinds=分项、err=取数失败原因。
       # 页面上必须显示，否则「板块预警挂了」和「今天板块没动」长得一模一样。
       "sec": {"n": 0, "kinds": {}, "err": None, "ts": 0.0},
       "warn": None}


def _al_page(p, num=100):
    """取新浪一页。**返回 None 表示失败，[] 表示真的没有**——两者必须分开：
    混在一起就会出现「源挂了」和「今天没异动」长得一模一样（本项目的老纪律）。"""
    try:
        r = _al_session().get(_AL_WEB, params={
            "page": p, "num": num, "sort": "changepercent", "asc": 0,
            "node": "hs_a", "symbol": "", "_s_r_a": "init"}, timeout=15)
        if r.status_code != 200:
            return None
        return r.json() or []
    except Exception:
        return None


def _sweep_all():
    """全市场快照（56 页 × 100，8 线程）。返回 (rows, fail_n, pages)。

    失败策略：**任一页失败就记 fail，fail>3 时调用方整轮弃用**。
    为什么不「用能拿到的部分算」：两轮快照的票集合不一致时，
    差分出来的「速度」会在缺失的票上直接消失，而缺失是随机的——
    结果是异动时有时无，且完全无法复现。
    """
    from concurrent.futures import ThreadPoolExecutor
    t0 = time.time()
    pages = list(range(1, _AL_PAGES + 1))
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(_al_page, pages))
    rows, fail, used = [], 0, 0
    for it in res:
        if it is None:
            fail += 1
            continue
        if not it:
            continue          # 空页 = 到底了（page=57 起为 0），正常
        used += 1
        rows.extend(it)
    _SWEEP["ms"] = round((time.time() - t0) * 1000)
    _SWEEP["pages"] = used
    return rows, fail, used


def _al_em_events(sec=90):
    """东财盘口异动事件（一次请求拿 5 类，pagesize=500 → 实测 28ms）。

    只保留最近 `sec` 秒的事件（按 tm=HHMMSS 与当前时刻比较，跨分钟按秒数取差）。
    返回 ({code: row}, tc_dict, err)
    """
    hm = datetime.now().hour * 3600 + datetime.now().minute * 60 + datetime.now().second
    url = f"{_AL_EM}?type={_AL_EM_TYPES}&pageindex=0&pagesize={_AL_EM_PS}&ut={_AL_UT}&dpt=wzchanges"
    t0 = time.time()
    try:
        r = _http().get(url, headers={"Referer": "https://quote.eastmoney.com/"}, timeout=12)
        j = r.json()
    except Exception as e:
        _AL["em"].update({"ok": False, "err": f"{type(e).__name__}: {e}",
                          "ms": round((time.time() - t0) * 1000)})
        return {}, {}, _AL["em"]["err"]
    d = (j.get("data") or {})
    tc = {"tc": d.get("tc")}
    out = {}
    for e in (d.get("allstock") or []):
        try:
            t = int(e.get("tm") or 0)
        except (TypeError, ValueError):
            continue
        tsec = (t // 10000) * 3600 + ((t // 100) % 100) * 60 + (t % 100)
        if hm - tsec > sec or hm < tsec:      # 窗外 / 未来时间（不跨零点处理，A股不开盘跨零点）
            continue
        c = str(e.get("c") or "")
        if not c:
            continue
        out[c] = {"code": c, "name": (e.get("n") or "").strip(),
                  "kind": str(e.get("t")), "tm": t, "info": e.get("i")}
    _AL["em"].update({"ok": True, "ts": time.time(), "n": len(out),
                      "tc": tc, "err": None, "ms": round((time.time() - t0) * 1000)})
    return out, tc, None


_ALW = {"items": None, "ts": 0.0}
_ALW_F = ROOT / "gator_v2" / "data" / "alert_watch.json"
_ALW_LOCK = threading.Lock()


def _al_watch(force=False):
    """异动关注池（手工加的票），与 watchlist / 持仓取**并集**进 P1。

    为什么不直接往 watch_config.json 的 watchlist 里写：
      · watchlist 的语义是「我要一直盯着这几只」——盯盘页首屏就是它，写进去会让
        盯盘页莫名其妙多出几只票，而且那页的顺序是人工排的，被打乱就找不到了；
      · 异动关注池的语义是「今天这几只动了我就要被叫醒」，随加随删、当天有效。
      两者清理节奏完全不同，所以用独立文件，合成 P1 时才并起来。
    """
    now = time.time()
    if not force and _ALW["items"] is not None and now - _ALW["ts"] < 10:
        return _ALW["items"]
    items = []
    try:
        if _ALW_F.exists():
            d = json.loads(_ALW_F.read_text(encoding="utf-8"))
            rows = d.get("items") if isinstance(d, dict) else d
            for r in (rows or []):
                if isinstance(r, dict) and str(r.get("code") or "").strip():
                    items.append({"code": str(r["code"]).strip()[:6],
                                  "name": (r.get("name") or "").strip(),
                                  "note": (r.get("note") or "").strip(),
                                  "ts": r.get("ts") or 0})
    except Exception as e:
        print(f"[m3] 关注池读取失败: {type(e).__name__}: {e}", flush=True)
        items = _ALW["items"] or []
    _ALW.update({"items": items, "ts": now})
    return items


def _al_watch_save(items):
    """写入关注池（tmp + os.replace 带重试，与 cap_base 同一套写法）。"""
    with _ALW_LOCK:
        try:
            _ALW_F.parent.mkdir(parents=True, exist_ok=True)
            tmp = _ALW_F.with_suffix(".tmp")
            tmp.write_text(json.dumps({"items": items, "ts": time.time()},
                                      ensure_ascii=False, indent=1), encoding="utf-8")
            for _ in range(3):
                try:
                    os.replace(tmp, _ALW_F)
                    break
                except OSError:
                    time.sleep(0.15)
        except Exception as e:
            print(f"[m3] 关注池落盘失败: {type(e).__name__}: {e}", flush=True)
            return False
    _ALW.update({"items": items, "ts": time.time()})
    return True


def _al_ctx():
    """分级上下文：自选 / 持仓 / 候选池 / 涨停池。

    这四类就是「与你有没有关系」的全部来源。**不在其中 = P3**，
    只进流不吵人——否则一天上千条，第二天一定会关掉声音。
    """
    def six(v):
        s = str(v or "").strip().lower()
        for pre in ("sh", "sz", "bj"):
            if s.startswith(pre):
                return s[2:]
        return s.split(".")[0]

    watch = {six(x) for x in (CFG.get("watchlist") or []) if x}
    # 异动关注池并入 watch（同属 P1「紧急」），来源另记在 src 里供页面区分
    manual = {six(r.get("code")) for r in (_al_watch() or []) if r.get("code")}
    src = {}
    for c in watch:
        src[c] = "watch"
    for c in manual:
        src[c] = "manual" if c not in watch else "watch+manual"
    watch |= manual
    pos = set()
    try:
        pos = {six(r.get("code")) for r in (STORE.pos_list() or []) if r.get("code")}
    except Exception:
        pass
    track = set()
    try:
        with LOCK:
            # m28 输出的字段名是 items（不是 live）——live 只存在于 diag 计数里。
            # 早先按 "live" 取，候选池恒为空、P2 少一整条来源，而界面上毫无异常。
            live = (STATE["modules"].get("m28") or {}).get("items") or []
        track = {six(x.get("code")) for x in live if isinstance(x, dict) and x.get("code")}
    except Exception:
        pass
    zt = set()
    try:
        zt = {six(p.get("c")) for p in (_ZT_RAW.get("pool") or []) if p.get("c")}
    except Exception:
        pass
    return {"watch": watch, "pos": pos, "track": track, "zt": zt, "src": src}


def _al_lp_map(snap):
    """每只票的涨停幅度（10/20/30/5）。封板判定必须分板块——一刀切 9.9% 会把
    创业板涨 10% 当涨停、把 20cm 票的真涨停漏掉。"""
    return {c: LED.limit_pct(c, q.get("name")) for c, q in (snap or {}).items()}


def _al_diag():
    """异动链路自检。每一项都要能回答「是源死了，还是市场真没动」。

    这是本模块最重要的一段代码——异动模块最危险的失败模式不是报错，
    而是**安静**：一个永远返回空列表的异动引擎，在界面上和「今天很平静」完全同形。
    """
    now = time.time()
    em = dict(_AL["em"])
    em["age_s"] = round(now - em["ts"]) if em.get("ts") else None
    return {
        "sweep": {"ok": _SWEEP["ok"], "n": _SWEEP["n"], "pages": _SWEEP["pages"],
                  "fail": _SWEEP["fail"], "ms": _SWEEP["ms"],
                  "age_s": round(now - _SWEEP["ts"]) if _SWEEP["ts"] else None,
                  "err": _SWEEP["err"]},
        "em": em,
        "dedup_n": _AL["dedup"].size(),
        "flow_n": len(_AL["flow"]), "seq": _AL["seq"],
        "xver": _AL["xver"], "stat": _AL["stat"],
        # 分级依据的规模。四个全 0 = 分级实际上没在起作用（不是「今天没有相关票」）
        "ctx": _AL.get("ctx") or {"watch": 0, "pos": 0, "track": 0, "zt": 0},
        # 板块预警本轮结果（S4）：页面顶部要显式给出「几条 / 为什么没有」
        "sector": dict(_AL.get("sec") or {}),
        "thresholds": {"pct": AL.SURGE_PCT, "vpm": AL.SURGE_VPM,
                       "d_amt_wan": AL.SURGE_D_AMT, "liq_wan": AL.LIQ_AMT,
                       "lowpx": AL.LOWPX, "lowpx_ticks": AL.LOWPX_TICKS,
                       "vol_x": AL.VOL_X},
        "in_session": in_trading_hours(),
    }


# 板块级异动的运行时状态（V4.2 S4）。
# hist 存 (ts, {板指代码: 涨跌幅})：板指没有 tick 级数据，窗口涨跌只能用「两个时点相减」
# 近似，所以必须自己攒历史——这是整个模块唯一新增的状态。
_SEC_RT = {"day": "", "hist": collections.deque(maxlen=80), "zt": {}, "zb": {},
           "primed": False}


def _sec_alerts():
    """板块级异动：板指急拉/急跌 + 行业集中涨停/集中炸板（供 alert_loop 每轮调用）。

    数据来源刻意**复用已有缓存，不新增外网请求**：
      · 板指涨跌幅 ← `_review_sector(ttl=60)`（TQ 128 个 881xxx 日K，本身已缓存）
      · 涨停/炸板池 ← `_EM_LAST`（m2 每 30s 刷新的「上次成功」值，已带 hybk 行业）
    窗口内「新增多少家」靠 code→首次见到时间 自己记账（`_SEC_RT["zt"/"zb"]`）。

    为什么不直接数「当前涨停家数」：那个数一天只增不减，14:00 时报「某行业涨停 8 家」
    在 10:00 就已经是 8 家了，不是异动。异动是**变化量**，不是存量。
    """
    rows = _review_sector(ttl=60)
    # 板指拿不到也**不能整轮返回空**：集中涨停/集中炸板是纯结构事件，根本不看板指。
    # 早退会把「TQ 板指日K挂了」升级成「板块预警全挂」——那是两件事。
    sec_err = None if rows else "板块行情缺失（TQ 板指日K），只出集中涨停/炸板"
    now = time.time()
    day = _dstr()
    if _SEC_RT["day"] != day:
        _SEC_RT.update({"day": day, "hist": collections.deque(maxlen=80),
                        "zt": {}, "zb": {}, "primed": False})
    hist = _SEC_RT["hist"]
    cur = {r["code"]: r.get("pct") for r in rows if r.get("code")}
    names = {r["code"]: r.get("name") for r in rows if r.get("code")}
    if cur:
        hist.append((now, cur))

    # 窗口起点：优先取「≥5 分钟前」里最近的一个点；还没攒够就用最早的点
    # （此时 dt_win 很小，sector_events 里 dt_win<60 会自己跳过板指判定）。
    prev, prev_ts = {}, 0.0
    for _ts, _m in hist:
        if now - _ts >= AL.SEC_WIN_S - 30:
            prev, prev_ts = _m, _ts
            break
    if not prev and hist:
        prev, prev_ts = hist[0][1], hist[0][0]

    zt_pool = _EM_LAST.get("ZT") or []
    zb_pool = _EM_LAST.get("ZB") or []

    def _ind_of(p):
        return BD.norm_hybk(p.get("hybk")) or ""

    # 首次见到时间（跨轮保留，跨日重置）
    #
    # **首轮必须「预热」**：服务刚启动（尤其是下午重启）时池子里已经有几十家涨停，
    # 若把它们全记成「本轮新增」，第一条告警就是「汽车零部 5 分钟新增涨停 8 家」——
    # 那是几小时前发生的事，纯噪音，还会一次吃光该板块的冷却名额，
    # 真正的新增反而报不出来。所以首轮统一记成「窗口之前」，本轮不出结构类判定。
    priming = not _SEC_RT["primed"]
    seed_ts = (now - AL.SEC_WIN_S - 1) if priming else now
    for kind, pool in (("zt", zt_pool), ("zb", zb_pool)):
        seen = _SEC_RT[kind]
        for p in pool:
            c = str(p.get("c") or p.get("code") or "")
            if c and c not in seen:
                seen[c] = seed_ts
    if priming and (zt_pool or zb_pool):
        _SEC_RT["primed"] = True
        print(f"[m3] 板块预警预热完成：涨停{len(zt_pool)}家 / 炸板{len(zb_pool)}家", flush=True)
    # 窗口内新增（按行业聚合）
    cut = now - AL.SEC_WIN_S
    zt_new, zb_new, ind_zt_n = {}, {}, {}
    for p in zt_pool:
        ind = _ind_of(p)
        if not ind:
            continue
        c = str(p.get("c") or p.get("code") or "")
        ind_zt_n[ind] = ind_zt_n.get(ind, 0) + 1
        if _SEC_RT["zt"].get(c, 0) >= cut:
            zt_new.setdefault(ind, []).append(
                {"code": c, "name": p.get("n") or p.get("name")})
    for p in zb_pool:
        ind = _ind_of(p)
        if not ind:
            continue
        c = str(p.get("c") or p.get("code") or "")
        if _SEC_RT["zb"].get(c, 0) >= cut:
            zb_new.setdefault(ind, []).append(
                {"code": c, "name": p.get("n") or p.get("name")})

    out = AL.sector_events(cur, prev, now - prev_ts, zt_new, zb_new,
                           ind_zt_n=ind_zt_n, names=names)
    return out, sec_err


# ==================== m5/m33 ETF 监测 ====================
# 架构（v5.2 修正，2026-10-29）：**TQ 快照 = 行情主源**，新浪/东财只做交叉验证。
#
# 为什么改（实测三连拍，09:44:09 / 09:45:40 / 09:47:10）：
#   get_market_data 的「今日那根日K」盘中**不会自动刷新**——
#     510300  价格 4.115→4.108、额 8.07→9.80 亿（在客户端行情里，dll 跟着刷）
#     159915  价格 2.594 三次完全不动、额 12.486 亿三次完全不动（新浪同期 2.573→2.569）
#     588000 / 512480 同样冻结。
#   → 日K 只能当**历史基准**（近5日均额、形态），实时现价/涨幅/累计额必须走快照。
#   → 快照 = get_pricevol（批量，测试版独有，m1 核心指数一直在用，tick 级）。
# 新浪的三处用途降级为：①ETF 清单+名称（TQ 无法枚举，见 _etf_universe）每天一次；
#   ②池内 40 只 15min 一次比价/比涨幅/比成交额（V1 交叉验证）；③清单兜底。
# 折溢价只在盘前/盘后两档给真值，盘中主指标是「指数偏离」（盘中无 IOPV，已三连败证伪）。
_ETF_CFG = {"data": None, "ts": 0.0}
_ETF_Q = {"rows": {}, "ts": 0.0, "ms": None, "err": None, "n": 0,
          "src": None, "miss": []}
_ETF_PV = {"ms": None, "err": None, "keys": None, "sample": None, "n": 0, "ts": 0.0,
           "amt_src": None}      # get_pricevol 原始返回自检（字段名靠实测，不靠猜）
_ETF_UNI = {"codes": {}, "ts": 0.0, "err": None, "ms": None}   # {code: name} 落盘
_ETF_XV = {"v1": None, "ts": 0.0, "err": None, "ms": None, "n": 0,
           "rows": {}}                                    # TQ↔新浪 交叉验证（存快照供 diag）
_ETF_DAY = {"val": {}, "chg_ts": {}, "stale": set()}      # 日K今日额冻结检测
_ETF_SUB = {"batch": [], "err": None, "n": 0, "ts": 0.0, "round": 0}  # 订阅（按需轮动）
_ETF_SUB_CAP = 30          # 单批订阅上限（免费版 100 只配额，要留给 m1/tick 用）
ETF_AMT_EST_FROM = 930     # 9:30 前不给估算额：①盘前 Volume 是昨天的累计量；
                           # ②9:25~9:30 只有集合竞价那一笔，per-stock 竞价参与度差分
                           # 十倍，折算全天额会得出荒谬值（个别票能算出 30 倍爆量）。
_ETF_SUB_TTL = 20 * 60     # 一批挂 20 分钟后轮换
_ETF_EM = {"dead": False, "until": 0.0, "empty_n": 0, "last_err": None,
           "ms": None, "last_ts": 0.0}
_ETF_BASE = {"data": {}, "ts": 0.0, "err": None}   # {code: {"avg": 亿, "n": N}}
_ETF_NAV = {"data": {}, "ts": 0.0, "disk": False}  # {code: {"t1": v, "t1_day": d, "today": v, "today_day": d}}
_ETF_THROTTLE: list = []                            # 东财详情请求时间戳（滑动窗口 60s）
_ETF_SECTOR: dict = {}                              # 组index名 → 881 板指代码（首轮解析缓存）
# 宽基 → m1 指数名（指数偏离列的参照）。m1 没有的（上证50/中证500/证券）不硬配，
# 偏离列显示 — ：宁缺勿假。
_WIDE_IDX = {"510300": "沪深300", "159919": "沪深300", "159915": "创业板指",
             "588000": "科创50", "512100": "中证1000"}


def _etf_cfg(ttl=120):
    """etf_config.json → 内存缓存 120s（改配置不用重启）。"""
    now = time.time()
    if _ETF_CFG["data"] and now - _ETF_CFG["ts"] < ttl:
        return _ETF_CFG["data"]
    try:
        p = Path(__file__).resolve().parent / "data" / "etf_config.json"
        _ETF_CFG["data"] = json.loads(p.read_text("utf-8"))
        _ETF_CFG["ts"] = now
    except Exception as e:
        _ETF_Q["err"] = f"etf_config: {type(e).__name__}: {e}"
        return _ETF_CFG["data"] or {"core_wide": ETF.CORE_WIDE}
    return _ETF_CFG["data"]


def _etf_throttle():
    """东财详情类全局节流：≤ ETF.DETAIL_RPM (10) 请求/分钟。False=本轮该歇了。"""
    now = time.time()
    _ETF_THROTTLE[:] = [t for t in _ETF_THROTTLE if now - t < 60]
    if len(_ETF_THROTTLE) >= ETF.DETAIL_RPM:
        return False
    _ETF_THROTTLE.append(now)
    return True


def _etf_sec_sh(code):
    """ETF 代码 → 东财 secid 市场前缀：5/588 沪=1，15/159 深=0。"""
    return "1" if code.startswith(("5",)) else "0"


_ETF_UNI_PATH = Path(__file__).resolve().parent / "data" / "etf_universe.json"
# 净值落盘：净值是 T-1 数据、每天 20:00 后才变一次，却只有东财一个源且受 10 次/分钟
# 节流。不落盘的话每次重启都要重新预热（18 只 ≈ 2 分钟），盘前正好撞上预热窗口，
# 折溢价会有一半是空的。落盘 24h TTL，重启直接复用。
_ETF_NAV_PATH = Path(__file__).resolve().parent / "data" / "etf_nav.json"


def _etf_nav_load():
    """启动后首次用到净值时从磁盘补一次（24h TTL）。"""
    if _ETF_NAV.get("disk"):
        return
    _ETF_NAV["disk"] = True
    try:
        obj = json.loads(_ETF_NAV_PATH.read_text(encoding="utf-8"))
    except Exception:
        return
    now = time.time()
    for c, v in (obj.get("data") or {}).items():
        if isinstance(v, dict) and now - v.get("ts", 0) <= 24 * 3600:
            _ETF_NAV["data"].setdefault(c, v)


def _etf_nav_save():
    try:
        _atomic_write(_ETF_NAV_PATH, {"ts": int(time.time()),
                                      "data": _ETF_NAV["data"]})
    except Exception:
        pass


def _etf_sina_list():
    """新浪 ETF 全量清单 {code: name}（18 页×100 并发）。

    只用于**清单**：实测 num 参数被钳 100/页，全量 1715 只 ~0.8s。这个可以低频做
    （ETF 上市/清盘按天变），行情绝不走这条路。
    """
    from concurrent.futures import ThreadPoolExecutor

    def _page(pg):
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "Market_Center.getHQNodeData?page=%d&num=100&sort=amount"
               "&asc=0&node=etf_hq_fund&symbol=&_s_r_a=init" % pg)
        r = _http().get(url, headers=_EM_UA, timeout=15)
        return r.json() or []

    out = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for items in ex.map(_page, range(1, 19)):
            for it in items:
                d = ETF.norm_sina(it)
                if d["code"]:
                    out[d["code"]] = d["name"] or d["code"]
    return out


def _etf_universe(ttl=8 * 3600):
    """ETF 清单 {code: name}——**唯一的低频外部依赖**，每天刷一次并落盘。

    TQ 拿不到清单（2026-10-29 实测）：get_stock_list() 返 5580 条全是个股（5/1 开头 0 条）、
    get_sector_list() 587 个板块里没有 ETF 板块、get_stock_list_in_sector("ETF") 报
    server return none。清单是**静态数据**，不是行情——所以外部取一次、落盘、之后全用 TQ。
    """
    now = time.time()
    if _ETF_UNI["codes"] and now - _ETF_UNI["ts"] < ttl:
        return _ETF_UNI["codes"]
    if not _ETF_UNI["codes"]:            # 冷启动先读盘（重启不打外网）
        try:
            j = json.loads(_ETF_UNI_PATH.read_text("utf-8"))
            codes = j.get("codes") or {}
            if codes:
                _ETF_UNI.update({"codes": codes, "ts": float(j.get("ts") or 0)})
                if now - _ETF_UNI["ts"] < ttl:
                    return codes
        except Exception:
            pass
    t0 = time.time()
    try:
        rows = _etf_sina_list()
    except Exception as e:
        _ETF_UNI["err"] = f"universe: {type(e).__name__}: {e}"
        return _ETF_UNI["codes"]
    if len(rows) < 100:
        _ETF_UNI["err"] = f"新浪清单仅 {len(rows)} 只（源异常，沿用旧清单）"
        return _ETF_UNI["codes"]
    _ETF_UNI.update({"codes": rows, "ts": now, "err": None,
                     "ms": round((time.time() - t0) * 1000)})
    try:                                  # 落盘（原子写 + 重试在 _atomic_write 里）
        if not _atomic_write(_ETF_UNI_PATH,
                             {"ts": now, "n": len(rows), "codes": rows}):
            _ETF_UNI["err"] = "universe 落盘失败（写入被占）"
    except Exception as e:
        _ETF_UNI["err"] = f"universe 落盘失败: {type(e).__name__}: {e}"
    return rows


def _etf_sina_hq(codes):
    """新浪单请求批量快照（hq.sinajs.cn）→ {code: {now, pct, amt_yi, last}}。

    只做**交叉验证**用：池内 40 只是一个请求，比拉 18 页全量便宜两个数量级。
    amount 单位是元（实测与 TQ 万元口径换算后一致，510300 8.12 亿 vs 8.07 亿）。
    """
    if not codes:
        return {}
    lst = ",".join(("sh" if c.startswith("5") else "sz") + c for c in codes)
    r = _http().get("https://hq.sinajs.cn/list=" + lst,
                    headers={**_EM_UA, "Referer": "https://finance.sina.com.cn"},
                    timeout=10)
    out = {}
    for line in (r.text or "").splitlines():
        if '="' not in line or len(line.split("=")[0]) < 8:
            continue
        code = line.split("=")[0].strip()[-6:]
        f = line.split('="')[1].rstrip('";').split(",")
        if len(f) < 10:
            continue
        try:
            now, last = float(f[3] or 0), float(f[2] or 0)
            amt = float(f[9] or 0)
        except (TypeError, ValueError):
            continue
        if now <= 0 or last <= 0:
            continue
        out[code] = {"now": now, "last": last,
                     "pct": round((now / last - 1) * 100, 3),
                     "amt_yi": round(amt / 1e8, 3)}
    return out


def _etf_pv(codes):
    """**TQ 快照主源**：get_pricevol 一次批量取池内 ETF 的现价/昨收/累计额。

    字段名按实测容错（插件不公开 schema，_ETF_PV 会把真实 keys 和首条样例
    留在 /api/diag/etf 上——字段改名不会被静默吃掉）。
    归一逻辑在 etf.norm_pv（纯计算、可单测）。
    """
    if not TQ_OK or not codes:
        _ETF_PV["err"] = "TQ 未就绪"
        return {}
    t0 = time.time()
    try:
        pv = _tq_pv([_etf_tqcode(c) for c in codes]) or {}
    except Exception as e:
        _ETF_PV.update({"err": f"tq_pv: {type(e).__name__}: {e}", "ts": 0.0})
        return {}
    ms = round((time.time() - t0) * 1000)
    if not pv:
        _ETF_PV.update({"err": "tq_pv 返回空", "ms": ms, "ts": 0.0})
        return {}
    out, keys, sample, n_amt = {}, None, None, 0
    for c in codes:
        d = pv.get(_etf_tqcode(c))
        r = ETF.norm_pv(d)
        if r is None:
            continue
        if keys is None and isinstance(d, dict):
            keys = sorted(d.keys())
            sample = {k: d[k] for k in list(d)[:8]}
        if r["amt_yi"] is not None:
            n_amt += 1
        out[c] = r
    _ETF_PV.update({"ms": ms, "err": None if out else "tq_pv 无有效行",
                    "keys": keys, "sample": sample, "n": len(out),
                    "ts": time.time() if out else 0.0,
                    "amt_src": "pv_est" if n_amt else None,
                    "miss": [c for c in codes if c not in out]})
    return out


def _etf_amt_day(codes):
    """今日累计成交额（亿元）——取日K今日根，**带冻结检测**。

    为什么需要冻结检测：日K今日根盘中不保证刷新（未订阅标的三时点完全不动）。
    判定法：盘中同一只票的今日额连续 3 分钟一模一样 = 这根不刷了，标记 stale，
    该票退回「量×价」估算额——不拿一根冻结的数字冒充实时累计额。

    只取 index 最后一行且日期必须是今天：盘前/停牌拿到的是昨天那根，
    那就是把「昨天全天额」当「今天累计额」，量比会直接翻几倍。
    """
    if not TQ_OK or not codes:
        return {}
    try:
        md = _tq_call(tq.get_market_data, field_list=["Amount"],
                      stock_list=[_etf_tqcode(c) for c in codes], count=2,
                      period="1d", dividend_type="none") or {}
    except Exception as e:
        _ETF_PV["err"] = f"tq_amt: {type(e).__name__}: {e}"
        return {}
    am = md.get("Amount")
    if am is None or not len(getattr(am, "columns", [])):
        return {}
    today = _dstr()
    now = time.time()
    out = {}
    for c in codes:
        col = _etf_tqcode(c)
        if col not in am.columns:
            continue
        s = am[col]
        if not len(s):
            continue
        try:
            if str(s.index[-1].strftime("%Y%m%d")) != today:
                continue          # 今天那根还没出来 → 不给额（不拿昨天顶今天）
            v = float(s.iloc[-1])
        except Exception:
            continue
        if v <= 0:
            continue
        v = round(v / 1e4, 3)      # Amount 单位万元 → 亿
        prev = _ETF_DAY["val"].get(c)
        if prev is None or abs(v - prev) > 1e-6:
            _ETF_DAY["chg_ts"][c] = now
            _ETF_DAY["stale"].discard(c)
        elif now - _ETF_DAY["chg_ts"].get(c, now) > 180:
            _ETF_DAY["stale"].add(c)      # 3 分钟没变 = 冻结，别用
        _ETF_DAY["val"][c] = v
        if c not in _ETF_DAY["stale"]:
            out[c] = v
    return out


def _etf_quotes(codes):
    """ETF 行情主入口：TQ 快照（现价/昨收/量→额）+ 清单（名称）。

    返回 {code: {code, name, now, pct, amt_yi}}，与新浪 rows 同构，
    下游 wide_rows/groups_out/v1_xver 全部不用改。

    成交额两道闸门（v5.3）：
      ① **日K今日根**（订阅后刷新）是真值，优先；
      ② 拿不到才用「Volume×100×现价」估算，但 **9:25 前一律不给额**——
         盘前 `get_pricevol` 的 Volume 还是**昨天全天**的累计量（2026-11-02 08:18 实测：
         510300 显示 85.9 亿、159915 130 亿 = 上周五全天额），
         直接拿来用就是「把昨天的当今天的」，量比/异动会全错。
         竞价期(9:15~9:25)的累计量也还不完整，统一等 9:25 后再给估算。
    """
    t0 = time.time()
    pv = _etf_pv(codes)
    if not pv:
        _ETF_Q.update({"err": _ETF_PV["err"] or "TQ 无快照", "ts": 0.0})
        return _ETF_Q["rows"] or {}
    # 额：日K真值（未冻结的才算）优先，其余用快照 Volume×价 估算
    day = _etf_amt_day(list(pv))
    allow_est = ETF.hm_now() >= ETF_AMT_EST_FROM      # 9:25 前不估算（Volume 是昨天的）
    uni = _ETF_UNI["codes"]
    rows, miss, n_day, n_est = {}, [c for c in codes if c not in pv], 0, 0
    for c, q in pv.items():
        amt = day.get(c)
        if amt is not None:
            n_day += 1
        elif allow_est:
            amt, n_est = q["amt_yi"], n_est + 1
        else:
            amt = None                # 盘前：昨天全天额不是今天的累计额，宁可显示 —
        rows[c] = {"code": c, "name": uni.get(c) or c, "now": q["now"],
                   "pct": q["pct"], "amt_yi": amt}
    # TQ 快照拿不到的票（实测：跨境 ETF 513100/159941 无返回）→ 新浪补
    # 宁可标注来源也不留空：这几只是分组成员的，缺了整组会显示「无行情」。
    # 新浪的 amount 盘前同样是昨天全天（f[9]），所以盘前也置空。
    fb = {}
    if miss:
        try:
            fb = _etf_sina_hq(miss)
        except Exception as e:
            _ETF_PV["err"] = f"fallback sina: {type(e).__name__}: {e}"
        for c, q in fb.items():
            rows[c] = {"code": c, "name": uni.get(c) or c, "now": q["now"],
                       "pct": q["pct"],
                       "amt_yi": q["amt_yi"] if allow_est else None}
    _ETF_Q.update({"rows": rows, "ts": time.time(), "n": len(pv),
                   "ms": round((time.time() - t0) * 1000), "err": None,
                   "src": "tq_pv", "miss": miss, "fallback": sorted(fb),
                   "amt_src": ("day" if n_day and not n_est
                               else "pv_est" if not n_day and allow_est
                               else "mix" if allow_est else "none")})
    return rows


def _etf_xver(pool, rows_tq, force=False):
    """V1 交叉验证：TQ（主源）↔ 新浪（复核）。15min 一次，只比池内 40 只。

    静默失败禁令：新浪不可达要显式进 xver（err），不能让「复核没做」看起来像
    「复核通过」。容差 0.5% / 0.3pp / 成交额 5%。
    """
    now = time.time()
    if not pool:
        return
    if not force and _ETF_XV["ts"] and now - _ETF_XV["ts"] < 15 * 60:
        return
    t0 = time.time()
    try:
        sn = _etf_sina_hq(pool)
    except Exception as e:
        _ETF_XV.update({"ts": now, "err": f"sina_hq: {type(e).__name__}: {e}",
                        "ms": round((time.time() - t0) * 1000)})
        return
    if not sn:
        _ETF_XV.update({"ts": now, "err": "新浪 hq 返回空", "v1": None,
                        "ms": round((time.time() - t0) * 1000)})
        return
    v1 = ETF.v1_xver(rows_tq, sn)
    # 成交额只做**粗校验**：TQ get_pricevol 只给 Volume（手）不给 Amount，
    # 我们的额是「量×100×现价」估算的（下跌日用现价高估、上涨日低估），
    # 容差放宽到 15%，且不参与 ok 一票否决——否则每个下跌日都会假报警。
    bad_amt = 0
    for c in sn:
        a, b = (rows_tq.get(c) or {}).get("amt_yi"), sn[c].get("amt_yi")
        if a is not None and b and b > 0.05 and abs(a / b - 1) > 0.15:
            bad_amt += 1
    v1["bad_amt"] = bad_amt
    _ETF_XV.update({"v1": v1, "ts": now, "err": None, "n": len(sn),
                    "rows": {c: {"est": (rows_tq.get(c) or {}).get("amt_yi"),
                                 "sina": sn[c].get("amt_yi"),
                                 "now": sn[c].get("now")} for c in sn},
                    "ms": round((time.time() - t0) * 1000)})


def _etf_probe(codes):
    """同刻对拍（diag 专用）：TQ 快照与新浪**紧邻**取数，逐只列价/涨幅/额。

    为什么需要：15min 交叉验证比的是「两个不同时刻的快照」——
    趋势市里 30~60s 的时间差本身就能造出 0.3pp 的涨幅差，
    那样报警分不清「源有问题」和「取样有时差」。这里把两边压到 <100ms。
    """
    t0 = time.time()
    tq_rows = _etf_pv(codes) or {}
    t1 = time.time()
    try:
        sn = _etf_sina_hq(codes)
    except Exception as e:
        return {"err": f"sina: {type(e).__name__}: {e}", "tq_ms": round((t1 - t0) * 1000)}
    rows = []
    for c in codes:
        a, b = tq_rows.get(c), sn.get(c)
        if not a or not b:
            rows.append({"code": c, "tq": bool(a), "sina": bool(b)})
            continue
        dp = round((a["now"] / b["now"] - 1) * 100, 3) if b.get("now") else None
        dc = (round(a["pct"] - b["pct"], 3)
              if a.get("pct") is not None and b.get("pct") is not None else None)
        rows.append({"code": c, "tq": a["now"], "sina": b["now"],
                     "dp": dp, "pct_tq": a.get("pct"), "pct_sn": b.get("pct"),
                     "dc": dc, "amt_tq": a.get("amt_yi"), "amt_sn": b.get("amt_yi")})
    badp = [r for r in rows if r.get("dp") is not None and abs(r["dp"]) > 0.3]
    badc = [r for r in rows if r.get("dc") is not None and abs(r["dc"]) > 0.3]
    return {"tq_ms": round((t1 - t0) * 1000),
            "sina_ms": round((time.time() - t1) * 1000),
            "n": len([r for r in rows if "tq" in r and isinstance(r["tq"], float)]),
            "bad_price": len(badp), "bad_pct": len(badc),
            "worst": sorted([r for r in rows if r.get("dp") is not None],
                            key=lambda r: -abs(r["dp"]))[:5],
            "rows": rows}


def _etf_amt_check():
    """成交额口径自检：TQ 估算/日K真值 vs 新浪真额 的比值分布（只给 diag 看）。

    为什么需要：get_pricevol 只给 Volume，额是「手×100×现价」估算的。
    估算对不对不能靠感觉——这里给出中位比值与前 3 个样本，
    比值系统性偏离 1（比如 0.85）就说明该换算法（或改用日K真值）。
    """
    rows = _ETF_XV.get("rows") or {}
    rat = []
    for c, r in rows.items():
        e, g = r.get("est"), r.get("sina")
        if e and g and g > 0.05:
            rat.append((round(e / g, 3), c, e, g))
    if not rat:
        return {"n": 0}
    rat.sort()
    med = rat[len(rat) // 2][0]
    return {"n": len(rat), "median": med,
            "p10": rat[max(0, int(len(rat) * 0.1))][0],
            "p90": rat[min(len(rat) - 1, int(len(rat) * 0.9))][0],
            "head": [{"code": c, "est": e, "sina": g, "r": k}
                     for k, c, e, g in rat[:3]]}


def _etf_sub_maybe(pool, need=True):
    """**订阅 = 实时性的前提**（2026-10-29 同刻对拍实证）。

    铁证：池内 17 只紧邻取数（TQ 8ms / 新浪 91ms），
      · 510300 / 159915 / 512100 价差 0.000（这三个有推送在跟）
      · 其余 10 只系统性偏低 −0.4% ~ −1.0%（涨跌幅差到 1pp）
      · 8ms 拉 17 只 ≈ 0.5ms/只 —— 这不可能是走行情服务器，是本地缓存
    → get_pricevol 对**未订阅**的标的返回的是上次推送留下的旧价，
      「快照没有只数限制」不等于「快照不限订阅」，订阅才是数据新鲜的开关。

    配额策略（用户提醒：免费版订阅表 100 只）：
      · 池内 ≤ _ETF_SUB_CAP（30）→ 一次订满、**常驻不退**（18 只占 18%，m1 占 6 只）
      · 池子更大 → 按 _ETF_SUB_TTL（20min）轮换，旧批先退订，单批 ≤30
    """
    if not TQ_OK or not pool or not need:
        return
    now = time.time()
    batch_now = _ETF_SUB["batch"]
    if len(pool) <= _ETF_SUB_CAP:
        if batch_now:                 # 已订满，不折腾
            return
        batch = [_etf_tqcode(c) for c in pool]
    else:
        if batch_now and now - _ETF_SUB["ts"] < _ETF_SUB_TTL:
            return
        cap = _ETF_SUB_CAP
        i = (_ETF_SUB["round"] * cap) % len(pool)
        batch = [_etf_tqcode(c) for c in (pool + pool)[i:i + cap]]
    old = batch_now
    try:
        if old:
            try:
                _tq_call(tq.unsubscribe_hq, old)
            except Exception:
                pass                # 退订失败不影响订阅（配额由 dll 自己回收）
        _tq_call(tq.subscribe_hq, batch, callback=_m1_cb)
        _ETF_SUB.update({"batch": batch, "ts": now, "err": None,
                         "n": len(batch), "round": _ETF_SUB["round"] + 1})
    except Exception as e:
        _ETF_SUB.update({"ts": now, "err": f"{type(e).__name__}: {e}"})



def _etf_em_list():
    """东财 clist 复核（15min 一次）。连续 2 次空 → 熔断 30min（方案 §3.5）。

    只取前 100 只做交集比对——clist 的角色是「第二意见」，不是全量对账。
    """
    now = time.time()
    if _ETF_EM["dead"]:
        return None
    if _ETF_EM["last_ts"] and now - _ETF_EM["last_ts"] < ETF.EM_FULL_EVERY_MIN * 60:
        return None      # 未到复核时点，None=本轮不检查（不是失败）
    url = ("https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=100&po=1&np=1"
           "&fltt=2&invt=2&fid=f6&fs=b:MK0021,b:MK0022,b:MK0023,b:MK0024"
           "&fields=f12,f14,f2,f3")
    t0 = time.time()
    try:
        r = _http().get(url, headers=_EM_UA, timeout=12)
        j = r.json()
        data = (j or {}).get("data") or {}
        diff = data.get("diff") or []
        if not diff:
            _ETF_EM["empty_n"] += 1
            _ETF_EM["last_err"] = f"东财返回空（第 {_ETF_EM['empty_n']} 次）"
            if _ETF_EM["empty_n"] >= 2:
                _ETF_EM.update({"dead": True,
                                "until": now + ETF.EM_COOLDOWN_MIN * 60,
                                "last_ts": now})
        else:
            out = {}
            for d in diff:
                c = str(d.get("f12") or "")
                if len(c) == 6:
                    try:
                        out[c] = {"now": float(d.get("f2") or 0),
                                  "pct": float(d.get("f3") or 0)}
                    except (TypeError, ValueError):
                        pass
            _ETF_EM.update({"empty_n": 0, "last_err": None, "last_ts": now,
                            "ms": round((time.time() - t0) * 1000)})
            return out
    except Exception as e:
        # 断连与空响应同罪：push2his 对本机出口直接 RemoteDisconnected（实测），
        # 不计数的话每轮都要白等一次 12s 超时，还装成「东财正常」。
        _ETF_EM["empty_n"] += 1
        _ETF_EM["last_err"] = f"{type(e).__name__}: {e}"
        if _ETF_EM["empty_n"] >= 2:
            _ETF_EM.update({"dead": True,
                            "until": time.time() + ETF.EM_COOLDOWN_MIN * 60,
                            "last_ts": time.time()})
    return None


def _etf_em_recover():
    """熔断到期后放行下一次复核（loop 每轮调，到期即清 dead）。"""
    if _ETF_EM["dead"] and time.time() >= _ETF_EM["until"]:
        _ETF_EM.update({"dead": False, "empty_n": 0, "last_ts": 0.0})


def _etf_tqcode(c):
    """ETF 6 位代码 → TQ 日K代码（5 开头沪 .SH / 1 开头深 .SZ）。"""
    return f"{c}.SH" if c.startswith("5") else f"{c}.SZ"


def _etf_base_tq(pool):
    """TQ get_market_data **一次批量**拉全池日K → 近 5 完整日均额（亿元）。

    为什么 TQ 优先：①铁律「能本地 TQ 拿的一律 TQ 优先」；②实测 push2his
    对本机出口直接断连（RemoteDisconnected），东财日K已不可靠；③一次调用
    覆盖全池 ≤40 只，没有节流问题。数值已对账（510300 10-22 146.27 亿，与
    方案 §3.3 东财实测一致）。Amount 单位**万元** → /1e4 = 亿。
    今日那根是累计，必须剔除（同 _CURVE 坑）。
    """
    if not pool or not TQ_OK:
        return {}
    try:
        md = _tq_call(tq.get_market_data, field_list=["Amount"],
                      stock_list=[_etf_tqcode(c) for c in pool], count=8,
                      period="1d", dividend_type="none") or {}
    except Exception as e:
        _ETF_BASE["err"] = f"tq: {type(e).__name__}: {e}"
        return {}
    am = md.get("Amount")
    if am is None or not len(getattr(am, "columns", [])):
        _ETF_BASE["err"] = "tq: Amount 为空"
        return {}
    today = _dstr()
    out = {}
    for c in pool:
        col = _etf_tqcode(c)
        if col not in am.columns:
            continue
        vals = [(t.strftime("%Y%m%d"), float(v))
                for t, v in zip(am.index, am[col]) if v == v and v > 0]
        full = [a for d, a in vals if d != today]
        if len(full) >= 3:
            n = min(5, len(full))
            out[c] = {"avg": round(sum(full[:n]) / n / 1e4, 4), "n": n, "src": "tq"}
    _ETF_BASE["err"] = None if out else "tq: 无有效列"
    return out


def _etf_kline_base(code):
    """东财日K兜底（TQ/库都没有时）：近 5 个**完整**交易日均额（亿元）。

    实测 push2his 对本机出口断连，这条路大概率走不通——保留只作三线兜底的
    第三线，失败必须留痕（_ETF_BASE.err），不静默。
    """
    if not _etf_throttle():
        return None
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid="
           f"{_etf_sec_sh(code)}.{code}"
           "&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57"
           "&klt=101&fqt=0&end=20500101&lmt=8")
    try:
        r = _http().get(url, headers=_EM_UA, timeout=12)
        kl = ((r.json() or {}).get("data") or {}).get("klines") or []
    except Exception as e:
        _ETF_BASE["err"] = f"kline {code}: {type(e).__name__}: {e}"
        return None
    today = _dstr()
    full = []
    for ln in kl:
        p = ln.split(",")
        if len(p) < 7:
            continue
        day = p[0].replace("-", "")
        amt_yi = float(p[6]) / 1e8
        if day == today:
            continue          # 今日累计额当基准 = 14:00 的量比只有全天一半（同 _CURVE 坑）
        full.append(amt_yi)
    if len(full) < 3:
        return None
    return {"avg": round(sum(full[:5]) / min(5, len(full)), 4), "n": min(5, len(full))}


def _etf_nav(code):
    """东财基金历史净值。返回 {"t1": 昨净值, "t1_day": 日, "today": 今净值或None, "today_day": 日}。

    **不在本函数内做节流**：调用方 `_etf_pool_detail` 已经逐只 `_etf_throttle()` 过。
    早先这里又扣一次配额，等于把 DETAIL_RPM 从 10 砍到 5——18 只池要两分钟才能补齐
    净值，盘前冷启动时有一半 ETF 折溢价空着（2026-11-02 08:5x 体检抓到）。
    """
    url = (f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}"
           "&pageIndex=1&pageSize=3")
    try:
        r = _http().get(url, headers={**_EM_UA,
                                      "Referer": "https://fundf10.eastmoney.com/"},
                        timeout=12)
        ls = (((r.json() or {}).get("Data") or {}).get("LSJZList")) or []
    except Exception as e:
        _ETF_BASE["err"] = f"nav {code}: {type(e).__name__}: {e}"
        return None
    out = {}
    for d in ls[:2]:
        try:
            v = float(d.get("DWJZ") or 0)
        except (TypeError, ValueError):
            continue
        day = str(d.get("FSRQ") or "").replace("-", "")
        if v > 0 and day:
            out[day] = v
    if not out:
        return None
    days = sorted(out, reverse=True)
    today = _dstr()
    t1_day = next((x for x in days if x != today), days[0])
    return {"t1": out[t1_day], "t1_day": t1_day,
            "today": out.get(today), "today_day": today if today in out else None}


def _etf_pool_detail(pool):
    """关注池详情补齐。量比基准三级降级：TQ 批量 → 本地库 → 东财日K（兜底）。

    净值只有东财一个源（lsjz 实测可达，push2his 已死不影响它）。
    冷启动基准缺的票量比=None（诚实显示 —，不被读成 0 缩量）。
    """
    _etf_nav_load()
    now = time.time()
    base, nav = _ETF_BASE["data"], _ETF_NAV["data"]
    ttl_base, ttl_nav = 30 * 60, 24 * 3600
    # ① TQ 批量（30min TTL，一次调用覆盖全池）
    if now - _ETF_BASE["ts"] > ttl_base or any(
            c not in base for c in pool):
        tq_base = _etf_base_tq(pool)
        for c, v in tq_base.items():
            base[c] = {**v, "ts": now}
    # ② 本地库 / ③ 东财兜底（逐只，节流）
    for c in pool:
        b = base.get(c)
        if b and now - b.get("ts", 0) <= ttl_base:
            continue
        lb = STORE.etf_base5(c) if STORE else None
        if lb and lb.get("n", 0) >= 5:
            base[c] = {"avg": lb["avg"], "n": lb["n"], "ts": now, "src": "db"}
            continue
        kb = _etf_kline_base(c)
        if kb:
            base[c] = {**kb, "ts": now}
    got = 0
    hm = datetime.now().hour * 60 + datetime.now().minute
    post_close = hm >= ETF.PREM_CLOSE_AT   # 20:00 后今日净值已公布

    def _nav_fresh(v):
        if now - v.get("ts", 0) > ttl_nav:
            return False
        # 盘后今日净值已出，缓存里的「昨净值」就落后一天了——必须重取，
        # 否则 20:00 之后算出来的折溢价是拿前天的净值比今天的价。
        if post_close and v.get("t1_day") != _dstr():
            return False
        return True

    for c in pool:
        if c not in nav or not _nav_fresh(nav[c]):
            if _etf_throttle():
                nv = _etf_nav(c)
                if nv:
                    nv["ts"] = now
                    nav[c] = nv
                    got += 1
    if got:                      # 有新净值才落盘，避免每轮都写文件
        _etf_nav_save()
    _ETF_BASE["ts"] = now
    _ETF_NAV["ts"] = now


def _etf_board_pct():
    """组index名 → 板指当日涨幅%（从 _sector_kline 缓存取最后两根，零额外请求）。"""
    sec = _sector_kline()
    if not sec:
        return {}
    cfg = _etf_cfg() or {}
    out = {}
    for gname, g in (cfg.get("groups") or {}).items():
        idx = g.get("index") or gname
        code = _ETF_SECTOR.get(idx)
        if code is None:                      # "" = 试过且失败，缓存住别每轮重试
            code = _sector_code_of(idx) or ""
            _ETF_SECTOR[idx] = code
        k = sec.get(code) if code else None
        cl = (k or {}).get("cl") or []
        # cl[-1] <= 0 已被 _sector_kline 剔掉，这里再挡一道：−100% 一旦流进前端，
        # 会被读成「这个行业今天崩了」。
        if len(cl) >= 2 and cl[-2] > 0 and cl[-1] > 0:
            out[idx] = round((cl[-1] / cl[-2] - 1) * 100, 2)
    return out


def _etf_med_pct(snap):
    """全市场中位涨幅（护盘③的分母）。代理：alert 循环的全市场快照（读引用，不写）。"""
    if not snap:
        return None
    chg = sorted(d.get("chg") for d in snap.values()
                 if d.get("chg") is not None)
    if len(chg) < 500:
        return None       # 样本不足不硬给——中位数缺失时护盘③必须明确「算不了」
    n = len(chg)
    return round(chg[n // 2] if n % 2 else (chg[n // 2 - 1] + chg[n // 2]) / 2, 3)


def _etf_dn_ratio(snap):
    """全市场跌家占比（护盘②）。**复用 alert 循环的全市场快照，零外部请求**。

    原来调 _sina_breadth()：那是 57 页串行翻页（实测吃掉 ETF 一轮 16.9s 里的 16.9s），
    而跌家占比在 alert 的 snap 里现成就有——为了一个比例再扫一遍全市场，
    等于每 60s 白打 57 个请求，还会跟 alert 抢新浪配额（限流时宽度会假）。
    样本不足 500 只返回 None：护盘②必须显式「算不了」，不能拿半截样本充数。
    """
    if not snap:
        return None
    n = dn = 0
    for d in snap.values():
        c = d.get("chg")
        if c is None:
            continue
        n += 1
        if c < 0:
            dn += 1
    if n < 500:
        return None
    return round(dn / n, 4)


def etf_loop():
    """ETF 监测主循环：盘中 60s / 竞价与盘前 30s / 盘后(20:00+) 120s 抓净值。

    数据链路（v5.2）：TQ 快照 get_pricevol = 主源（现价/涨幅/累计额），
    ETF 池一次性挂进 TQ 订阅表（让今日日K跟着刷新），新浪 15min 只做交叉验证。
    落库：关注池快照 60s 一批（收盘那批的 amount=全天额，是次日量比基准的本地源）。
    """
    while True:
        try:
            hm = ETF.hm_now()
            if hm < 800:
                time.sleep(300)
                continue
            _etf_em_recover()
            t0 = time.time()
            cfg = _etf_cfg() or {}
            pool = ETF.pick_watch(cfg)
            cross = set(cfg.get("cross_border") or [])
            _etf_universe()                     # 清单（每天一次，落盘复用）
            codes = list(dict.fromkeys(
                pool + [str(c) for c in (cfg.get("core_wide") or ETF.CORE_WIDE)]))
            t_q = time.time()
            rows_all = _etf_quotes(codes)
            # 订阅：池内 ≤30 只常驻（实时性的前提），更大才轮换
            _etf_sub_maybe(pool)
            t_sub = time.time()
            if not rows_all:
                # TQ 快照拿不到：留痕不静默（源死了要长得像源死了）
                with LOCK:
                    STATE["modules"]["m33"] = {
                        "title": "ETF 监测",
                        "err": _ETF_Q["err"] or _ETF_PV["err"] or "TQ 快照无数据",
                        "hm": datetime.now().strftime("%H:%M:%S")}
                time.sleep(60)
                continue
            _etf_pool_detail(pool)
            t_det = time.time()
            _etf_xver(codes, rows_all)          # 15min 一次 TQ↔新浪 复核
            prog = _expected_progress()
            t_xv = time.time()

            # 行切片：宽基 / 关注池 / 分组代表
            base_map = {c: (_ETF_BASE["data"].get(c) or {}).get("avg")
                        for c in pool}
            with LOCK:
                snap = _SWEEP.get("snap")
            med_pct = _etf_med_pct(snap)
            wide = ETF.wide_rows(rows_all, cfg.get("core_wide") or ETF.CORE_WIDE,
                                 base_map, prog, med_pct=med_pct)
            board_pct = _etf_board_pct()
            groups = ETF.groups_out(cfg.get("groups") or {}, rows_all, base_map,
                                    prog, board_pct_map=board_pct, cross_codes=cross)
            # 净值回填：宽基三列 + 盘前折溢价（盘前场内价=昨收，此刻 trade 就是昨收）
            day = _dstr()
            nav_map = _ETF_NAV["data"]
            for w in wide:
                nv = nav_map.get(w["code"]) or {}
                w["nav_t1"] = nv.get("t1")
                w["prem_open"] = ETF.prem_open(w["now"], nv.get("t1"))
                w["prem_close"] = None      # 盘后轮单独回填（收盘价来自落库快照）
                w["cross"] = w["code"] in cross
                # 指数偏离（盘中主指标）：只给 m1 里真有对应指数的宽基，
                # 映射不上的留 None——拿上证指数冒充上证50 的偏离是在说假话。
                iname = _WIDE_IDX.get(w["code"])
                ipct = ((STATE["modules"].get("m1") or {}).get("indices") or {}).get(iname, {}).get("pct") if iname else None
                w["dev"] = ETF.dev_index(w["pct"], ipct) if ipct is not None else None
                w["dev_ref"] = iname if ipct is not None else None
            pool_rows = ETF.wide_rows(rows_all, pool, base_map, prog, med_pct=med_pct)
            for w in pool_rows:
                w["cross"] = w["code"] in cross
            vol_ets = ETF.vol_alerts(pool_rows, limits=cfg.get("limits"),
                                     cross_codes=cross)
            # 跌家占比：优先用 alert 的全市场快照（零请求）。
            # 只有**交易时段**才允许退回扫全市场——盘前/盘后 alert 本就不跑，
            # 退回 _sina_breadth() 等于每轮白打 57 页（实测吃 21s），而盘前的
            # 「跌家占比」对护盘判据毫无意义（全市场都还没成交）。
            dn_ratio = _etf_dn_ratio(snap)
            if dn_ratio is None and in_trading_hours():
                b = _sina_breadth() or {}
                dn_ratio = ((b.get("down", 0) / b["total"])
                            if b.get("total") else None)
            radar = ETF.guard_radar(wide, dn_ratio, med_pct,
                                    limits=cfg.get("limits"))

            # V1a 复核：TQ ↔ 新浪（15min 一次，见 _etf_xver）+ V1b 东财第三意见
            # + V4 量能互证（个股侧代理：m1b 全A量能比）
            em_map = _etf_em_list()
            v1_em = ETF.v1_xver(rows_all, em_map) if em_map else None
            v1 = _ETF_XV["v1"]
            m1b = STATE["modules"].get("m1b") or {}
            stock_ratio = m1b.get("ratio")
            wide_ratios = sorted(w["ratio"] for w in wide if w["ratio"] is not None)
            wide_med = wide_ratios[len(wide_ratios) // 2] if wide_ratios else None
            v4 = ETF.v4_xver(stock_ratio, wide_med)

            # 主线联动（方案 §2.5 硬约束：只出两词）。m27 主线无方向数值字段，
            # 第一版用「组名 ↔ 主线 theme」直配，方向取该组 rep vs 板指；未配上留 None。
            hero_link = None
            m27 = STATE["modules"].get("m27") or {}
            for ln in (m27.get("lines") or [])[:3]:
                if ln.get("level") not in ("主线", "候选主线"):
                    continue
                for g in groups:
                    if g.get("no_data") or g.get("vs_index") is None:
                        continue
                    if (BD.norm_hybk(g["name"]) == BD.norm_hybk(ln.get("theme") or "")
                            or BD.norm_hybk(g["name"]) in BD.norm_hybk(ln.get("theme") or "")):
                        hero_link = {"theme": ln.get("theme"), "group": g["name"],
                                     "etf_pct": g.get("pct"),
                                     "board_pct": g.get("board_pct"),
                                     "dir": ETF.cross_link(g.get("pct"), g.get("board_pct"))}
                        break
                if hero_link:
                    break

            # 盘后回填（20:00 后）：今收盘价来自落库快照的 px（收盘轮的 now 即收盘），
            # 今夜净值确属今日才给值；净值未披露就空着，绝不拿 T-1 净值顶替。
            if ETF.hm_now() >= ETF.PREM_CLOSE_AT and STORE:
                for w in wide + pool_rows:
                    nv = nav_map.get(w["code"]) or {}
                    if nv.get("today") and nv.get("today_day") == day:
                        last = STORE.etf_last_day_of(w["code"])
                        if last and last.get("px"):
                            w["prem_close"] = ETF.prem_close(
                                last["px"], nv["today"], nv["today_day"], day,
                                now_hm=ETF.PREM_CLOSE_AT + 1)

            em_st = ETF.em_status(_ETF_EM["dead"], _ETF_EM["until"])
            m33 = {
                "title": "ETF 监测", "hm": datetime.now().strftime("%H:%M:%S"),
                "n_etf": len(_ETF_UNI["codes"]) or _ETF_Q["n"],
                "n_q": _ETF_Q["n"], "pool": pool, "med_pct": med_pct,
                "guard": {k: v for k, v in radar.items() if k != "meet"} |
                         {"meet_n": len(radar.get("meet") or [])},
                "wide": wide, "groups": groups, "vol_alert": vol_ets,
                "hero_link": hero_link,
                "xver": {"v1": v1, "v1_em": v1_em, "v4": v4, "em": em_st,
                         "xerr": _ETF_XV["err"], "xn": _ETF_XV["n"],
                         "x_age_min": round((time.time() - _ETF_XV["ts"]) / 60, 1)
                         if _ETF_XV["ts"] else None,
                         "em_err": _ETF_EM["last_err"],
                         "em_cooldown_min": em_st.get("left_min", 0)},
                "src": {"tq_ms": _ETF_PV["ms"], "tq_err": _ETF_PV["err"],
                        "tq_src": _ETF_Q["src"], "tq_n": _ETF_Q["n"],
                        "amt_src": _ETF_Q.get("amt_src"),
                        "fallback": _ETF_Q.get("fallback"),
                        "sina_ms": _ETF_XV["ms"], "sina_err": _ETF_XV["err"],
                        "uni_n": len(_ETF_UNI["codes"]),
                        "uni_age_h": round((time.time() - _ETF_UNI["ts"]) / 3600, 1)
                        if _ETF_UNI["ts"] else None,
                        "sub_n": _ETF_SUB["n"], "sub_err": _ETF_SUB["err"],
                        "em_ms": _ETF_EM["ms"], "pool_n": len(pool),
                        "base_n": sum(1 for c in pool if base_map.get(c)),
                        "base_age_min": round((time.time() - _ETF_BASE["ts"]) / 60, 1)
                        if _ETF_BASE["ts"] else None,
                        "t": {"q": round((t_q - t0) * 1000),
                              "sub": round((t_sub - t_q) * 1000),
                              "detail": round((t_det - t_sub) * 1000),
                              "xver": round((t_xv - t_det) * 1000),
                              "rest": round((time.time() - t_xv) * 1000)},
                        "ms": round((time.time() - t0) * 1000)},
                "note": "行情主源=本地 TQ 快照；新浪 15min 交叉验证；"
                        "盘中无 IOPV，不提供实时折溢价（盘前 9:15 前 / 盘后 20:00 后各一档）",
            }
            # 落库：关注池快照（收盘轮 amount=全天额）
            if STORE:
                try:
                    STORE.etf_snap_add([{"code": w["code"], "name": w["name"],
                                         "pct": w["pct"], "amount": w["amt_yi"],
                                         "px": w.get("now"),
                                         "ratio": w["ratio"],
                                         "prem_open": w.get("prem_open"),
                                         "prem_close": w.get("prem_close")}
                                        for w in pool_rows])
                except Exception:
                    pass
            with LOCK:
                STATE["modules"]["m33"] = m33
                STATE["sources"]["m33"] = "tq"
            # 节奏：盘中 60s；竞价/盘前 9:15 前 30s（抓盘前折溢价窗口）；
            # 盘后 120s（净值 20:00 后才披露，再密也没用，但比原来 300s 快一档）
            hm2 = ETF.hm_now()
            if hm2 < 930:
                time.sleep(30)
            elif 1500 <= hm2 < 1530 or ETF.PREM_CLOSE_AT <= hm2 < 2330:
                time.sleep(120)
            else:
                time.sleep(60)
        except Exception as e:
            import traceback
            _ETF_Q["err"] = f"loop: {type(e).__name__}: {e}"
            print(f"[m33] 异常: {_ETF_Q['err']}\n{traceback.format_exc()}", flush=True)
            time.sleep(120)


def alert_loop():
    """异动扫描：盘中 15s 一轮；非交易时段 300s 空转（不请求外网）。

    一轮里做四件事：
      ① 取全市场快照并差分（出急拉/急跌/巨量）
      ② 封板/炸板状态迁移（速度判不出来——封板后价格不动）
      ③ 拉东财事件做交叉印证（both / self / em）
      ④ 分级 + 冷却 → 进预警流 + 落库
    """
    while True:
        now_hm = datetime.now().hour * 60 + datetime.now().minute
        try:
            if not in_trading_hours():
                time.sleep(300)
                continue
            rows, fail, used = _sweep_all()
            day = _dstr()
            if _AL["day"] != day:          # 跨日重置冷却（否则昨天的冷却会压掉今天开盘第一波）
                _AL["day"] = day
                _AL["dedup"].reset()
                _AL["flow"] = []
                _AL["seq"] = 0
                _SWEEP["seal"] = {}

            if fail > 3 or not rows:
                # 整轮弃用：不更新快照、不出异动。但要**显式留痕**，不能静默
                _SWEEP.update({"ok": False, "fail": fail,
                               "err": f"{fail} 页失败/共 {used} 页可用"})
                with LOCK:
                    STATE["sources"]["m3"] = f"sina_fail:{fail}"
                time.sleep(15)
                continue

            snap = AL.norm_snap(rows)
            prev, prev_ts = _SWEEP["snap"], _SWEEP["ts"]
            ts = time.time()
            dt = (ts - prev_ts) if prev_ts else 0
            prog = _intraday_prog()
            lp_map = _al_lp_map(snap)
            cands = []
            if prev and dt > 0:
                cands = AL.diff_snap(prev, snap, dt, prog=prog)
                # 封板/炸板走状态迁移，不走速度（封板后价格不动，速度恒 0）
                cands.extend(AL.seal_events(_SWEEP["seal"], snap, lp_map))

            # 东财事件：交叉印证 + 补漏
            em_codes, tc, em_err = _al_em_events(sec=max(60, int(dt) + 45) if dt else 90)
            AL.xver_marks(cands, list(em_codes))
            name_map = {c: (e.get("name") or "") for c, e in em_codes.items()}
            cands.extend(AL.em_only(cands, list(em_codes), name_map))

            # 板块级（V4.2 S4）：板指急拉/急跌 + 行业集中涨停/集中炸板。
            # 失败必须留痕——板块预警挂掉和「今天板块没动」在界面上完全同形。
            sec_rows, sec_err = [], None
            try:
                sec_rows, sec_err = _sec_alerts()
                cands.extend(sec_rows)
            except Exception as e:
                sec_err = f"{type(e).__name__}: {e}"
                print(f"[m3] 板块预警异常 {sec_err}", flush=True)
            _AL["sec"] = {
                "n": len(sec_rows), "err": sec_err, "ts": time.time(),
                "kinds": {k: sum(1 for r in sec_rows if r.get("kind") == k)
                          for k in ("sector_surge", "sector_drop",
                                    "sector_zt", "sector_zb")}}

            ctx = _al_ctx()
            # 把四个分级来源的规模存下来给自检看：ctx 全空时 P1/P2 永远不会出现，
            # 而界面上和「今天没有相关票」完全同形——这正是本模块最怕的安静失败。
            _AL["ctx"] = {"watch": len(ctx["watch"]), "pos": len(ctx["pos"]),
                          "track": len(ctx["track"]), "zt": len(ctx["zt"]),
                          "sec": len(sec_rows), "sec_err": sec_err}
            stamped = AL.stamp(cands, ctx=ctx)
            # 自选/持仓票打 _star：走独立冷却命名空间，不被全市场冷却压掉
            for r in stamped:
                if r["code"] in (ctx["watch"] | ctx["pos"]):
                    r["_star"] = True
                if r.get("kind") == "em":
                    r["note"] = "东财事件（我方差分未达阈值）"
            fresh = []
            now_ts = time.time()
            for r in stamped:
                if _AL["dedup"].allow(r, r["level"], now=now_ts):
                    _AL["seq"] += 1
                    r["seq"] = _AL["seq"]
                    fresh.append(r)

            with LOCK:
                if fresh:
                    _AL["flow"].extend(fresh)
                    if len(_AL["flow"]) > _AL_FLOW_MAX:
                        _AL["flow"] = _AL["flow"][-_AL_FLOW_MAX:]
                # 统计按「本轮全部 stamped」算，不按 fresh——否则冷却会把密度算少
                stat = {}
                for r in stamped:
                    stat[r["kind"]] = stat.get(r["kind"], 0) + 1
                _AL["stat"] = stat
                _AL["n"] = len(_AL["flow"])
                xv = {"both": 0, "self": 0, "em": 0}
                for r in stamped:
                    xv[r.get("xver") or "self"] = xv.get(r.get("xver") or "self", 0) + 1
                _AL["xver"] = xv
                by_lv = {}
                for r in _AL["flow"]:
                    if r["level"] in ("P1", "P2"):
                        by_lv[r["level"]] = by_lv.get(r["level"], 0) + 1
                STATE["modules"]["m3"] = {
                    "title": "盘中异动识别", "hm": datetime.now().strftime("%H:%M:%S"),
                    "seq": _AL["seq"],
                    "n_total": len(rows), "n_snap": len(snap),
                    "cand_n": len(stamped), "fresh_n": len(fresh),
                    "stat": stat, "xver": xv, "lv_p12": by_lv,
                    "sector": {"n": len(sec_rows), "err": sec_err,
                               "kinds": {k: sum(1 for r in sec_rows if r.get("kind") == k)
                                         for k in ("sector_surge", "sector_drop",
                                                   "sector_zt", "sector_zb")}},
                    "p12": sorted([r for r in _AL["flow"] if r["level"] in ("P1", "P2")],
                                  key=lambda z: z.get("seq") or 0, reverse=True)[:40],
                    "flow": sorted(_AL["flow"], key=lambda z: z.get("seq") or 0,
                                   reverse=True)[:80],
                    "thresholds": {"pct": AL.SURGE_PCT, "vpm": AL.SURGE_VPM,
                                   "d_amt_wan": AL.SURGE_D_AMT, "lowpx": AL.LOWPX,
                                   "lowpx_ticks": AL.LOWPX_TICKS, "vol_x": AL.VOL_X},
                    "note": "异动只说明有人在动，不说明该跟；不构成投资建议",
                }
                STATE["sources"]["m3"] = f"sina+em/{round(dt)}s"
            _SWEEP.update({"snap": snap, "seal": AL.cur_seal_map(snap, lp_map),
                           "ts": ts, "ok": True, "n": len(rows), "fail": fail,
                           "err": None})
            if fresh and STORE:
                try:
                    STORE.alert_add(fresh)
                except Exception as e:
                    print(f"[m3] 落库失败 {type(e).__name__}: {e}", flush=True)
        except Exception as e:
            _SWEEP["err"] = f"{type(e).__name__}: {e}"
            print(f"[m3] {_SWEEP['err']}", flush=True)
        time.sleep(15)


# ================= m30 市场复盘报告 =================
# 定位：把「盘中每一刻的截面」冻成 7 份报告（09:26 竞价 / 10:00 / 11:00 / 11:32 午间
# / 13:30 / 14:30 / 15:30 收盘），收盘后能逐份回看「当时看到的是什么」。
# 与 m2 的区别：m2 是永远刷新的实时温度卡（只有现在），m30 是带时间戳的快照序列。
# 调度逻辑在 review.py（纯计算，可单测），这里只负责取数与落库。
_REVIEW = {"day": None, "done": set(), "skipped": set(), "items": {},
           "err": None, "ts": 0.0}
_REVIEW_PATH = ROOT / "gator_v2" / "data" / "review"
_REVIEW_SEC = {"ts": 0.0, "rows": []}

# 「高手复盘每日汇总」定时任务（交易日 8:30）的产出目录。
# 那是独立工程（G:/Workbuddy/淘股吧复盘汇总跟踪），本服务**只读**它的 data.json/report.md，
# 绝不在这里 import 或启动它——它抓十几家博客 + 调 LLM，跟盯盘抢资源没有好处。
_GUEST_DIR = Path(CFG.get("guest_digest_dir")
                  or r"G:/Workbuddy/淘股吧复盘汇总跟踪/archive")
_GUEST = {"ts": 0.0, "data": None}


def _guest_brief(md_path, cap=5):
    """从 report.md 里抠「30秒速览」的 bullet —— 那段是 LLM 写的摘要，data.json 里没有。

    只做最简单的行级解析（找 "30秒速览" 的标题行，取到下一个 `## ` 之前的 `*`/`-` 行）。
    解析不到就返回空列表，不猜、不补。
    """
    try:
        txt = Path(md_path).read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return []
    out, on = [], False
    for ln in txt.splitlines():
        s = ln.strip()
        if s.startswith("#"):
            # 已经收到 bullet 了再遇到标题 = 本段结束；
            # 还没收到就继续往下找——因为 md 里有两个含「30秒速览」的标题：
            # `## 30秒速览 与 共识分歧`（目录性质，下面是空的）
            # `## 一、「30秒速览」`（真正的内容段）。
            # 旧逻辑命中第一个标题后，下一行标题立刻 break，导致 brief 恒为空（踩过）。
            if out:
                break
            if "30秒速览" in s:
                on = True
            continue
        if not on:
            continue
        # 汇总程序写的是 `*   **市场情绪共识**：…`（星号后跟多个空格），
        # 只判 startswith("* ") 会一条都抓不到。
        m = re.match(r"^[*-]\s+(.*)$", s)
        if m:
            v = m.group(1).replace("**", "").strip()
            if v:
                out.append(v)
        if len(out) >= cap:
            break
    return out


def _guest_digest(ttl=300):
    """最近一份「淘股吧高手复盘汇总」→ 精简成复盘报告能直接用的结构（300s 缓存）。

    为什么带窗口：那份汇总跑在**盘前 8:30**，覆盖的是「上一交易日 15:00 至今晨」。
    所以 15:30 的收盘复盘配它，语义是「昨天盘后高手怎么说 → 今天兑现了没有」，
    不是「今天高手怎么说」（今天的那份要等明早 8:30）。
    """
    now = time.time()
    if _GUEST["data"] is not None and now - _GUEST["ts"] < ttl:
        return _GUEST["data"]
    d = {"date": None, "generated_at": None, "window": None,
         "n_src": 0, "n_ok": 0, "items": [], "aggregate": {},
         "brief": [], "md": None, "err": None}
    try:
        if not _GUEST_DIR.exists():
            d["err"] = f"汇总目录不存在: {_GUEST_DIR}"
            _GUEST.update({"ts": now, "data": d})
            return d
        cands = sorted([p for p in _GUEST_DIR.iterdir()
                        if p.is_dir() and (p / "data.json").exists()],
                       key=lambda p: p.name, reverse=True)
        if not cands:
            d["err"] = "还没有任何一份汇总"
            _GUEST.update({"ts": now, "data": d})
            return d
        day_dir = cands[0]
        raw = json.loads((day_dir / "data.json").read_text(encoding="utf-8"))
        items = []
        for it in raw.get("items") or []:
            v = it.get("views") or {}
            items.append({
                "author": it.get("author"), "title": it.get("title"),
                "publish_time": it.get("publish_time"), "status": it.get("status"),
                "url": it.get("url"),
                "kind": v.get("内容类型"), "mood": v.get("情绪定位"),
                "market": v.get("市场判断"),
                "lines": (v.get("主线观点") or [])[:3],
                "bull": (v.get("看好方向") or [])[:4],
                "bear": (v.get("回避方向") or [])[:4],
                "plans": (v.get("次日计划") or [])[:3],
            })
        md = day_dir / "report.md"
        d.update({
            "date": raw.get("date") or day_dir.name,
            "generated_at": raw.get("generated_at"),
            "window": raw.get("window"),
            "n_src": len(items),
            "n_ok": sum(1 for i in items if i.get("status") == "ok"),
            "items": items,
            "aggregate": raw.get("aggregate") or {},
            "brief": _guest_brief(md),
            "md": str(md) if md.exists() else None,
        })
    except Exception as e:
        d["err"] = f"{type(e).__name__}: {e}"
        print(f"[m30] 读高手汇总失败: {d['err']}", flush=True)
    _GUEST.update({"ts": now, "data": d})
    return d


def _review_sector(ttl=120):
    """行业板块指数涨跌幅 + 成交额环比（板指情况 / 量能口径的资金流向）。

    为什么走 TQ 而不是东财板块资金流（f62）：东财 clist 对脚本 IP 有风控，且「主力
    净流入」是逐笔大单分类口径，免费源拿不到可复现的版本；TQ 板块日K的成交额环比
    稳定、可复现、口径清楚。**报告里已注明「量能口径，非 L2 净流入」**，避免误用。

    只看行业板块（881xxx，128 个）：概念板块 459 个且与题材线重复，进板指反而稀释。
    """
    now = time.time()
    if _REVIEW_SEC["rows"] and now - _REVIEW_SEC["ts"] < ttl:
        return _REVIEW_SEC["rows"]
    if not TQ_OK:
        return _REVIEW_SEC["rows"] or []
    try:
        smap = json.loads((ROOT / "gator_v2" / "data" / "sector_map.json")
                          .read_text(encoding="utf-8")).get("map") or {}
    except Exception:
        smap = {}
    inds = {n: c for n, c in smap.items() if str(c).startswith("881")}
    if not inds:
        return _REVIEW_SEC["rows"] or []
    try:
        md = _tq_call(tq.get_market_data,
                      field_list=["Close", "Amount"], stock_list=list(inds.values()),
                      count=2, period="1d", dividend_type="none") or {}
    except Exception as e:
        print(f"[m30] 板块日K失败: {type(e).__name__} {e}", flush=True)
        return _REVIEW_SEC["rows"] or []
    close, amt = md.get("Close"), md.get("Amount")
    rows = []
    for name, code in inds.items():
        try:
            cl = [float(v) for v in close[code].dropna().values]
            am = [float(v) for v in amt[code].dropna().values] if amt is not None else []
        except Exception:
            continue
        if len(cl) < 2 or not cl[-2]:
            continue
        rows.append({
            "name": name, "code": code,
            "pct": round((cl[-1] / cl[-2] - 1) * 100, 2),
            "amt_yi": round(am[-1] / 1e4, 1) if am else None,     # Amount 单位万元
            "amt_chg": round(am[-1] / am[-2], 2) if len(am) >= 2 and am[-2] else None,
        })
    if rows:
        _REVIEW_SEC.update({"ts": now, "rows": rows})
    return rows


def _review_quotes(codes):
    """复盘用当日行情：开/高/低/收 + 昨收（大面大肉、一字换手判定要用）。

    只对池内票拉一次（涨停∪炸板∪昨日涨停，约 150 只），count=2 就够：
    倒数第二根收盘 = 昨收，最后一根 = 今日。走 `_tq_rich` 是为了共用同一套
    单位口径（Volume 股 / Amount 万元），别再写第二份解析。
    """
    cs = [str(c) for c in dict.fromkeys(codes) if c and str(c).isdigit()]
    if not cs:
        return {}
    try:
        q = _tq_rich(cs, days=2)
    except Exception as e:
        _tx_fail(e)
        return {}
    keep = ("open", "high", "low", "price", "last_close", "pct")
    return {c: {k: v.get(k) for k in keep} for c, v in (q or {}).items()}


def _review_ctx(now=None):
    """取齐一轮复盘的原始数据（东财四池 + 各模块快照 + 板块日K + 池内行情）。"""
    ds = _dstr()
    _pools = {k: _em_pool(k, ds) for k in ("ZT", "ZB", "DT", "YesterdayZT")}
    zt, zb = _pools["ZT"] or [], _pools["ZB"] or []
    dt, prev = _pools["DT"] or [], _pools["YesterdayZT"] or []
    # 拉失败(None) ≠ 真的 0 家。留着给报告加注，别把「跌停池没读到」写成「跌停0家」。
    pool_err = [k for k, v in _pools.items() if v is None]
    with LOCK:
        mods = dict(STATE.get("modules") or {})
    m27 = mods.get("m27") or {}
    codes = [p.get("c") for p in (zt + zb + prev)]
    return {"zt": zt, "zb": zb, "dt": dt, "prev": prev, "pool_err": pool_err,
            "m2": mods.get("m2") or {}, "m25": mods.get("m25") or {},
            "m1b": mods.get("m1b") or {},
            "m27": m27, "m27_board": m27.get("board_list") or [],
            "mfg": mods.get("mfg") or {},
            "sector": _review_sector(), "quotes": _review_quotes(codes),
            "guest": _guest_digest(),
            "now": now or datetime.now()}


def _review_prev_rep():
    """最近一份已生成的报告（按 SESSIONS 顺序取最后一份），用于算「较上次」变化量。"""
    best = None
    for s in RV.SESSIONS:
        if s["id"] in _REVIEW["done"] and _REVIEW["items"].get(s["id"]):
            best = _REVIEW["items"][s["id"]]
    return best


def _review_ready():
    """出复盘前的最小就绪条件——防「生成即冻结」把空数据永久钉死。

    为什么必须判：服务在时点前后刚重启时，m2 还没出第一份 / 首份是冷启动残缺版，
    `_review_build` 一抓就是一堆 null，然后冻结语义把它永久钉死在报告里。
    实测踩过两次：15:30 后重启 → 收盘复盘冻进 `temp=null / breadth 全 null / 跌停 0`，
    真实跌停 38 家，连周期都从「分歧期」错判成「启动期」。

    三层条件：
    1) m2 出过首轮（`rating` / `total` 存在）；
    2) 9:35 之后：四池全部拉到（`pool_err` 为空）且宽度非空。
       **9:26 竞价那份豁免**——盘前涨跌家数天然是空的，用数值判会把竞价复盘卡到过期；
    3) 9:35 之后：m2 至少跑满两轮。冷启动首轮东财跌停池 / 新浪宽度经常拉不到，
       只跑一轮就出报告＝把残缺数据当截面写死。
    """
    with LOCK:
        mods = dict(STATE.get("modules") or {})
        seq = _M2_SEQ["n"]
    # 盘前豁免（9:30 前）：m2_loop 有盘前闸门——涨停池为空且 <9:30 就 `continue` 跳过评分，
    # 所以 9:30 前 STATE 里**根本没有 m2 对象**。这不是故障，是设计。
    # 但 9:26 竞价复盘如果不豁免，就会拿 m2 缺失当「未就绪」白等 150 秒、然后标一个
    # 错误的 partial（数据其实齐，只是一向没有盘前评分）。只要有模块线程起过就放行。
    if datetime.now().hour * 60 + datetime.now().minute < 570:
        return bool(mods)
    m2 = mods.get("m2") or {}
    # 盘前只读卡（premarket=True）是从情绪档案取的上一交易日收工分，不是今日截面；
    # 9:30 之后若还没被真实评分替换，不能拿去冻结复盘。
    if m2.get("premarket"):
        return False
    if not (m2.get("rating") or m2.get("total") is not None):
        return False
    if datetime.now().hour * 60 + datetime.now().minute < 575:   # 9:35 前只要求「跑过」
        return True
    if seq < 2:
        return False
    if m2.get("pool_err"):
        return False
    return bool((m2.get("breadth") or {}).get("total"))


def _review_wait_ready(max_sec=150, step=5):
    """在宽限窗口内等模块出首轮，最多 max_sec 秒；返回是否就绪。"""
    t0 = time.time()
    while time.time() - t0 < max_sec:
        if _review_ready():
            return True
        time.sleep(step)
    return _review_ready()


def _review_build(s, partial=False):
    """生成并冻结一份报告：落库 + 归档 json + 进内存。失败不抛给循环。

    partial=True 表示等不到模块齐备（超了 max_sec）仍按当前时点出报告——
    宁可标一句「数据未齐」，也不能空着这一时点不记录。
    """
    ctx = _review_ctx()
    rep = RV.build(s, ctx, prev_report=_review_prev_rep())
    if partial:
        rep["note"] = (rep.get("note") or "") + " · 生成时模块未出首轮，温度/宽度等字段为空"
        rep["partial"] = True
    if ctx.get("pool_err"):
        # 池子没读到就必须说清楚，否则「跌停 0 家」会被当成真实读数用。
        rep["note"] = (rep.get("note") or "") + (
            " · 情绪池未取到：" + "/".join(ctx["pool_err"]) + "，相关家数可能为 0")
        rep["partial"] = True
    if STORE:
        STORE.log_review_report(rep)
    try:
        d = _REVIEW_PATH / rep["date"]
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f"{rep['id']}.tmp"
        tmp.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(d / f"{rep['id']}.json")
    except Exception as e:
        print(f"[m30] 归档失败: {e}", flush=True)
    with LOCK:
        _REVIEW["items"][rep["id"]] = rep
    c = rep["concl"]
    print(f"[m30] {s['label']}({rep['hm']}) 已生成 · "
          f"涨停{rep['env'].get('limit_up')}家 · 结论{c['level']}({c['score']})"
          f"{' · 数据未齐' if partial else ''}", flush=True)
    return rep


def _review_publish():
    """把时间轴 + 已生成报告写进 STATE（前端只读这里）。"""
    now = datetime.now()
    m = RV.now_min(now)
    tl = []
    for s in RV.SESSIONS:
        if s["id"] in _REVIEW["done"]:
            st = "done"
        elif s["id"] in _REVIEW["skipped"]:
            st = "skipped"
        elif m >= s["cut"]:
            st = "overdue"
        else:
            st = "waiting"
        rep = _REVIEW["items"].get(s["id"]) or {}
        concl = rep.get("concl") or {}
        tl.append({"id": s["id"], "label": s["label"], "hm": s["hm"],
                   "kind": s["kind"], "desc": s["desc"], "status": st,
                   "level": concl.get("level"), "score": concl.get("score"),
                   "gen_hm": rep.get("gen_hm")})
    nxt = next((t for t in tl if t["status"] in ("waiting", "overdue")), None)
    with LOCK:
        STATE["modules"]["m30"] = {
            "title": "市场复盘", "hm": now.strftime("%H:%M:%S"), "date": _dstr(),
            "timeline": tl, "next": nxt,
            "n_done": len(_REVIEW["done"]), "n_skip": len(_REVIEW["skipped"]),
            "items": dict(_REVIEW["items"]), "err": _REVIEW["err"],
            "note": "生成即冻结：每份报告是当时那一刻的截面，不会被后续数据改写",
        }
        STATE["sources"]["m30"] = "tq+em+sina"


def review_loop():
    """m30 调度：到点生成，过期超宽限就跳过（宁可缺一份，不补假数据）。

    重启不重做：启动先从 review_report 表恢复当天已完成的时点。
    跨日清空：日期变了就重置 done/skipped/items。
    """
    while True:
        try:
            now = datetime.now()
            ds = _dstr()
            if _REVIEW["day"] != ds:
                _REVIEW.update({"day": ds, "done": set(), "skipped": set(),
                                "items": {}, "err": None})
                if STORE:
                    for r in STORE.reviews_of(ds):
                        _REVIEW["done"].add(r["sid"])
                        if r.get("report"):
                            _REVIEW["items"][r["sid"]] = r["report"]
                print(f"[m30] {ds} 复盘日切换 · 已恢复 {len(_REVIEW['done'])} 份", flush=True)
            if now.weekday() >= 5:
                _review_publish()
                time.sleep(300)
                continue
            for s, status in RV.due_sessions(RV.now_min(now),
                                             _REVIEW["done"], _REVIEW["skipped"]):
                if status == "skipped":
                    _REVIEW["skipped"].add(s["id"])
                    print(f"[m30] {s['label']}({s['hm']}) 已过期超过 {s['grace']} 分钟，"
                          f"跳过不补做（补出来的是假时点）", flush=True)
                    continue
                # 出报告前先等模块首轮：等服务重启后的第一轮数据，别把 null 冻进报告。
                # 等待期间先发一次时间轴，免得前端定格 —— 等待最多 150 秒，且不计入宽限判定。
                _review_publish()
                ok = _review_wait_ready()
                _review_build(s, partial=not ok)
                _REVIEW["done"].add(s["id"])
            _review_publish()
        except Exception as e:
            _REVIEW["err"] = f"{type(e).__name__}: {e}"
            print(f"[m30] 异常: {_REVIEW['err']}", flush=True)
        time.sleep(20)


# ================= m34 主线跟踪 =================
# 判据全在 theme_track.py（纯计算、可回测、有单测）；这里只做「取数 → 判定 → 落 STATE」。
#
# 回测口径（_probe/backtest_theme.py：143 交易日 / 933 个信号 / 410 个题材）：
#   「企稳待启」= 回调质量达标 + **仍在中轨下方** + 缩量 + 有承接
#        → T+10 超额 +1.12%、胜率 67.1%、随机分位 0%；日截断 8 个后 +1.47%、胜率 70.6%
#   「启动确认」= 已站回中轨 → T+10 −0.76%、胜率 41%，**与随机无异**，只提醒不推荐
#   追「主升」 → T+10 −0.25%、胜率 46%，同样跑输
# 这三条是同一份数据里跑出来的对照，不是偏好。所以页面只把「企稳待启」排成主表。
#
# 取数：410 个题材板指 × 120 日 OHLC + 成交额，**一次** get_market_data（实测 2.2~3.1s）。
# 慢变数据缓存 300s —— 绝不能进 15s 循环（_sector_kline 128 只 × 70 日就要 1.8s）。
_THEME_POOL = {"ts": 0.0, "mtime": 0.0, "data": None}
_THEME_K = {"ts": 0.0, "data": None, "ms": None, "err": None, "day": None}
_THEME_ETF = {"ts": 0.0, "data": None, "err": None, "n": 0}
_THEME_EMAP = {"ts": 0.0, "mtime": 0.0, "data": None}
_THEME_LAST = {"sig_ts": 0.0, "payload": None}
_THEME_SIGLOG = {"data": None, "src": None, "err": None}
_THEME_GROUPS = {"ts": 0.0, "mtime": 0.0, "data": None, "err": None}


def _m34_today():
    return datetime.now().strftime("%Y-%m-%d")


def _m34_hm():
    d = datetime.now()
    return d.hour * 60 + d.minute


def _theme_siglog():
    """信号台账（按数据日）内存副本，首次访问时从盘加载。"""
    if _THEME_SIGLOG["data"] is None:
        p = ROOT / "gator_v2" / "data" / "theme_signal_log.json"
        try:
            doc = json.loads(p.read_text("utf-8"))
            _THEME_SIGLOG["data"] = doc.get("days") or {}
            _THEME_SIGLOG["src"] = doc.get("src") or "live"
        except Exception as e:
            print(f"[m34] 台账读取失败（首轮会重建）: {type(e).__name__}: {e}", flush=True)
            _THEME_SIGLOG["data"] = {}
            _THEME_SIGLOG["src"] = "live"
    return _THEME_SIGLOG["data"]


def _theme_siglog_save(log):
    """原子落盘。失败只留痕不抛——台账是辅助信息，不能因为它打挂主循环。"""
    p = ROOT / "gator_v2" / "data" / "theme_signal_log.json"
    try:
        _atomic_write(p, {"ts": time.time(), "src": _THEME_SIGLOG.get("src") or "live",
                          "n_day": len(log),
                          "n_sig": sum(len(v) for v in log.values()),
                          "days": log})
        _THEME_SIGLOG["err"] = None
    except Exception as e:
        _THEME_SIGLOG["err"] = f"{type(e).__name__}: {e}"
        print(f"[m34] 台账落盘失败: {_THEME_SIGLOG['err']}", flush=True)


def _theme_pool(ttl=1800):
    """题材白名单（410 个），文件变更即时生效。"""
    p = ROOT / "gator_v2" / "data" / "theme_pool.json"
    now = time.time()
    try:
        mt = p.stat().st_mtime
    except Exception:
        mt = 0.0
    if _THEME_POOL["data"] is not None and now - _THEME_POOL["ts"] < ttl \
            and _THEME_POOL["mtime"] == mt:
        return _THEME_POOL["data"]
    try:
        doc = json.loads(p.read_text("utf-8"))
        _THEME_POOL.update({"ts": now, "mtime": mt, "data": doc})
    except Exception as e:
        print(f"[m34] theme_pool 读取失败: {type(e).__name__}: {e}", flush=True)
    return _THEME_POOL["data"] or {"themes": [], "excluded": {}}


def _theme_groups(ttl=1800):
    """主线聚合树（主线 → 方向 → 板块）。文件改了即时生效，不用重启。"""
    p = ROOT / "gator_v2" / "data" / "theme_groups.json"
    now = time.time()
    try:
        mt = p.stat().st_mtime
    except Exception:
        mt = 0.0
    if _THEME_GROUPS["data"] is not None and now - _THEME_GROUPS["ts"] < ttl \
            and _THEME_GROUPS["mtime"] == mt:
        return _THEME_GROUPS["data"]
    try:
        doc = json.loads(p.read_text("utf-8"))
        _THEME_GROUPS.update({"ts": now, "mtime": mt, "data": doc})
    except Exception as e:
        # 归并表缺了不是致命的（页面还能看 410 个原始板块），但必须在日志里留痕，
        # 不能静默变成「主线面板空着」——那会让人以为是没行情。
        print(f"[m34] theme_groups 读取失败: {type(e).__name__}: {e}", flush=True)
        _THEME_GROUPS["err"] = f"{type(e).__name__}: {e}"
    return _THEME_GROUPS["data"] or {"tree": {}, "gaps": [], "codes": {},
                                     "err": _THEME_GROUPS.get("err")}


def _theme_emap(ttl=1800):
    """题材 → ETF 映射。"""
    p = ROOT / "gator_v2" / "data" / "theme_etf_map.json"
    now = time.time()
    try:
        mt = p.stat().st_mtime
    except Exception:
        mt = 0.0
    if _THEME_EMAP["data"] is not None and now - _THEME_EMAP["ts"] < ttl \
            and _THEME_EMAP["mtime"] == mt:
        return _THEME_EMAP["data"]
    try:
        doc = json.loads(p.read_text("utf-8"))
        _THEME_EMAP.update({"ts": now, "mtime": mt, "data": doc})
    except Exception as e:
        print(f"[m34] theme_etf_map 读取失败: {type(e).__name__}: {e}", flush=True)
    return _THEME_EMAP["data"] or {"map": {}}


def _theme_kline(ttl=300, count=120):
    """410 个题材板指的 120 日 OHLC + 成交额（亿元）。失败保留上一轮并留痕。

    **按索引对齐取字段**，不能学 `_sector_kline` 的 `col.dropna().values`：
    各板块历史长度不同（实测 85~278 根，按索引并集 NaN 填充），dropna 后长度不等，
    那种写法会静默退回 Close —— 表现为 OHLC 全是收盘价、承接项永远算 0.5，
    而且不报错（2026-11-03 实测确认）。
    """
    now = time.time()
    if _THEME_K["data"] and now - _THEME_K["ts"] < ttl:
        return _THEME_K["data"]
    if not TQ_OK:
        _THEME_K["err"] = "TQ 未就绪"
        return _THEME_K["data"]
    themes = (_theme_pool() or {}).get("themes") or []
    codes = [t["code"] for t in themes]
    if not codes:
        _THEME_K["err"] = "题材池为空"
        return _THEME_K["data"]
    t0 = time.time()
    try:
        md = _tq_call(tq.get_market_data,
                      field_list=["Open", "High", "Low", "Close", "Amount"],
                      stock_list=codes, count=count, period="1d",
                      dividend_type="none") or {}
    except Exception as e:
        _THEME_K["err"] = f"{type(e).__name__}: {e}"
        print(f"[m34] 题材日K失败: {_THEME_K['err']}", flush=True)
        return _THEME_K["data"]
    cl = md.get("Close")
    if cl is None or getattr(cl, "empty", True):
        _THEME_K["err"] = "题材日K为空"
        return _THEME_K["data"]
    idx = cl.index
    di = [t.strftime("%Y-%m-%d") for t in idx]
    out, bad = {}, 0
    for t in themes:
        c = t["code"]
        if c not in getattr(cl, "columns", []):
            continue
        col = cl[c]
        mask = col.notna().values
        if mask.sum() < 60:
            continue
        _n = int(mask.sum())

        def _get(fld):
            df = md.get(fld)
            if df is None or c not in getattr(df, "columns", []):
                return None
            arr = df[c].reindex(idx).values
            v = []
            for x, keep in zip(arr, mask):
                if not keep:
                    continue
                if x != x:            # NaN
                    return None
                v.append(float(x))
            return v if len(v) == _n else None

        cc = [float(x) for x, keep in zip(col.values, mask) if keep]
        oo, hh, ll, aa = _get("Open"), _get("High"), _get("Low"), _get("Amount")
        if oo is None or hh is None or ll is None:
            bad += 1
            oo, hh, ll = cc, cc, cc     # 退化也要保持等长，绝不错位
        ds = [di[i] for i in range(len(di)) if mask[i]]
        # 盘前 TQ 会给每个板块建一根 close=0 的空根，不剔会把涨幅算成 −100%
        while cc and cc[-1] <= 0:
            cc = cc[:-1]
            oo, hh, ll = oo[:-1], hh[:-1], ll[:-1]
            if aa:
                aa = aa[:-1]
            ds = ds[:-1]
        # 盘中**必须剔掉今日未完成的那根**：盘中成交额是半天的，回调段均额被低估
        # → vol_ratio 假缩量 → 假「缩量承接」信号。回测口径是「完整 bar 判定 + T+1 收盘入场」，
        # 所以生产也只能用完整 bar（信号天然滞后一根，这是方法本身的，不是缺陷）。
        if ds and ds[-1] == _m34_today() and _m34_hm() < 15 * 60 + 5:
            cc = cc[:-1]
            oo, hh, ll = oo[:-1], hh[:-1], ll[:-1]
            if aa:
                aa = aa[:-1]
            ds = ds[:-1]
        if len(cc) < 60:
            continue
        out[c] = {"name": t["name"], "kind": t["kind"], "dates": ds,
                  "o": oo, "h": hh, "l": ll, "c": cc,
                  "a": [round(x / 1e4, 4) for x in aa] if aa else None}
    _THEME_K.update({"ts": now, "data": out, "err": None if out else "无有效题材K线",
                     "ms": round((time.time() - t0) * 1000),
                     "day": (next(iter(out.values()))["dates"][-1] if out else None)})
    if bad:
        print(f"[m34] {bad} 个题材 OHLC 字段缺失，已退化用收盘价", flush=True)
    print(f"[m34] 题材日K {len(out)}/{len(codes)} 只 {_THEME_K['ms']}ms "
          f"末日={_THEME_K['day']}", flush=True)
    return out


def _theme_etf_kline(codes, ttl=300, count=120):
    """映射到的 ETF 的 120 日 Close + Amount（给 etf_align 用）。"""
    now = time.time()
    if _THEME_ETF["data"] and now - _THEME_ETF["ts"] < ttl \
            and _THEME_ETF.get("codes") == codes:
        return _THEME_ETF["data"]
    if not codes or not TQ_OK:
        return _THEME_ETF["data"] or {}
    try:
        md = _tq_call(tq.get_market_data,
                      field_list=["Close", "Amount"],
                      stock_list=[_etf_tqc(c) for c in codes], count=count,
                      period="1d", dividend_type="none") or {}
    except Exception as e:
        _THEME_ETF["err"] = f"{type(e).__name__}: {e}"
        print(f"[m34] ETF 日K失败: {_THEME_ETF['err']}", flush=True)
        return _THEME_ETF["data"] or {}
    cl, am = md.get("Close"), md.get("Amount")
    out = {}
    if cl is not None and not getattr(cl, "empty", True):
        idx = cl.index
        for c6 in codes:
            tc = _etf_tqc(c6)
            if tc not in getattr(cl, "columns", []):
                continue
            col = cl[tc]
            mask = col.notna().values
            if mask.sum() < 30:
                continue
            cc = [float(x) for x, keep in zip(col.values, mask) if keep]
            aa = None
            if am is not None and tc in getattr(am, "columns", []):
                arr = am[tc].reindex(idx).values
                v = [float(x) for x, keep in zip(arr, mask) if keep and x == x]
                aa = [round(x / 1e4, 4) for x in v] if len(v) == len(cc) else None
            while cc and cc[-1] <= 0:
                cc = cc[:-1]
                if aa:
                    aa = aa[:-1]
            if len(cc) >= 30:
                out[c6] = {"c": cc, "a": aa}
    _THEME_ETF.update({"ts": now, "data": out, "err": None, "n": len(out),
                       "codes": codes})
    return out


def theme_loop():
    """主线跟踪：每 5 分钟（盘中）/ 15 分钟（其余）重算一轮。"""
    from gator_v2 import theme_track as TT_
    while True:
        hm = datetime.now().hour * 60 + datetime.now().minute
        try:
            pool = _theme_pool() or {}
            kmap = _theme_kline(ttl=300)
            emap = (_theme_emap() or {}).get("map") or {}
            if kmap:
                rows, phases, full = [], {}, {}
                for code, r in kmap.items():
                    a = TT_.analyze(r["name"], r["dates"], r["c"], r["o"], r["h"],
                                    r["l"], r["a"], code)
                    if a.get("insufficient"):
                        continue
                    ph = a["stage"]["phase"]
                    phases[ph] = phases.get(ph, 0) + 1
                    m, q = a["metrics"], a["quality"]
                    rows.append({"code": code, "name": r["name"], "kind": r["kind"],
                                 "phase": ph, "wave": a["wave_n"],
                                 "score": q.get("score"), "vs_ma20": m.get("vs_ma20"),
                                 "pct5": m.get("pct5"), "pct20": m.get("pct20"),
                                 "amt_ratio": m.get("amt_ratio"),
                                 "dd": m.get("dd_from_high")})
                    full[code] = a
                # 轮动矩阵（四象限只吃 5 日动量 × 量能比）
                rot = TT_.rotation(rows)
                # 信号：只取左侧「企稳待启」，按质量分截断
                sig = [r for r in rows if r["phase"] == "企稳待启"
                       and r["score"] is not None]
                sig.sort(key=lambda x: -x["score"])
                sig = sig[:TT_.MAX_SIGNAL_PER_DAY]
                # 信号台账（按**数据日**落，幂等）+ 追踪统计
                log = _theme_siglog()
                if TT_.siglog_update(log, _THEME_K["day"], sig):
                    _theme_siglog_save(log)
                tracking = TT_.track_signals(
                    log, {c: {"dates": r["dates"], "c": r["c"]} for c, r in kmap.items()},
                    limit=40)
                # 主线聚合（主线 → 方向 → 板块）：语义归并在 data/theme_groups.json，
                # 这里把每个方向/主线合成等权指数，再走同一套 analyze。
                # 归并表读失败时 ml 为空、grp["err"] 有值 —— 页面照实说，不假装「今天没主线」。
                grp = _theme_groups() or {}
                by_name = {r["name"]: dict(r, name=r["name"]) for r in kmap.values()}
                codes = grp.get("codes") or {}
                try:
                    ml = _TG.build(grp.get("tree") or {}, by_name, TT_.analyze,
                                   lambda n: codes.get(n))
                except Exception as ge:
                    ml = []
                    grp = dict(grp, err=f"聚合计算失败: {type(ge).__name__}: {ge}")
                    print(f"[m34] 主线聚合失败: {type(ge).__name__}: {ge}", flush=True)
                # ETF 复核：**全部已映射标的**都取，不等「有信号才取」——
                # 否则信号为 0 的那天 etf_ok 恒为 0，界面上分不清「没有信号」和「ETF 源挂了」。
                etf_codes = sorted({str(e.get("code"))
                                    for v in emap.values()
                                    for e in (v.get("etfs") or []) if e.get("code")})
                ek = _theme_etf_kline(etf_codes)
                sig_out = []
                for r in sig:
                    a = full[r["code"]]
                    mm = dict(r)
                    mm["stage"] = a["stage"]
                    mm["quality"] = a["quality"]
                    mm["legs"] = a["legs"]
                    mm["marks"] = a["marks"]
                    mm["metrics"] = a["metrics"]
                    mm["state"] = a["state"]
                    em = emap.get(r["code"]) or {}
                    lst = em.get("etfs") or []
                    mm["etf"] = None
                    if lst:
                        e0 = lst[0]
                        ec = str(e0.get("code"))
                        k = ek.get(ec)
                        if k and len(k["c"]) >= 25:
                            em_metrics = TT_.metrics(k["c"], k["a"])
                            al = TT_.etf_align(a["metrics"], em_metrics, r["phase"])
                            mm["etf"] = {"code": ec, "name": e0.get("why") or "",
                                         "src": em.get("src"), "others": lst[1:],
                                         "align": al["align"], "why": al["why"],
                                         "metrics": em_metrics}
                        else:
                            mm["etf"] = {"code": ec, "name": e0.get("why") or "",
                                         "src": em.get("src"), "align": None,
                                         "why": "ETF 行情未取到"}
                    else:
                        mm["etf"] = {"code": None, "align": None,
                                     "why": em.get("note") or "无对应ETF"}
                    mm["track"] = (tracking.get("meta") or {}).get(r["code"])
                    sig_out.append(mm)
                payload = {
                    "title": "主线跟踪", "hm": datetime.now().strftime("%H:%M:%S"),
                    "day": _THEME_K["day"], "ms": _THEME_K["ms"],
                    "n_theme": len(rows), "phases": phases,
                    "signals": sig_out,
                    "rotation": rot,
                    "tracking": tracking,
                    "mainlines": ml,
                    "n_main": len(ml),
                    "n_dir": sum(len(x.get("dirs") or []) for x in ml),
                    "gaps": grp.get("gaps") or [],
                    "policy": grp.get("policy") or {},
                    "group_err": grp.get("err"),
                    "rows": sorted(rows, key=lambda x: -(x["score"] or -1)),
                    "pool_excluded": pool.get("excluded") or {},
                    "etf_cover": sum(1 for v in emap.values() if v.get("etfs")),
                    "etf_ok": _THEME_ETF.get("n") or 0,
                    "note": ("信号=回调质量达标且仍在中轨下方的左侧位置；"
                             "回测 T+10 超额 +1.12%、胜率 67%（143 交易日）。"
                             "只做状态跟踪，不构成买卖建议"),
                }
                with LOCK:
                    STATE["modules"]["m34"] = payload
                    STATE["sources"]["m34"] = "tq"
                _THEME_LAST.update({"sig_ts": time.time(), "payload": payload})
        except Exception as e:
            _THEME_K["err"] = f"{type(e).__name__}: {e}"
            print(f"[m34] 异常: {_THEME_K['err']}", flush=True)
        time.sleep(300 if 555 <= hm <= 900 else 900)


# ================================================================ m35 选股跟踪
# 「第一波不好做、第二波好做」不是感觉，是可以回测的（方案 docs/选股跟踪_专家小组方案_v1.md）：
#   第1波 T+10 超额 −1.68%/胜率 27%，第2波 +0.25%/54%，加上「上一腿≥10% + 回调≤15%」后 +1.91%/70%。
# 「找龙头」这一问的答案反直觉：首波涨幅最大≈随机，成交额占比最高是**反指**（−0.72%/39%）。
# 所以这个模块不推单只龙头，做的是「板块内排除尾部 + 等权 3~5 只」。
_PICK = {"k": {"ts": 0.0, "codes": None, "data": None},
         "mem": {"ts": 0.0, "data": {}},
         "names": {}, "ms": None, "err": None}
_PICK_LOG = {"data": None}
_PICK_HIST = {"mtime": None, "doc": None}
MAX_PICK_BOARDS = 6          # 一轮最多几个候选板块：取数成本卡在这里
_PICK_NSAVE = 60
_PICK_HIST_ROWS = 160        # 页面台账最多回传多少行（全量几百行，30s 轮询扛不住）


def _pick_log_path():
    return ROOT / "gator_v2" / "data" / "pick_signal_log.json"


def _pick_log():
    """信号台账（按数据日）。读失败留痕不静默——台账缺了页面还能看当日候选，但不能假装「历史没信号过」。"""
    if _PICK_LOG["data"] is None:
        try:
            doc = json.loads(_pick_log_path().read_text("utf-8"))
            _PICK_LOG["data"] = doc.get("days") or {}
        except FileNotFoundError:
            _PICK_LOG["data"] = {}
        except Exception as e:
            print(f"[m35] 台账读取失败（按空处理）: {type(e).__name__}: {e}", flush=True)
            _PICK_LOG["data"] = {}
    return _PICK_LOG["data"]


def _pick_log_save(log):
    p = _pick_log_path()
    tmp = p.with_suffix(".tmp")
    for _ in range(3):                       # 原子写要重试（WinError 5 踩过）
        try:
            tmp.write_text(json.dumps({"src": "live", "days": log}, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, p)
            return True
        except Exception:
            time.sleep(0.05)
    print("[m35] 台账落盘失败（下一轮再试）", flush=True)
    return False


def _pick_rules():
    """m35 判定口径（页面「口径与边界」直接读它）。

    集中一处的原因：波次口径在 v5.8 改过一次（zigzag 数腿 → 止跌点+中继合并+趋势闸门），
    当时 rules 在「失败占位」和「成功 payload」里各写了一份，页面文案又单独写了一份，
    三份口径不同步就会让页面讲的和代码做的不是一回事。
    """
    from gator_v2 import pick as PK
    return {"prev_min": PK.PREV_MIN, "strong_min": PK.STRONG_MIN,
            "pb_max": PK.PB_MAX, "max_age": PK.MAX_AGE,
            "chase_max": PK.CHASE_MAX, "keep": PK.KEEP, "zag": PK.ZAG,
            "merge_pb": PK.MERGE_PB, "cycle_drop": PK.CYCLE_DROP,
            "cycle_lb": PK.CYCLE_LB, "confirm": PK.CONFIRM,
            "stage": [PK.STAGE_MIN, PK.STAGE_MAX]}


def _pick_hist():
    """历史回补台账（离线 `pick_backfill.py` 产出）→ 页面用的紧凑结构。

    为什么要离线：4 年 × 410 板块 × 上千只成分股的回算要几分钟，不能塞进 5 分钟循环；
    线上只做「当日增量」，历史一次性回补好读文件。

    紧凑化是必须的：全量 263 行 × 5 只票的完整字段约 290KB，30 秒轮询一次扛不住，
    所以台账只回传「看得懂一行」的字段（波次/首波/回调/入选/组合 T+5T+10/至今）。
    """
    p = ROOT / "gator_v2" / "data" / "pick_backfill.json"
    try:
        mt = p.stat().st_mtime
    except FileNotFoundError:
        return None
    if _PICK_HIST["doc"] is not None and _PICK_HIST["mtime"] == mt:
        return _PICK_HIST["doc"]
    try:
        doc = json.loads(p.read_text("utf-8"))
    except Exception as e:
        print(f"[m35] 回补文件读取失败: {type(e).__name__}: {e}", flush=True)
        return _PICK_HIST["doc"]
    rows = []
    for r in (doc.get("rows") or [])[-_PICK_HIST_ROWS:]:
        rows.append({
            "day": r.get("day"), "board": r.get("board"), "name": r.get("name"),
            "main": r.get("main"), "dir": r.get("dir"),
            "leg": r.get("leg"), "pg": r.get("prev_gain"), "pb": r.get("pullback"),
            "rl": r.get("relay"), "cd": r.get("cycle_day"), "td": r.get("trend"),
            "tag": r.get("strong_tag"), "n": r.get("n"),
            "c5": r.get("cr5"), "c10": r.get("cr10"), "cx": r.get("cx"),
            "b10": r.get("br10"),
            "picks": [{"n": x.get("name") or x.get("code"), "px": x.get("px"),
                       "r10": x.get("r10")} for x in (r.get("picks") or [])],
        })
    # 结合主线引擎：把每条主线**当前**处在哪个阶段挂上来，
    # 这样「历史信号表现」和「这条线现在还能不能做」能在一张表里对读。
    cur = {}
    with LOCK:
        m34 = (STATE["modules"].get("m34") or {})
    for ml in (m34.get("mainlines") or []):
        ds = [d for d in (ml.get("dirs") or []) if d.get("ok")]
        cs = [d.get("score") or 0 for d in ds]
        cur[ml.get("name")] = {
            "phase": (max(ds, key=lambda d: d.get("score") or 0).get("phase") if ds else None),
            "score": round(max(cs), 1) if cs else None,
            "n_dir": ml.get("n_dir_ok") or 0,
        }
    for a in (doc.get("agg", {}).get("by_main") or []):
        c = cur.get(a.get("main")) or {}
        a["cur_phase"] = c.get("phase")
        a["cur_score"] = c.get("score")
        a["near"] = (doc.get("near_by_main") or {}).get(a.get("main"))
    # 主线观察里有、但历史上一条合格信号都没有的线，也要出现（否则「没有」和「没这条线」同形）
    have = {a.get("main") for a in (doc.get("agg", {}).get("by_main") or [])}
    for m, nm in (doc.get("near_by_main") or {}).items():
        if m in have:
            continue
        c = cur.get(m) or {}
        (doc.setdefault("agg", {}).setdefault("by_main", [])).append(
            {"main": m, "n": 0, "boards": 0, "first_day": None, "last_day": None,
             "cur_phase": c.get("phase"), "cur_score": c.get("score"), "near": nm})
    out = {
        "meta": {"asof": doc.get("asof"), "win": doc.get("win"), "bars": doc.get("bars"),
                 "cal0": (doc.get("cal") or {}).get("d0"),
                 "cal1": (doc.get("cal") or {}).get("d1"),
                 "n_sec": doc.get("n_sec"), "n_sig": doc.get("n_sig"),
                 "n_rows": doc.get("n_rows"), "ver": doc.get("ver"),
                 "stage": doc.get("stage") or [2, 4]},
        "agg": doc.get("agg"), "rows": rows,
        "n_rows_shown": len(rows),
    }
    _PICK_HIST.update({"mtime": mt, "doc": out})
    return out


def _pick_meta():
    """板块代码 → {name, main, dir}，用于给候选挂主线归属（和 /theme 的主线表同名，便于对照）。"""
    grp = _theme_groups() or {}
    codes = grp.get("codes") or {}
    tree = grp.get("tree") or {}
    out = {}
    for main, dirs in tree.items():
        for d, names in dirs.items():
            for n in names:
                c = codes.get(n)
                if c:
                    out[c] = {"name": n, "main": main, "dir": d}
    return out


def _pick_members(codes, ttl=900):
    """板块成分股（只对候选板块取，实测 ~15ms/板块）。"""
    now = time.time()
    if _PICK["mem"]["data"] and now - _PICK["mem"]["ts"] < ttl \
            and set(codes) <= set(_PICK["mem"]["data"]):
        return _PICK["mem"]["data"]
    out = {}
    for c in codes:
        try:
            out[c] = [m for m in (_tq_call(tq.get_stock_list_in_sector, c, 0) or [])
                      if isinstance(m, str) and len(m) == 9]
        except Exception as e:
            print(f"[m35] 成分取数失败 {c}: {type(e).__name__}: {e}", flush=True)
            out[c] = []
    if out:
        _PICK["mem"].update({"ts": now, "data": out})
    return out


def _pick_stock_k(codes, ttl=300, count=120):
    """候选成分股 120 日 Close+Amount（一次批量）。实测 500 只 ~15s，只对候选取。"""
    now = time.time()
    key = tuple(sorted(codes))
    if _PICK["k"]["data"] and now - _PICK["k"]["ts"] < ttl and _PICK["k"]["codes"] == key:
        return _PICK["k"]["data"]
    t0 = time.time()
    try:
        md = _tq_call(tq.get_market_data, field_list=["Close", "Amount"],
                      stock_list=list(key), count=count, period="1d",
                      dividend_type="none") or {}
    except Exception as e:
        _PICK["err"] = f"个股K失败 {type(e).__name__}: {e}"
        print(f"[m35] {_PICK['err']}", flush=True)
        return _PICK["k"]["data"] or {}
    cl = md.get("Close")
    if cl is None or getattr(cl, "empty", True):
        _PICK["err"] = "个股K为空"
        return {}
    idx = cl.index
    dates = [t.strftime("%Y-%m-%d") for t in idx]
    cols = set(getattr(cl, "columns", []))
    amt = md.get("Amount")
    out = {}
    for s in key:
        if s not in cols:
            continue
        col = cl[s]
        mask = col.notna().values
        n = int(mask.sum())
        if n < 60:
            continue
        c = [float(x) for x, keep in zip(col.values, mask) if keep]
        ds = [dates[i] for i in range(len(dates)) if mask[i]]
        a = None
        if amt is not None and s in getattr(amt, "columns", []):
            arr = amt[s].reindex(idx).values
            v = [float(x) for x, keep in zip(arr, mask) if keep]
            a = v if len(v) == n else None
        # 与 m34 同一口径：盘中剔掉今日未完成的那根，否则「入场至今」混进半天行情，
        # 组合收益会和板块口径对不上（板块那边已经剔了）。
        if ds and ds[-1] == _m34_today() and _m34_hm() < 15 * 60 + 5:
            c, ds = c[:-1], ds[:-1]
            if a:
                a = a[:-1]
        if len(c) < 60:
            continue
        out[s] = {"dates": ds, "c": c, "a": a}
    _PICK["ms"] = round((time.time() - t0) * 1000)
    _PICK["k"].update({"ts": now, "codes": key, "data": out})
    return out


def _pick_name(code):
    """个股名称（get_stock_info）。名称是静态数据，落内存缓存，取不到就用代码兜底。"""
    if code in _PICK["names"]:
        return _PICK["names"][code]
    nm = None
    try:
        info = _tq_call(tq.get_stock_info, code) or {}
        nm = info.get("Name")
    except Exception:
        nm = None
    _PICK["names"][code] = nm or code
    return _PICK["names"][code]


def _pick_board(nm, k, sig):
    """单个候选板块的入账结构（台账用）。"""
    return {"board": nm, "name": k.get("name"), "sig_day": sig["ci_day"],
            "prev_gain": sig["prev_gain"], "pullback": sig["pullback"]}


def _pick_publish_err(msg):
    """把失败原因写进 STATE，让页面能区分「首轮还没跑完」和「跑挂了」。

    已有上一轮好数据时**不清空**，只挂错误标记（保留可看的旧候选 + 显式报错），
    否则一次网络抖动就把整页清空，比不报错更糟。
    """
    from gator_v2 import pick as PK
    now = datetime.now().strftime("%H:%M:%S")
    with LOCK:
        old = STATE["modules"].get("m35") or {}
        if old.get("boards") or old.get("track"):
            old = dict(old)
            old["err"] = msg
            old["err_hm"] = now
            STATE["modules"]["m35"] = old
            return
        STATE["modules"]["m35"] = {
            "title": "选股跟踪", "hm": now, "day": _THEME_K.get("day"),
            "ms": 0, "n_sec": 0, "n_sig_all": 0, "n_cand": 0, "n_stock": 0,
            "boards": [], "track": [], "err": msg, "err_hm": now,
            "rules": _pick_rules(),
            "note": "",
        }


def pick_loop():
    """选股跟踪：每 5 分钟（盘中）/ 15 分钟（其余）。

    数据链：`_theme_kline`（410 板块 120 日，已缓存）→ `PK.sec_signal` 判第二波
            → 只对候选板块取成分 + 一次批量取个股 K → `PK.build` 选股
    这条链刻意**不碰 15s 主循环**：个股 K 一次 8~15s，塞进去会把整轮拖垮。
    """
    from gator_v2 import pick as PK
    while True:
        hm = datetime.now().hour * 60 + datetime.now().minute
        t0 = time.time()
        try:
            kmap = _theme_kline(ttl=300) or {}
            meta = _pick_meta()
            if not kmap:
                _PICK["err"] = "板块K未就绪"
                _pick_publish_err("板块K未就绪（等 m34 首轮题材日K，通常 10~20s）")
                time.sleep(20)
                continue
            sigs = []
            for code, k in kmap.items():
                try:
                    s = PK.sec_signal(k["c"], k["dates"])
                except Exception:
                    s = None
                if s:
                    sigs.append((code, k, s))
            # 强信号优先，其次首波力度；超过上限就截断（取数成本）
            sigs.sort(key=lambda x: (not x[2]["strong"], -(x[2]["prev_gain"] or 0)))
            n_all = len(sigs)
            sigs = sigs[:MAX_PICK_BOARDS]
            members = _pick_members([c for c, _k, _s in sigs]) if sigs else {}
            allst = sorted({m for v in members.values() for m in v})
            kd = _pick_stock_k(allst) if allst else {}
            secs = {}
            for code, k, s in sigs:
                secs[code] = {"name": k.get("name"), "dates": k["dates"], "c": k["c"], "sig": s}
            boards = PK.build(secs, kd, lambda b: members.get(b) or [],
                              lambda b: (meta.get(b) or {}).get("name") or b,
                              meta_of=meta) if secs else []
            # 名称补齐 + 当前价（只对入选的票，调用量小）
            for b in boards:
                for p in b["picks"] + b.get("excluded", []):
                    p["name"] = _pick_name(p["code"]) if p.get("code") else p.get("name")
            # 台账：按数据日幂等写（同一数据日内容不变就不重写）
            log = _pick_log()
            day = _THEME_K.get("day")
            changed = False
            if day and boards:
                recs = [{"board": b["board"], "name": b["name"], "main": b.get("main"),
                         "picks": [{"code": p["code"], "name": p["name"], "px": p.get("px")}
                                   for p in b["picks"]]} for b in boards if b["picks"]]
                old = log.get(day)
                key = [(x["board"], [(p["code"], p.get("px")) for p in x.get("picks") or []])
                       for x in (old or [])]
                new = [(x["board"], [(p["code"], p.get("px")) for p in x["picks"]]) for x in recs]
                if key != new:
                    log[day] = recs
                    for d in sorted(log)[:-120]:
                        log.pop(d, None)
                    changed = _pick_log_save(log)
            cur = {}
            for b in boards:
                for p in b["picks"]:
                    cur[p["code"]] = p.get("now")
            tr = PK.track(log, {c: {"dates": k["dates"], "c": k["c"]} for c, k in kmap.items()},
                          cur_px=cur)
            payload = {
                "title": "选股跟踪", "hm": datetime.now().strftime("%H:%M:%S"),
                "day": day, "ms": round((time.time() - t0) * 1000),
                "n_sec": len(kmap), "n_sig_all": n_all, "n_cand": len(boards),
                "n_stock": len(allst),
                "boards": boards, "track": tr,
                "hist": _pick_hist(),
                "rules": _pick_rules(),
                "err": _PICK["err"],
                "note": ("「第几波」先定本轮止跌点（创60日新低+相对250日高点跌≥15%，"
                         "反弹6%确认、不再破低），从止跌点数波；相邻波回调不足10%算上涨中继、并进上一波。"
                         "下跌趋势（现价与MA60/MA120、MA60斜率、距250日高点回撤四项投票≤−2）直接不出信号。"
                         "组合等权3~5只、排除板块内尾部，不推单只龙头（实测首波涨幅最大≈随机、额占比最高是反指）。"
                         "不构成买卖建议"),
            }
            with LOCK:
                _PICK["err"] = None          # 本轮成功 → 清掉上一轮的错误，否则页面永远挂着旧报错
                payload["err"] = None
                payload["err_hm"] = None
                STATE["modules"]["m35"] = payload
                STATE["sources"]["m35"] = "tq"
        except Exception as e:
            _PICK["err"] = f"{type(e).__name__}: {e}"
            print(f"[m35] 异常: {_PICK['err']}", flush=True)
            # 失败也要露出界面：否则页面永远显示「m35 尚未产出」，分不清是慢还是挂
            _pick_publish_err(_PICK["err"])
        time.sleep(300 if 555 <= hm <= 900 else 900)


# ============================================================ m36 主线内部结构
# 用户原话：「主线肯定是有强势股 然后开始扩散 有龙头 龙1 龙2 …观察资金流入情况…
#   判断领涨股的市值 是大票领涨还是小票领涨 扫面板内成分股…判断和指数的共振情况
#   还有银行是个反向指标银行涨基本没好事 可以和银行的 ETF 或者板指进行比较」
# 这一层回答「线里面发生了什么」，m34 只看指数、m35 只看波次，都看不到内部。
_ML_IDX = {"ts": 0.0, "data": None, "err": None}
_ML_MEMBER = {"ts": 0.0, "data": {}, "drop": {}}   # 成分股缓存（1h，成分股变动慢）
# 个股**日级基准**（20/60 日涨幅的基价 + 5 日均额）：一天只算一次，落盘复用。
# 为什么必须日级：批量 K 线 5580 只 × 65 根 = 约 18s（分 8 块），塞不进任何一轮循环；
# 而它一天只变一次（除权除息），盘中没有任何理由重算。
_ML_BASE = {"day": None, "data": {}, "bar_day": None, "ts": 0.0,
            "err": None, "ms": 0, "n": 0}
_ML_BASE_F = ROOT / "gator_v2" / "data" / "ml_base.json"
_ML_BASE_V = 3                             # 基准口径版本（改判据就 +1，旧文件自动失效）
_ML_PER_BOARD = 0                          # 每板块取多少只成分股（0=不限；快照链路已零成本）
_ML_SUB = 0.85                             # 包含度 >85% 判为泛化板（见 _ml_drop_generic）
_ML_IDX_CODES = {"sh": "999999.SH", "cy": "399006.SZ"}
_ML_BANK_CODES = ["881386.SH", "881389.SH"]   # 全国性银行 + 地方性银行


def _ml_index(ttl=300):
    """上证 / 创业板 日 K（给共振用）。失败保留上一轮并留痕。"""
    now = time.time()
    if _ML_IDX["data"] and now - _ML_IDX["ts"] < ttl:
        return _ML_IDX["data"]
    if not TQ_OK:
        _ML_IDX["err"] = "TQ 未就绪"
        return _ML_IDX["data"]
    try:
        md = _tq_call(tq.get_market_data, field_list=["Close"],
                      stock_list=list(_ML_IDX_CODES.values()), count=260,
                      period="1d", dividend_type="none") or {}
    except Exception as e:
        _ML_IDX["err"] = f"{type(e).__name__}: {e}"
        print(f"[m36] 指数日K失败: {_ML_IDX['err']}", flush=True)
        return _ML_IDX["data"]
    cl = md.get("Close")
    if cl is None or getattr(cl, "empty", True):
        _ML_IDX["err"] = "指数日K为空"
        return _ML_IDX["data"]
    out = {}
    for k, code in _ML_IDX_CODES.items():
        if code in getattr(cl, "columns", []):
            col = cl[code]
            mask = col.notna().values
            v = [float(x) for x, kp in zip(col.values, mask) if kp]
            if len(v) >= 30:
                out[k] = v
    _ML_IDX.update({"ts": now, "data": out or None,
                    "err": None if out else "无有效指数K线"})
    return _ML_IDX["data"]


def _ml_members(code, ttl=3600):
    """板块成分股（1h 缓存）。取不到返回空列表，**不猜**。"""
    now = time.time()
    cache = _ML_MEMBER["data"]
    if now - _ML_MEMBER["ts"] > ttl:
        cache.clear()
        _ML_MEMBER["drop"] = {}      # 成分股换了，泛化板判定必须跟着重算
        _ML_MEMBER["ts"] = now
    if code in cache:
        return cache[code]
    if not TQ_OK:
        return []
    try:
        r = _tq_call(tq.get_stock_list_in_sector, code, 0) or []
    except Exception:
        r = []
    out = [m for m in r if isinstance(m, str) and len(m) == 9]
    cache[code] = out
    return out


def _ml_drop_generic(main, pairs):
    """同主线内的**泛化板**剔除：若 A 的成分几乎完全包含 B，A 就是 B 的放宽版。

    为什么必须剔：机器人主线同时挂着「机器人概念(1229 只)」和「人形机器人(488 只)」，
    前者是后者加一堆不相干的票。宽松板里的「涨最猛的票」几乎总是妖股
    （实测凡拓数创 +111% 因此当上了机器人/通信/AI应用三条线的龙一），
    那不是「这条线有龙头」，那是「这个大筐里有只妖股」。

    判据用**包含度**（|A∩B| / |B| > 85%）而不是成分数阈值：
    阈值是拍脑袋，包含度是可验证的事实——「人形机器人 ⊂ 机器人概念」能直接数出来。
    全市场 385 个板块里实测剔除 36 个，最有代表性的是：
    人工智能(1076) ⊃ AI智能体 · 芯片(935) ⊃ 半导体 · 消费电子概念(521) ⊃ 消费电子。
    """
    key = (main, tuple(n for n, _ in pairs))
    cache = _ML_MEMBER.setdefault("drop", {})
    if key in cache:
        return cache[key]
    members = {n: set(c) for n, c in pairs}
    sizes = {n: len(v) for n, v in members.items()}
    drop = set()
    for n1 in members:
        for n2 in members:
            if n1 == n2 or sizes[n2] >= sizes[n1]:
                continue
            if len(members[n1] & members[n2]) / max(1, sizes[n2]) > _ML_SUB:
                drop.add(n1)
                break
    cache[key] = drop
    return drop


def _ml_bank(kmap):
    """银行合成指数（等权归一化，从已缓存的板指里取，零额外请求）。"""
    from gator_v2 import mainline as MLm
    return MLm.synth_index([kmap[c]["c"] for c in _ML_BANK_CODES
                            if c in kmap and kmap[c].get("c")])


def _ml_codes():
    """全部主线板块的成分股（去重）。这是 m36 的「扫描面」。"""
    grp = _theme_groups() or {}
    out = []
    for _n, c in (grp.get("codes") or {}).items():
        out.extend(_ml_members(c))
    return list(dict.fromkeys(out))


def _ml_base_load(day):
    """读当日基准快照（重启后不用再花 18s 重算）。日期或**口径版本**不符一律不用。

    口径版本（_ML_BASE_V）用来作废旧文件：v1 用「昨收/21根前收盘 > 30%」判除权，
    把 298 只强势股（正好是龙一龙二）误剔了；换判据后旧文件必须失效，
    否则升级当天看起来「一切正常」，实际用的是错数据。
    """
    try:
        doc = json.loads(_ML_BASE_F.read_text("utf-8"))
    except Exception:
        return False
    if doc.get("day") != day or doc.get("v") != _ML_BASE_V or not doc.get("data"):
        return False
    _ML_BASE.update({"day": day, "data": doc["data"],
                     "bar_day": doc.get("bar_day"), "ts": time.time(),
                     "err": None, "ms": 0, "n": len(doc["data"])})
    print(f"[m36] 基准从磁盘恢复 {len(doc['data'])} 只（{day}，K线末根 {doc.get('bar_day')}）",
          flush=True)
    return True


def _ml_base_build(count=65, chunk=700):
    """构建个股日级基准：{code: {"p20","p60","amt5"}}，分块 + 让锁 + 落盘。

    **只算收盘价基价，不含今日**——盘中「今日涨幅」从新浪快照拿实时值，
    这里只提供分母。「20 日涨幅」= 末根 / 倒数第 21 根 − 1，与末根是今天是昨天无关。

    分块取（700 只/块，实测 2.2s）而不是一次 5580 只（9.5~18s）：
    `_tq_call` 是全局互斥锁，一次占满会把 15s 主循环堵出可观测的卡顿。
    """
    from gator_v2 import mainline as MLm
    day = _dstr()
    if _ML_BASE["day"] == day and _ML_BASE["data"]:
        return _ML_BASE["data"]
    if _ml_base_load(day):
        return _ML_BASE["data"]
    if not TQ_OK:
        _ML_BASE["err"] = "TQ 未就绪"
        return _ML_BASE["data"]
    codes = _ml_codes()
    if not codes:
        _ML_BASE["err"] = "成分股为空"
        return _ML_BASE["data"]
    t0 = time.time()
    out, bar_day = {}, None
    try:
        for i in range(0, len(codes), chunk):
            part = codes[i:i + chunk]
            md = _tq_call(tq.get_market_data, field_list=["Close", "Amount"],
                          stock_list=part, count=count, period="1d",
                          dividend_type="none") or {}
            cl, am = md.get("Close"), md.get("Amount")
            if cl is None or getattr(cl, "empty", True):
                continue
            dates = [t.strftime("%Y-%m-%d") for t in cl.index]
            bar_day = dates[-1] if dates else bar_day
            for c in part:
                if c not in cl.columns:
                    continue
                col = cl[c]
                mask = col.notna().values
                vals = [float(x) for x, k in zip(col.values, mask) if k]
                if len(vals) < 22:
                    continue
                # 除权检测：单日涨跌幅超过该票涨跌停限制 → 不是真行情，是除权/缩股。
                # 不能用「昨收 vs 21 根前收盘」的比值判：20 日涨 30% 的票本来就是**龙一**，
                # 那种写法会把最该看的票全部剔掉（实测剔了 298 只，全是强势股）。
                lim = MLm.limit_of(c)
                mx = 0.0
                for i in range(max(1, len(vals) - 25), len(vals)):
                    if vals[i - 1] > 0:
                        r_ = abs(vals[i] / vals[i - 1] - 1) * 100
                        if r_ > mx:
                            mx = r_
                exdiv = mx > lim + 3.0
                a5 = None
                if am is not None and c in getattr(am, "columns", []):
                    arr = am[c].reindex(cl.index).values
                    av = [float(x) if x == x else 0.0 for x, kk in zip(arr, mask) if kk]
                    if len(av) == len(vals):
                        win = av[-6:-1] if bar_day == day else av[-5:]
                        # TQ Amount 单位是**万元**，新浪 amt 是**元**：统一折成元再比
                        a5 = sum(win) / len(win) * 1e4 if win else None
                # 「20 日涨幅」的分母恒为 **倒数第 21 根**（末根往前数 20 根），
                # 与「末根是不是今天」无关——20 根就是 20 根。
                # v5.9.0 首版在这里按「末根=今天则不位移」写了个 sh=1：
                # 盘中（末根=今天）恰好等价、对拍全绿；一到盘前（末根=昨天）就变成
                # 19 根，妖股一天 ±8pp（晨间核查 2026-11-04 抓到：凡拓数创差 -7.96pp）。
                # 这种「只在某种会话相位才错」的 bug，靠对拍抓不住，靠每天早上核查才抓得住。
                out[c] = {
                    "p20": None if exdiv else vals[-21],
                    "p60": (None if exdiv else
                            (vals[-61] if len(vals) >= 61 else None)),
                    "amt5": round(a5, 0) if a5 else None,
                }
                if exdiv:
                    out[c]["exdiv"] = 1
            time.sleep(0.02)          # 让出 GIL 与锁，别把主循环饿着
            if len(out) >= 5200:
                break                 # 全市场就这么多，再多是异常
    except Exception as e:
        _ML_BASE["err"] = f"{type(e).__name__}: {e}"
        print(f"[m36] 基准构建失败: {_ML_BASE['err']}", flush=True)
        return _ML_BASE["data"]
    if not out:
        _ML_BASE["err"] = "基准为空"
        print(f"[m36] 基准为空（{len(codes)} 只成分股）", flush=True)
        return _ML_BASE["data"]
    _ML_BASE.update({"day": day, "data": out, "bar_day": bar_day,
                     "ts": time.time(), "err": None, "n": len(out),
                     "ms": round((time.time() - t0) * 1000)})
    try:
        _atomic_write(_ML_BASE_F, {"day": day, "v": _ML_BASE_V,
                                   "bar_day": bar_day, "data": out})
    except Exception as e:
        # 落盘失败不影响本轮（内存里有），但必须留痕
        print(f"[m36] 基准落盘失败: {type(e).__name__}: {e}", flush=True)
    print(f"[m36] 基准构建 {len(out)} 只 / K线末根 {bar_day} / {_ML_BASE['ms']}ms",
          flush=True)
    return _ML_BASE["data"]


def _ml_exdiv_n(base):
    """基准里因除权被剔掉的只数（必须露在界面上：这是「数据缺失」不是「行情如此」）。"""
    return sum(1 for b in base.values() if b.get("exdiv"))


def _ml_wait_snap(tries=8, gap=5.0):
    """拿全市场快照：交易时段等 m3 的扫描；**非交易时段自己拉一轮**。

    为什么不等：m3 的 `alert_loop` 在非交易时段空转（不请求外网），盘前等 40s
    必然超时，然后每 3 分钟报一次「快照未就绪」——看起来像故障，其实是设计。
    而盘前新浪快照返回的是**昨日收盘全貌**（trade=昨收、chg=昨日涨幅、
    成交额/换手/流通市值都是昨日全天值），正好是盘前该看的主线结构，
    所以盘前/盘后 m36 自己扫一轮（复用 `_sweep_all` 的 8 线程，约 3s）。

    **不写回 `_SWEEP`**：m3 在 9:30 的第一次差分拿 `_SWEEP["snap"]` 当上一轮，
    塞进昨收数据会让开盘第一轮差分拿「昨日收盘 vs 实时」比出假异动。

    失败时**抛异常**而不是返回空 dict：空 snapshot 传下去，每条主线都会算成
    「0 只成分股 → 分化震荡」，页面上看就是「今天全市场都在分化」——比报错更糟。
    """
    if in_trading_hours():
        for _ in range(tries):
            with LOCK:
                snap = dict(_SWEEP.get("snap") or {})
            if snap:
                return snap, True
            time.sleep(gap)
        raise RuntimeError(
            f"全市场快照未就绪（等了 {int(tries * gap)}s，新浪扫描未完成或失败）")
    rows, fail, used = _sweep_all()
    if not rows or fail > 3:
        raise RuntimeError(f"盘前自采快照失败（{fail} 页失败/共 {used} 页）")
    return AL.norm_snap(rows), False


def mainline_loop():
    """主线内部结构：每 3 分钟（盘中）/ 15 分钟（其余）。

    取数设计（v5.9 定稿，成本实测驱动）：
      · 慢变量（20/60 日基价、5 日均额、成分股名单）→ **一天一次**，落盘 `ml_base.json`；
      · 快变量（现价/涨幅/成交额/换手/流通市值）→ 复用 m3 已在跑的新浪全市场快照，
        **零额外请求、零 TQ 调用**。
    为什么不用逐只 `get_more_info`：实测 7.5ms/只，全量扫一遍 10334 只次 ≈ 78s，
    且全程占 `_TQ_LOCK`，会把 15s 主循环直接堵死。
    """
    from gator_v2 import mainline as MLm
    while True:
        t0 = time.time()
        hm = datetime.now().hour * 60 + datetime.now().minute
        try:
            kmap = _theme_kline(ttl=300) or {}
            idxs = _ml_index() or {}
            grp = _theme_groups() or {}
            tree, codes = grp.get("tree") or {}, grp.get("codes") or {}
            bank = _ml_bank(kmap)
            snap, live_snap = _ml_wait_snap()
            if not kmap or not idxs.get("sh"):
                raise RuntimeError("缺板块K线或指数K线")
            base = _ml_base_build() or {}
            bad = _ml_exdiv_n(base)
            prog = _prog_factor()
            out, scanned = [], 0
            for main, dirs in tree.items():
                boards = []
                for _d, names in (dirs or {}).items():
                    for n in names:
                        c = codes.get(n)
                        if c and c in kmap:
                            mem = _ml_members(c)
                            if _ML_PER_BOARD:
                                mem = mem[:_ML_PER_BOARD]
                            boards.append((n, {"c": kmap[c]["c"], "members": mem}))
                if not boards:
                    continue
                # 泛化板剔除：机器人概念(1229) ⊃ 人形机器人(488) 这类只用窄的那个。
                drop = _ml_drop_generic(main, [(n, b["members"]) for n, b in boards])
                pick = [(n, b) for n, b in boards if n not in drop]
                # 个股口径 = 该主线**全部有效面板**的成分股（行业板 + 概念板）。
                # 「只取行业板」试过，看着更干净，但会整条丢掉核心：
                # 机器人主线只有一个行业板（自动化设备 83 只），人形机器人(488 只)是概念板，
                # 而宇树科技就在里面。真正的解法在 mainline.py 一侧——
                # 扩散度按面板**等权**（不让 1229 只的机器人概念绑架整条线），
                # 龙头「先出各板头部再横比」并标注所属面板。
                rows = MLm.rows_from_snap(
                    [(n, b["members"]) for n, b in pick], snap, base, prog=prog)
                scanned += len(rows)
                if not rows:
                    continue
                r = MLm.analyze(main, pick, idxs["sh"], bank, {},
                                rows=rows, prog=prog)
                if not r:
                    continue
                r["n_drop"] = len(drop)
                r["dropped"] = sorted(drop)
                r["cy_co20"] = (MLm.resonance(
                    MLm.synth_index([b["c"] for _n, b in pick]),
                    idxs.get("cy") or [], bank)["co20"]
                    if idxs.get("cy") else None)
                out.append(r)
            # 排序：状态优先（扩散上行/独苗在前），再看 20 日涨幅
            order = {s: i for i, s in enumerate(MLm.STATES)}
            out.sort(key=lambda x: (order.get(x["state"], 9), -(x.get("syn20") or -99)))
            ban = {"c": bank[-1] if bank else None,
                   "chg5": round((bank[-1] / bank[-6] - 1) * 100, 2) if bank and len(bank) > 6 else None,
                   "chg20": round((bank[-1] / bank[-21] - 1) * 100, 2) if bank and len(bank) > 21 else None}
            sh = idxs["sh"]
            ban["ex_sh20"] = (round(ban["chg20"] - (sh[-1] / sh[-21] - 1) * 100, 2)
                              if ban["chg20"] is not None and len(sh) > 21 else None)
            payload = {
                "title": "主线内部结构", "hm": datetime.now().strftime("%H:%M:%S"),
                "day": _THEME_K.get("day"), "ms": round((time.time() - t0) * 1000),
                "n_main": len(out), "n_stock": scanned,
                "prog": round(prog, 3) if prog else prog,
                "snap_n": len(snap), "base_n": len(base), "base_bad": bad,
                "base_bar": _ML_BASE.get("bar_day"), "live_snap": live_snap,
                "idx": {k: round(v[-1], 2) for k, v in (idxs or {}).items()},
                "bank": ban, "list": out, "err": None,
                "note": ("龙头按 20 日涨幅排（今日涨幅太随机）；扩散看上涨家数/20日为正占比/涨停家数；"
                         "市值风格看领涨股的流通市值分位（>0.6 大票、<0.4 小票）；"
                         "共振用日收益相关（20/60 日）；银行=全国性+地方性银行等权合成。"
                         "**没有真资金流**：免费通道 Zjl 恒为 0，只能看成交额放大与换手，别当主力净额。"
                         + ("" if live_snap else
                            "　**当前是盘前/盘后自采快照 = 昨日收盘口径**：数字是上一交易日收盘时的结构，"
                            "开盘后自动切回实时。")),
            }
            with LOCK:
                STATE["modules"]["m36"] = payload
                STATE["sources"]["m36"] = "tq+sina" if live_snap else "tq+sina_self"
            print(f"[m36] {len(out)} 条主线 / {scanned} 只成分股 / "
                  f"快照 {len(snap)}{'(自采·昨收口径)' if not live_snap else ''}"
                  f" / {payload['ms']}ms", flush=True)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            print(f"[m36] 异常: {err}", flush=True)
            # 失败也要露出界面，并保留上一轮好数据（否则「慢」和「挂」长得一样）
            with LOCK:
                old = STATE["modules"].get("m36") or {}
                if old.get("list"):
                    old = dict(old)
                    old.update({"err": err, "err_hm": datetime.now().strftime("%H:%M:%S")})
                    STATE["modules"]["m36"] = old
                else:
                    STATE["modules"]["m36"] = {"title": "主线内部结构", "list": [],
                                               "hm": datetime.now().strftime("%H:%M:%S"),
                                               "err": err, "err_hm": datetime.now().strftime("%H:%M:%S")}
        time.sleep(180 if 555 <= hm <= 900 else 900)


MODULES = {
    "m1": {"name": "核心指数条", "thread": m1_loop, "status": "done"},    "m1b": {"name": "全A量能", "thread": aux_loop, "status": "done"},    "m1c": {"name": "全球市场条", "thread": m1c_loop, "status": "done"},
    # —— 以下模块待逐个完善（占位，按清单推进） ——
    "m2": {"name": "盘面温度卡", "thread": m2_loop, "status": "done"},
    "m25": {"name": "主线追踪", "thread": m25_loop, "status": "done"},
    "mpre": {"name": "竞价期跟踪", "thread": mpre_loop, "status": "done"},
    "mh": {"name": "历史情绪+K线形态", "thread": hist_loop, "status": "done"},
    "m26": {"name": "人气榜舆情", "thread": pop_loop, "status": "done"},
    "m27": {"name": "主线引擎", "thread": m27_loop, "status": "done"},
    "m28": {"name": "候选池跟踪", "thread": track_loop, "status": "done"},
    "m29": {"name": "持仓股跟踪", "thread": pos_loop, "status": "done"},
    "m30": {"name": "市场复盘报告", "thread": review_loop, "status": "done"},
    "m31": {"name": "潜伏主线", "thread": latent_loop, "status": "done"},
    "m32": {"name": "打板专项", "thread": daban_loop, "status": "done"},
    "m34": {"name": "主线跟踪", "thread": theme_loop, "status": "done"},
    "m35": {"name": "选股跟踪", "thread": pick_loop, "status": "done"},
    "m36": {"name": "主线内部结构", "thread": mainline_loop, "status": "done"},
    "m37": {"name": "持仓竞价跟踪", "thread": m37_loop, "status": "done"},
    "m38": {"name": "TICK分钟分析", "thread": m38_loop, "status": "done"},
    "mtka": {"name": "持仓TICK存档", "thread": tick_arch_loop, "status": "hidden"},
    "mfg": {"name": "恐贪指数", "thread": fg_loop, "status": "done"},
    "m3": {"name": "盘中异动识别", "thread": alert_loop, "status": "done"},
    "m4": {"name": "预警面板", "status": "hidden"},   # 已并入 m3（/alert 页面直接读 m3）
    "m5": {"name": "ETF量能监测", "thread": etf_loop, "status": "done"},
    "m6": {"name": "板块涨速榜", "status": "todo"},
    "m7": {"name": "板块热度榜", "status": "todo"},
    "m8": {"name": "涨停池明细", "status": "todo"},
    "m9": {"name": "自选股", "status": "todo"},
    "m10": {"name": "AI盘中解读", "status": "todo"},
    "ma": {"name": "均线位置", "thread": ma_loop, "status": "hidden"},
}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, ctype, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _page(self, name: str):
        """返回静态页面，并把 `{{VER}}` / `{{VER_FULL}}` / `{{TAGLINE}}` 占位替换成 version.py 的值。

        为什么走占位替换而不是在 8 个 html 里各写一遍版本号：手工维护必然漂移
        （实测出现过 v2/v3 混杂）。版本号只允许有一个真源。
        """
        try:
            html = (WEB_DIR / name).read_text("utf-8")
        except Exception:
            self._send(404, "text/plain; charset=utf-8", b"not found")
            return
        html = (html.replace("{{VER_FULL}}", VER)
                    .replace("{{VER}}", VERSION_TAG)
                    .replace("{{TAGLINE}}", VER_TAGLINE))
        self._send(200, "text/html; charset=utf-8", html.encode("utf-8"))

    def do_GET(self):
        # 路由全部按**纯路径**精确匹配，所以入口统一剥掉 query。
        # 否则页面写 `fetch('/api/data?_=' + Date.now())`（标准防缓存写法）会直接 404，
        # 而 fetch 拿到的正文是纯文本 `not found`，前端 `r.json()` 抛
        # `Unexpected token 'o', "not found" is not valid JSON` —— 错误信息完全指不到真因，
        # 表现为「页面全空但后端有数据」。踩过一次（theme.html），在这层兜住整类问题。
        # /api/kline 这类**带参数**的路由用 self.raw_path（剥 query 前的原始路径）。
        self.raw_path = self.path
        _q = self.path.find("?")
        if _q >= 0:
            self.path = self.path[:_q]
        try:
            if self.path in ("/", "/index.html"):
                self._page("index.html")
            elif self.path in ("/hero", "/hero.html"):
                self._page("hero.html")
            elif self.path in ("/auction", "/auction.html"):
                self._page("auction.html")
            elif self.path in ("/track", "/track.html"):
                self._page("track.html")
            elif self.path in ("/position", "/position.html"):
                self._page("position.html")
            elif self.path in ("/review", "/review.html"):
                self._page("review.html")
            elif self.path in ("/latent", "/latent.html"):
                self._page("latent.html")
            elif self.path in ("/daban", "/daban.html"):
                self._page("daban.html")
            elif self.path in ("/pick", "/pick.html"):
                self._page("pick.html")
            elif self.path in ("/theme", "/theme.html"):
                self._page("theme.html")
            elif self.path in ("/mainline", "/mainline.html"):
                self._page("mainline.html")
            elif self.path.split("?")[0] in ("/alert", "/alert.html"):
                # 必须剥 query：跳窗模式走 /alert?popup=1，精确匹配会 404（实测踩过）
                self._page("alert.html")
            elif self.path.split("?")[0] in ("/etf", "/etf.html"):
                self._page("etf.html")
            elif self.path.split("?")[0] in ("/account", "/account.html"):
                self._page("account.html")
            elif self.path.split("?")[0] == "/api/account":
                # 模拟账户：DB(三账户/持仓/订单/账本) + TQ 实时盯市
                if SIM is None:
                    body = json.dumps({"ok": False, "err": "sim 模块不可用"}, ensure_ascii=False).encode("utf-8")
                else:
                    body = json.dumps(SIM.account_payload(), ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.path.split("?")[0] == "/api/quote":
                from urllib.parse import urlparse, parse_qs
                qs = parse_qs(urlparse(self.raw_path).query)
                codes = (qs.get("codes") or [""])[0]
                payload = _quote_snapshot(codes.split(",") if codes else [])
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.path.split("?")[0] == "/api/diag/etf":
                # ETF 链路自检（v5.2）：TQ 快照=主源 / 新浪=交叉验证 / 东财=第三意见。
                # 存在理由同 /api/diag/quote：源挂了不能装成「没异动」。
                # tq_pv.keys / sample 是**字段名实测位**：插件 schema 不公开，
                # 若哪天改名，这里第一眼就能看到，不会静默变成全 —。
                cfg = _etf_cfg() or {}
                # ?probe=1 → 同刻对拍（TQ 快照与新浪紧邻取数，差 <100ms 逐只比价）：
                # 用来分清「两边取数时间差」和「谁的数据真的滞后」。
                probe = _etf_probe(ETF.pick_watch(cfg)) if "probe=1" in self.path else None
                body = json.dumps({
                    "hm": datetime.now().strftime("%H:%M:%S"),
                    "probe": probe,
                    "tq_pv": {"n": _ETF_Q["n"], "ms": _ETF_PV["ms"],
                              "err": _ETF_PV["err"], "src": _ETF_Q["src"],
                              "amt_src": _ETF_Q.get("amt_src"),
                              "fallback": _ETF_Q.get("fallback"),
                              "keys": _ETF_PV["keys"], "sample": _ETF_PV["sample"],
                              "miss": _ETF_Q["miss"],
                              "day_stale": sorted(_ETF_DAY["stale"]),
                              "amt_check": _etf_amt_check(),
                              "age_s": round(time.time() - _ETF_Q["ts"], 1)
                              if _ETF_Q["ts"] else None},
                    "universe": {"n": len(_ETF_UNI["codes"]), "ms": _ETF_UNI["ms"],
                                 "err": _ETF_UNI["err"],
                                 "age_h": round((time.time() - _ETF_UNI["ts"]) / 3600, 2)
                                 if _ETF_UNI["ts"] else None},
                    "sub": dict(_ETF_SUB),
                    "sina_check": {"v1": _ETF_XV["v1"], "n": _ETF_XV["n"],
                                   "ms": _ETF_XV["ms"], "err": _ETF_XV["err"],
                                   "age_min": round((time.time() - _ETF_XV["ts"]) / 60, 1)
                                   if _ETF_XV["ts"] else None},
                    "em": {"dead": _ETF_EM["dead"], "empty_n": _ETF_EM["empty_n"],
                           "left_min": ETF.em_status(_ETF_EM["dead"], _ETF_EM["until"]).get("left_min"),
                           "last_err": _ETF_EM["last_err"],
                           "throttle_used": len(_ETF_THROTTLE), "rpm": ETF.DETAIL_RPM},
                    "base": {"n": len(_ETF_BASE["data"]),
                             "srcs": sorted({(v or {}).get("src") for v in _ETF_BASE["data"].values()
                                             if v and v.get("src")}),
                             "err": _ETF_BASE["err"]},
                    "nav": {"n": len(_ETF_NAV["data"])},
                    "pool": ETF.pick_watch(cfg),
                    "groups": {k: {"rep": v.get("rep"), "index": v.get("index"),
                                   "sector_code": _ETF_SECTOR.get(v.get("index"))}
                               for k, v in (cfg.get("groups") or {}).items()},
                }, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.path.split("?")[0] == "/api/daban":
                # 打板专项回查：?date=20261027 取那天的次日建议；?code=603278 取该票跟踪历史
                from urllib.parse import urlparse, parse_qs
                qs = parse_qs(urlparse(self.path).query)
                day = (qs.get("date") or [None])[0]
                code = (qs.get("code") or [None])[0]
                body = json.dumps({
                    "date": day or _dstr(),
                    "advice": STORE.daban_advice_of(day) if STORE else [],
                    "track": STORE.daban_track_of(code) if (STORE and code) else [],
                }, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.path.split("?")[0] == "/api/alert":
                # 预警流。两种用法：
                #   ?since=<seq>  增量拉取（跳窗与版面轮询用这个，只拿新的，避免整表重绘）
                #   ?date=YYYYMMDD  某日历史（从 alert 表回放）
                from urllib.parse import urlparse, parse_qs
                qs = parse_qs(urlparse(self.path).query)
                since = (qs.get("since") or [None])[0]
                day = (qs.get("day") or [None])[0]
                lv = (qs.get("level") or [None])[0]
                if day:      # 历史回放（库）
                    body = json.dumps({
                        "day": day, "items": STORE.alerts_of(day, 500, level=lv) if STORE else [],
                        "stat": STORE.alert_stat(day) if STORE else {"kind": [], "level": []},
                    }, ensure_ascii=False).encode("utf-8")
                else:        # 实时（内存）
                    with LOCK:
                        m3 = dict(STATE["modules"].get("m3") or {})
                        flow = list(_AL["flow"])
                        seq = _AL["seq"]
                    if since not in (None, ""):
                        try:
                            s0 = int(float(since))
                        except (TypeError, ValueError):
                            s0 = 0
                        flow = [r for r in flow if (r.get("seq") or 0) > s0]
                    if lv:
                        flow = [r for r in flow if r.get("level") == lv]
                    body = json.dumps({
                        "seq": seq,
                        "hm": m3.get("hm"),
                        "items": sorted(flow, key=lambda z: z.get("seq") or 0),
                        "stat": m3.get("stat") or {},
                        "xver": m3.get("xver") or {},
                        "thresholds": m3.get("thresholds") or {},
                        "src": _al_diag(),
                    }, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.path.split("?")[0] == "/api/diag/alert":
                body = json.dumps(_al_diag(), ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.path.split("?")[0] == "/api/review":
                # 历史复盘查询：?date=20261026 取指定日，不带则取今天；?days=1 附带可用日期列表
                from urllib.parse import urlparse, parse_qs
                qs = parse_qs(urlparse(self.path).query)
                day = (qs.get("date") or [None])[0] or _dstr()
                body = json.dumps({
                    "day": day,
                    "items": STORE.reviews_of(day) if STORE else [],
                    "days": STORE.review_days(30) if STORE else [],
                    "sessions": [{"id": s["id"], "label": s["label"], "hm": s["hm"],
                                  "kind": s["kind"], "cut": s["cut"], "desc": s["desc"]}
                                 for s in RV.SESSIONS],
                }, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.path.startswith("/vendor/"):
                # vendor 库白名单（本地化，禁 CDN——盯盘机不能被外网抖动拖死）。
                # 只取文件名防路径穿越，白名单外一律 404。
                fn = Path(self.path).name
                p = WEB_DIR / "vendor" / fn
                mime = {"echarts.min.js": "application/javascript; charset=utf-8"}.get(fn)
                if mime and p.exists():
                    self._send(200, mime, p.read_bytes())
                else:
                    self._send(404, "text/plain", b"not found")
            elif self.raw_path.split("?")[0] == "/api/kline":
                body = json.dumps(_api_kline(self.raw_path), ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.raw_path.split("?")[0] == "/api/tick_archive":
                body = json.dumps(_api_tick_archive(self.raw_path), ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.path == "/api/data":
                with LOCK:   # 锁内只取快照引用，序列化放锁外（防阻塞写线程）
                    snap = {"ts": STATE["ts"], "modules": STATE["modules"],
                            "sources": STATE["sources"]}
                body = json.dumps({**snap,
                                   "ver": VER, "ver_tag": VERSION_TAG,
                                   "module_status": {k: v["status"] for k, v in MODULES.items()},
                                   "module_names": {k: v["name"] for k, v in MODULES.items()},
                                   "tq": TQ_OK, "session": _session_info()},
                                  ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.path.split("?")[0] == "/api/diag/quote":
                # 行情源自检：TQ 与腾讯各拉一次同样两只票，谁挂了立刻看得出来。
                # 存在的理由：行情源「静默失败」时界面只表现为「股价不动」，
                # 分不清是市场没动还是数据断了（这次就为此白查 20 分钟）。
                codes = ["000858", "600036"]
                out = {"hm": datetime.now().strftime("%H:%M:%S"), "tq_ok": TQ_OK,
                       "tq": _tq_rich(codes), "tx": {}, "tx_err": _TX_ERR["msg"]}
                for c in codes:
                    t = _tx_code(c)
                    if t:
                        out["tx"].update({c: _tencent_rich([t]).get(t)})
                body = json.dumps(out, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif self.path.split("?")[0] in ("/api/alert/watch", "/api/alert/watch/"):
                self._al_watch_get()
            elif self.path.split("?")[0] == "/api/diag/breadth":
                # 宽度/市值基准自检：_BREADTH_CACHE 里有几个分档存量、涨幅榜采了几只。
                # 存在的理由：市值主导判定的分母（存量占比）和「强势股」样本（涨幅榜）
                # 都是翻页时顺手统计的，一旦为空，超额倍数全变 null / 涨幅榜档直接消失，
                # 界面上只表现为「市值数据不足」——看不出是源没数据还是统计逻辑坏了。
                _c = _BREADTH_CACHE
                _all = (_c.get("cap") or {}).get("_all") or {}
                out = {"hm": datetime.now().strftime("%H:%M:%S"),
                       "age_s": round(time.time() - (_c.get("ts") or 0), 1),
                       "total": (_c.get("data") or {}).get("total"),
                       "cap_n": len([k for k in (_c.get("cap") or {}) if k != "_all"]),
                       "cap_all": _all.get("n"),
                       "cap_src_day": _all.get("src_day"),
                       "cap_age_d": _all.get("age_d"),
                       "top_n": len(_c.get("top") or []),
                       "top_head": (_c.get("top") or [])[:5]}
                body = json.dumps(out, ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            else:
                self._send(404, "text/plain", b"not found")
        except (BrokenPipeError, ConnectionAbortedError):
            pass          # 客户端中途断开，正常现象
        except Exception as e:
            try:
                self._send(500, "text/plain; charset=utf-8", f"server error: {e}".encode("utf-8"))
            except Exception:
                pass

    # ---------- 持仓写接口（增 / 改 / 删）----------
    def _json(self, obj, code=200):
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            return json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            return None

    # ---------- 异动关注池（V4.2 S5）----------
    # 三个动作都返回**全量清单**（服务端说了算，前端不自己维护增删结果），
    # 这样两个页面同时开着也不会因为各自本地数组而显示不一致。
    def _al_watch_get(self):
        items = _al_watch(force=True)
        return self._json({"ok": True, "n": len(items), "items": items,
                           "watchlist_n": len(CFG.get("watchlist") or []),
                           "note": "关注池 ∪ 自选 ∪ 持仓 = P1；关注池只影响异动分级，不改盯盘页自选"})

    def _al_watch_post(self):
        d = self._body()
        if d is None:
            return self._json({"ok": False, "msg": "body 必须是 JSON"}, 400)
        raw = str(d.get("code") or "").strip().split(".")[0].lower()
        for pre in ("sh", "sz", "bj"):
            if raw.startswith(pre):
                raw = raw[2:]
        if not (len(raw) == 6 and raw.isdigit()):
            return self._json({"ok": False, "msg": "代码必须是 6 位数字"}, 400)
        items = [x for x in (_al_watch(force=True) or []) if x.get("code") != raw]
        name = str(d.get("name") or "").strip()
        if not name:      # 名称不传就用腾讯补（纯展示用，失败也不影响入库）
            try:
                tx = _tx_code(raw)
                name = ((_tencent_rich([tx]) or {}).get(tx) or {}).get("name") or ""
            except Exception:
                name = ""
        items.insert(0, {"code": raw, "name": name,
                         "note": str(d.get("note") or "").strip()[:60],
                         "ts": time.time()})
        if len(items) > 200:
            items = items[:200]
        if not _al_watch_save(items):
            return self._json({"ok": False, "msg": "落盘失败（见服务日志）"}, 500)
        return self._json({"ok": True, "n": len(items), "items": items})

    def _al_watch_del(self):
        qs = {}
        if "?" in self.path:
            for kv in self.path.split("?", 1)[1].split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    qs[k] = v
        code = str(qs.get("code") or "").strip().split(".")[0]
        if "?" not in self.path and qs.get("all") == "1":
            code = ""
        before = _al_watch(force=True) or []
        if code:
            items = [x for x in before if x.get("code") != code]
            if len(items) == len(before):
                return self._json({"ok": False, "msg": f"{code} 不在关注池里",
                                   "n": len(before), "items": before}, 404)
        else:
            items = []
        if not _al_watch_save(items):
            return self._json({"ok": False, "msg": "落盘失败（见服务日志）"}, 500)
        return self._json({"ok": True, "n": len(items), "items": items})

    def do_POST(self):
        try:
            if self.path.split("?")[0] in ("/api/alert/watch", "/api/alert/watch/"):
                return self._al_watch_post()
            if self.path.split("?")[0] not in ("/api/position", "/api/position/"):
                return self._json({"ok": False, "msg": "not found"}, 404)
            d = self._body()
            if d is None:
                return self._json({"ok": False, "msg": "body 必须是 JSON"}, 400)
            code = str(d.get("code") or "").strip().split(".")[0]
            if not (len(code) == 6 and code.isdigit()):
                return self._json({"ok": False, "msg": "代码必须是 6 位数字"}, 400)
            try:
                cost = float(d.get("cost"))
            except Exception:
                return self._json({"ok": False, "msg": "成本价必填且为数字"}, 400)
            if not (cost > 0):
                return self._json({"ok": False, "msg": "成本价必须大于 0"}, 400)
            if STORE is None:
                return self._json({"ok": False, "msg": "数据库不可用"}, 503)
            # 名称/行业：腾讯给名称，TQ 给行业（本地，不依赖外网行业接口）
            name = d.get("name")
            if not name:
                tx = _tx_code(code)
                if tx:
                    q = _tencent_rich([tx]).get(tx) or {}
                    name = q.get("name")
            rel = _pos_relation(code) or {}
            lo_ = d.get("cost_low")
            hi_ = d.get("cost_high")
            rec = {"code": code, "name": name, "hy": rel.get("hy"),
                   "cost": cost,
                   "cost_low": float(lo_) if lo_ not in (None, "", 0) else None,
                   "cost_high": float(hi_) if hi_ not in (None, "", 0) else None,
                   "shares": int(d["shares"]) if d.get("shares") else None,
                   "open_date": d.get("open_date") or datetime.now().strftime("%Y%m%d"),
                   "note": d.get("note"),
                   "bench": d.get("bench") or _bench_of(code)}
            STORE.pos_add(rec)
            _POS["ind_ts"] = 0          # 立即重算，不等 5 分钟缓存
            _POS["blk_ts"] = 0
            print(f"[m29] 持仓{'更新' if d.get('_update') else '新增'}: "
                  f"{code} {name or ''} 成本{cost}", flush=True)
            return self._json({"ok": True, "saved": rec})
        except (BrokenPipeError, ConnectionAbortedError):
            pass
        except Exception as e:
            try:
                self._json({"ok": False, "msg": f"{type(e).__name__}: {e}"}, 500)
            except Exception:
                pass

    def do_DELETE(self):
        try:
            if self.path.split("?")[0] in ("/api/alert/watch", "/api/alert/watch/"):
                return self._al_watch_del()
            if self.path.split("?")[0] not in ("/api/position", "/api/position/"):
                return self._json({"ok": False, "msg": "not found"}, 404)
            qs = {}
            if "?" in self.path:
                for kv in self.path.split("?", 1)[1].split("&"):
                    if "=" in kv:
                        k, v = kv.split("=", 1)
                        qs[k] = v
            code = str(qs.get("code") or "").strip().split(".")[0]
            if not code:
                return self._json({"ok": False, "msg": "需要 code 参数"}, 400)
            if STORE is None:
                return self._json({"ok": False, "msg": "数据库不可用"}, 503)
            STORE.pos_del(code)
            _POS["ind_ts"] = 0
            print(f"[m29] 持仓删除: {code}", flush=True)
            return self._json({"ok": True, "deleted": code})
        except (BrokenPipeError, ConnectionAbortedError):
            pass
        except Exception as e:
            try:
                self._json({"ok": False, "msg": f"{type(e).__name__}: {e}"}, 500)
            except Exception:
                pass

    def log_message(self, *args):
        pass


def main():
    # 单实例守卫已前移到模块顶部 `_singleton_guard()`（在 import tqcenter 之前执行）。
    # 这里不再重复创建互斥量：同一进程第二次 CreateMutexW 会返回 ERROR_ALREADY_EXISTS，
    # 会把「自己」误判成「已有实例」。
    if TQ_OK:
        # tq.initialize 在客户端未就绪时会**无限阻塞**（不抛异常、不打日志），
        # 现场表现就是「服务像是启动了，但端口一直没人监听」。
        # 放到线程里带超时，超时就把原因说出来并退出（os._exit 才能真正杀掉僵住的线程）。
        _ini = threading.Thread(target=tq.initialize, args=(__file__,), daemon=True)
        _ini.start()
        _ini.join(45)
        if _ini.is_alive():
            print("[启动] tq.initialize 超过 45 秒未返回 —— 测试版客户端很可能还没就绪，"
                  "或 dll 被别的进程占着。请确认 D:\\new_tdx_hd_test\\tdxw.exe 已正常运行后"
                  "再启动服务；本进程立即退出以释放 dll。", flush=True)
            os._exit(1)
    if STORE:
        print(f"[store] SQLite {'就绪' if STORE.init() else '初始化失败'} · {STORE.DB_PATH}", flush=True)
    print(f"gator_v2 启动 · TQ={'OK' if TQ_OK else '不可用(腾讯兜底)'} · "
          f"http://127.0.0.1:{PORT}", flush=True)
    for key, mod in MODULES.items():
        if "thread" in mod:   # 有数据线程的模块一律启动（含hidden辅助层）
            threading.Thread(target=mod["thread"], daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
