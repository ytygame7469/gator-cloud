# -*- coding: utf-8 -*-
"""辅进程：连 **正式版** 通达信客户端，承担"历史重活"，与主服务（连测试版）物理隔离。

产出两份文件（主服务只读不写）：
  1. gator_v2/data/prod_snapshot.json   —— TQ 侧数据：交易日历 / 全A成交额 / 300-1000涨跌 / 三指数形态+支撑压力 / 587板块列表
  2. gator_v2/data/hist_sentiment.json  —— 60日历史情绪分回填（东财历史池 + TQ量能指数）

为什么要拆：
  · 主服务必须连测试版（get_pricevol / get_zdt_data 只有测试版有），且 tqcenter 是
    模块级 dll 单例——主服务通道被实时取数占满，历史回填一跑就容易撞上。
  · 正式版与测试版插件按各自目录加载 DLL，两进程各连一个客户端**零干扰**（2026-10-26 实测）。
  · 拆分后：回填不再占用主通道；随时可手动跑；主服务挂掉也不影响历史数据更新。

运行：cd G:/Workbuddy/鳄鱼派 && python -X utf8 -m gator_v2.prod_worker [--once]
"""
import sys
import time
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "gator_v2"))
sys.path.insert(0, str(ROOT / "_probe"))

import _tqchan                     # noqa: E402
from gator_v2.calc import ind90    # noqa: E402  纯计算，避免主服务 import 本模块时被 TQ 初始化污染

tq = _tqchan.load(prefer="prod")   # 正式版通道

import server                      # noqa: E402  （tqcenter 已加载，server 复用同一实例）
server.TQ_OK = True

SNAP_PATH = ROOT / "gator_v2" / "data" / "prod_snapshot.json"
SEC_MAP_PATH = ROOT / "gator_v2" / "data" / "sector_map.json"
INTERVAL = 600                     # 10min 一轮
ONCE = "--once" in sys.argv
_MUTEX = None                      # 单实例互斥量句柄（模块级持有）
POOL_CAP = 1500                    # 单轮全票扫描上限（分批100只，约13ms/只 → 20s 内）


def _atomic_write(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _iter_sectors():
    """抓一次板块列表（587个，盘前/低频即可）。异常返回 []。"""
    try:
        sl = server._tq_call(tq.get_sector_list, 0)
        return list(sl) if sl else []
    except Exception as e:
        print(f"[prod] get_sector_list 失败: {e}", flush=True)
        return []


def _tq_suffix(code: str, m) -> str:
    if str(code)[:1] in ("4", "8"):
        return ".BJ"
    return ".SH" if int(m or 0) == 1 else ".SZ"


def _sector_map():
    """板块名 → 板块代码（587个，24h 缓存）。881开头=行业板块，880开头=概念/地区。"""
    try:
        d = json.loads(SEC_MAP_PATH.read_text(encoding="utf-8"))
        if time.time() - float(d.get("ts") or 0) < 86400 and d.get("map"):
            return d["map"]
    except Exception:
        pass
    try:
        sl = server._tq_call(tq.get_sector_list, 1) or []
        m = {s["Name"]: s["Code"] for s in sl
             if isinstance(s, dict) and s.get("Name") and s.get("Code")}
        _atomic_write(SEC_MAP_PATH, {"ts": time.time(), "map": m})
        print(f"[prod] 板块映射 {len(m)} 个已更新", flush=True)
        return m
    except Exception as e:
        print(f"[prod] 板块列表失败: {e}", flush=True)
        return {}


def _resolve_block(name, smap):
    """东财行业名(4字截断) → TQ 板块代码。行业板块(881)优先，概念板块(880)兜底。"""
    if not name or not smap:
        return None, None
    if name in smap and str(smap[name]).startswith("881"):
        return smap[name], "行业"
    for k, v in smap.items():                       # 行业前缀匹配
        if str(v).startswith("881") and (k.startswith(name) or name.startswith(k)):
            return v, "行业"
    for k, v in smap.items():                       # 概念兜底（如"白酒"→"白酒概念"）
        if name in k:
            return v, "概念"
    return None, None


def _pool_scan(scan):
    """集群触发的行业 → 全部成分股 → 90日K线 → 原始技术/量价指标。
    只算指标不打分（打分在 server 侧，便于调参不重启辅进程）。"""
    if not scan:
        return []
    smap = _sector_map()
    if not smap:
        return []
    # 需要扫描的行业：细分首板集群 + 大类集群成员细分
    hys = []
    for c in (scan.get("clusters") or []):
        hys.append(c["hy"])
    for c in (scan.get("cats") or [])[:3]:
        for hy in (c.get("subs") or {}).keys():
            hys.append(hy)
    hys = list(dict.fromkeys(hys))
    # 行业 → 成分股
    meta, seen = {}, {}
    for hy in hys:
        code, kind = _resolve_block(hy, smap)
        if not code:
            continue
        try:
            mem = server._tq_call(tq.get_stock_list_in_sector, code, 0) or []
        except Exception:
            mem = []
        for full in mem:
            c = str(full).split(".")[0]
            if not c or not c.isdigit():
                continue
            if c[0] in ("4", "8", "9"):   # 跳过北交所（流动性/规则差异大，且腾讯行情不覆盖9xxxxx）
                continue
            if c not in seen:
                seen[c] = full
                meta[c] = {"hy": hy, "block": code, "kind": kind}
    codes = list(seen.values())[:POOL_CAP]
    if not codes:
        return []
    print(f"[prod] 集群行业 {len(hys)} 个 → 成分股 {len(seen)} 只，扫描前 {len(codes)} 只", flush=True)
    out = []
    B = 100
    for i in range(0, len(codes), B):
        batch = codes[i:i + B]
        try:
            md = server._tq_call(tq.get_market_data,
                                 field_list=["Close", "Amount", "High", "Low"],
                                 stock_list=batch, count=90, period="1d",
                                 dividend_type="none") or {}
        except Exception as e:
            print(f"[prod] 批量K线失败[{i}]: {e}", flush=True)
            continue
        cl_all, am_all = md.get("Close"), md.get("Amount")
        hi_all, lo_all = md.get("High"), md.get("Low")
        if cl_all is None or getattr(cl_all, "empty", True):
            continue
        cols = set(cl_all.columns)
        for full in batch:
            if full not in cols:
                continue
            try:
                cl = [float(v) for v in cl_all[full]]
                am = [float(v) for v in am_all[full]] if am_all is not None and full in am_all.columns else []
                hi = [float(v) for v in hi_all[full]] if hi_all is not None and full in hi_all.columns else cl
                lo = [float(v) for v in lo_all[full]] if lo_all is not None and full in lo_all.columns else cl
            except Exception:
                continue
            if len(cl) < 62:
                continue
            ind = _ind90(cl, hi, lo, am)
            if not ind:
                continue
            c = full.split(".")[0]
            ind.update({"code": c, "full": full, **meta.get(c, {})})
            out.append(ind)
    print(f"[prod] 全票扫描完成 {len(out)} 只", flush=True)
    return out


# 指标计算已抽到 gator_v2/calc.py（纯计算、无 TQ 副作用），保留 _ind90 名称兼容旧调用
_ind90 = ind90


def _tech_for_zt():
    """今日涨停票的日K技术指标（供主服务「集群选股」做技术面打分）。
    输出 {code: {vs_ma5, vs_ma20, vol_ratio20, to_high60, chg20, ma_ok}}。"""
    from datetime import date
    try:
        zt = server._em_pool("ZT", date.today().strftime("%Y%m%d")) or []
    except Exception as e:
        print(f"[prod] 取涨停池失败: {e}", flush=True)
        return {}
    codes = []
    for p in zt:
        c = p.get("c")
        if c:
            codes.append(c + _tq_suffix(c, p.get("m")))
    if not codes:
        return {}
    try:
        md = server._tq_call(tq.get_market_data,
                             field_list=["Close", "Amount", "High"],
                             stock_list=codes, count=65, period="1d",
                             dividend_type="none") or {}
    except Exception as e:
        print(f"[prod] 技术面取K线失败: {e}", flush=True)
        return {}
    close, amt, high = md.get("Close"), md.get("Amount"), md.get("High")
    if close is None or getattr(close, "empty", True):
        return {}
    out = {}
    for c in codes:
        try:
            cl = [float(v) for v in close[c]]
            am = [float(v) for v in amt[c]] if amt is not None and c in amt.columns else []
            hi = [float(v) for v in high[c]] if high is not None and c in high.columns else cl
        except Exception:
            continue
        if len(cl) < 25:
            continue
        last = cl[-1]
        ma5 = sum(cl[-5:]) / 5
        ma20 = sum(cl[-20:]) / 20
        v20 = (sum(am[-21:-1]) / 20) if len(am) >= 21 and sum(am[-21:-1]) else 0
        out[c.split(".")[0]] = {
            "vs_ma5": round((last / ma5 - 1) * 100, 2) if ma5 else None,
            "vs_ma20": round((last / ma20 - 1) * 100, 2) if ma20 else None,
            "vol_ratio20": round(am[-1] / v20, 2) if v20 and am else None,
            "to_high60": round((max(hi[-60:]) / last - 1) * 100, 1) if last else None,
            "chg20": round((last / cl[-21] - 1) * 100, 1) if len(cl) >= 21 and cl[-21] else None,
            "ma_ok": bool(last >= ma5 >= ma20),
        }
    return out


def one_round():
    t0 = time.time()
    # 1) TQ 历史量能/指数/形态/支撑压力
    # use_snap=False：辅进程是快照的**生产者**，不能读自己的上一份，
    # 否则旧快照里的字段会一代代传下去（V4.2 扩到 6 指数时就卡在这里）。
    server._hist_pull_tq(use_snap=False)
    st = server._HIST_STATE
    cal, amt, idx = st.get("cal") or [], st.get("amt") or {}, st.get("idx") or {}
    if not cal:
        print("[prod] 历史数据为空，跳过本轮", flush=True)
        return False
    snap = {
        "ts": time.time(),
        "channel": "prod",
        "plugin": _tqchan.PROD_DIR,
        "cal": cal, "amt": amt, "idx": idx,
        "shapes": st.get("shapes") or {},
        "sectors": _iter_sectors(),
    }
    # 今日涨停票技术面（供主服务集群选股）
    try:
        snap["tech"] = _tech_for_zt()
    except Exception as e:
        snap["tech"] = {}
        print(f"[prod] 技术面异常: {e}", flush=True)
    # 集群内全票扫描（60~90日形态 + 量价关系原始指标）
    try:
        from datetime import date as _dt
        zt = server._em_pool("ZT", _dt.today().strftime("%Y%m%d")) or []
        server._ZT_RAW["pool"] = zt
        server._ZT_RAW["ts"] = time.time()
        scan = server._cluster_scan()
        snap["pool_tech"] = _pool_scan(scan) if scan else []
    except Exception as e:
        snap["pool_tech"] = []
        print(f"[prod] 全票扫描异常: {e}", flush=True)
    _atomic_write(SNAP_PATH, snap)
    print(f"[prod] 快照 {len(cal)}日 量能{len(amt)}天 板块{len(snap['sectors'])}个 "
          f"技术面{len(snap.get('tech') or {})}只 全票{len(snap.get('pool_tech') or [])}只 "
          f"→ {SNAP_PATH.name} ({time.time()-t0:.1f}s)", flush=True)

    # 2) 历史情绪分回填（东财历史池做主力，TQ 只提供量能/指数）
    try:
        hist = server._hist_load()
        targets = cal[-60:]
        today_ds = cal[-1]
        missing = [d for d in targets[:-1]
                   if d not in hist or not isinstance(hist[d], dict)]
        if today_ds not in missing:
            missing.append(today_ds)
        filled = 0
        for d in missing:
            if filled >= 12:            # 辅进程可以放宽限速（不占主通道）
                break
            one = server._hist_score_one(d, amt.get(d), idx.get(d))
            if one is not None:
                hist[d] = one
                filled += 1
                if d != today_ds:
                    time.sleep(0.5)
        if filled:
            server._hist_save(hist)
        n_ok = sum(1 for v in hist.values() if isinstance(v, dict))
        print(f"[prod] 情绪回填 {filled} 天，累计 {n_ok}/{len(targets)}", flush=True)
    except Exception as e:
        print(f"[prod] 情绪回填异常: {e}", flush=True)
    return True


def main():
    # 单实例守卫（与主服务同款：命名互斥量，进程崩溃自动释放）
    try:
        import ctypes as _ct
        _k32 = _ct.WinDLL("kernel32", use_last_error=True)
        global _MUTEX
        _MUTEX = _k32.CreateMutexW(None, False, "gator_v2_prod_worker")
        if _ct.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
            print("[prod] 已有辅进程实例在跑，本实例退出", flush=True)
            return
    except Exception as e:
        print(f"[prod] 互斥量不可用（{e}），跳过单实例守卫", flush=True)
    print(f"[prod] 辅进程启动 · 通道=正式版 · 间隔{INTERVAL}s · once={ONCE}", flush=True)
    if ONCE:
        one_round()
        _tqchan.close(tq)
        return
    # m29 TICK 引擎：独立线程，3s 采样持仓股内外盘（正式版才有 get_market_snapshot）
    # 注意：它与 one_round() 共用正式版通道，靠 server._tq_call 的互斥锁排队；
    # 全票扫描那 20s 里 TICK 会降频，属可接受空窗（10min 才一次）。
    try:
        import threading
        from gator_v2 import tick_engine as TE
        th = threading.Thread(target=TE.run, args=(tq, server),
                              name="pos-tick", daemon=True)
        th.start()
        print("[prod] TICK 引擎线程已启动", flush=True)
    except Exception as e:
        print(f"[prod] TICK 引擎启动失败: {type(e).__name__} {e}", flush=True)
    while True:
        try:
            one_round()
        except Exception as e:
            print(f"[prod] 本轮异常: {type(e).__name__} {e}", flush=True)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
