# -*- coding: utf-8 -*-
"""候选池/打板「入选时指标」真实计算（从本地通达信 .day 原始日K + 实时报价现算）。

存在理由（三轮复验 P0-3）：
  `server.py::_track_sync` 的次日打板兜底分支曾写死 `"close": None, "pct": None`，
  导致 m28 候选池 6 只票的「入选时」5 个指标全是 None/--；且 m27 的 `tech` 在缺
  日K指标时给占位中性分 22.5（tech_ok=False）。**指标要么真算、要么显式标降级**，
  不能拿空值/中性值假装结果。

口径（可复核，写进返回字段 `method`）：
  · 数据源一：通达信测试版日K `D:\\new_tdx_hd_test\\vipdoc\\{sh,sz}\\lday\\{code}.day`
    （32 字节/条：date, open, high, low, close, amount, vol, reserved；价格单位分，
    vol 单位股）。测试版优先，与主服务 8643 的 TQ 通道同源；测试版缺文件再退正式版。
  · 数据源二：实时报价（8643 `/api/quote` → `tq.get_pricevol`）：price / last_close /
    pct / volume（volume 单位=手）。
  · 60 日窗口 = 最近 59 根历史日K + 今日实时一根（高/低用实时价，报价无高低价时用现价）；
    pos60 = (现价 − 60日最低) / (60日最高 − 60日最低) × 100
    ma5   = 最近 4 根历史收盘 + 现价 的均值；vs_ma5 = (现价/ma5 − 1) × 100
    vr    = 今日截至现刻累计量(手) / 前 20 个交易日均量(手)   ← **未做时间权重折算**
            （盘中读数天然偏小，字段名 vr_src 标注 "intraday_raw"）
  · 无行情/无日K 时返回 None 并在 `missing` 里写原因，调用方必须显式展示降级，不许编数。
"""
import struct
from datetime import datetime
from pathlib import Path

TDX_ROOTS = [Path(r"D:\new_tdx_hd_test\vipdoc"), Path(r"D:\new_tdx64\vipdoc")]
DAY_BYTES = 32
DEFAULT_BARS = 70


def _mkt(code6):
    c = str(code6).strip()
    if c.startswith(("6", "9")):
        return "sh"
    if c.startswith(("0", "2", "3")):
        return "sz"
    if c.startswith(("4", "8")):
        return "bj"
    return None


def day_path(code6):
    """6 位代码 → 本地 .day 路径（测试版优先，缺则正式版）；都没有返 None。"""
    mk = _mkt(code6)
    if not mk:
        return None
    for root in TDX_ROOTS:
        p = root / mk / "lday" / f"{mk}{code6}.day"
        if p.exists():
            return p
    return None


def read_day(code6, max_bars=DEFAULT_BARS, path=None):
    """读最近 max_bars 根日K（升序）。返回 [{d,o,h,l,c,amt,vol}]；文件缺失返回 []。"""
    p = Path(path) if path else day_path(code6)
    if not p or not p.exists():
        return []
    try:
        b = p.read_bytes()
    except Exception:
        return []
    n = len(b) // DAY_BYTES
    out = []
    for i in range(max(0, n - max_bars), n):
        r = b[i * DAY_BYTES:(i + 1) * DAY_BYTES]
        try:
            d, o, h, l, c, amt, vol, _ = struct.unpack("<IIIIIfII", r)
        except Exception:
            continue
        if not d or c <= 0:
            continue
        out.append({"d": int(d), "o": o / 100.0, "h": h / 100.0, "l": l / 100.0,
                    "c": c / 100.0, "amt": float(amt), "vol": int(vol)})
    return out


def compute(code6, quote=None, today=None, path=None):
    """单票指标真实计算。quote: {price,last_close,pct,volume,high,low}（可为 None）。

    返回 dict：
      ok, missing[], close, pct, ma5, vs_ma5, pos60, pct_pos60(=pos60), vr,
      hi60, lo60, avg20_hand, vol_hand, day_last, bar_n, src, method, as_of
    """
    today = str(today or datetime.now().strftime("%Y%m%d"))
    q = quote or {}
    price = q.get("price")
    bars = read_day(code6, path=path)
    missing = []
    dp = day_path(code6) if not path else Path(path)
    if not bars:
        missing.append("tdx_day_missing")
    # 若 .day 已含今日根，盘中那根不完整——剔掉，用实时一根替换
    hist = [b for b in bars if str(b["d"]) != today]
    if not price:
        if hist:
            price = hist[-1]["c"]
        else:
            return {"ok": False, "missing": missing + ["quote_missing"], "close": None,
                    "pct": None, "ma5": None, "vs_ma5": None, "pos60": None,
                    "pct_pos60": None, "vr": None, "src": "none",
                    "method": "无行情无日K", "as_of": None}
        missing.append("quote_missing_use_day_close")
    if len(hist) < 20:
        missing.append("history_lt20")
    prev_close = q.get("last_close") or (hist[-1]["c"] if hist else None)
    pct = q.get("pct")
    if pct is None and price and prev_close:
        pct = round((price / prev_close - 1) * 100, 2)
    hi = q.get("high")
    lo = q.get("low")
    today_bar = {"h": hi if hi else price, "l": lo if lo else price, "c": price}
    win = hist[-59:] + [today_bar]
    hi60 = max(b["h"] for b in win)
    lo60 = min(b["l"] for b in win)
    pos60 = round((price - lo60) / (hi60 - lo60) * 100, 1) if hi60 > lo60 else None
    tail = [b["c"] for b in hist[-4:]] + [price]
    ma5 = round(sum(tail) / len(tail), 3)
    vs_ma5 = round((price / ma5 - 1) * 100, 2) if ma5 else None
    vol_hand = q.get("volume")
    avg20_hand = None
    vr = None
    if len(hist) >= 20:
        avg20_hand = round(sum(b["vol"] for b in hist[-20:]) / 20 / 100.0, 1)
        if vol_hand and avg20_hand:
            vr = round(vol_hand / avg20_hand, 2)
    if vr is None:
        missing.append("vr_unavailable")
    src = ("tq.get_pricevol+tdx.day" if q.get("price") else "tdx.day")
    return {
        "ok": bool(price and pos60 is not None and vs_ma5 is not None),
        "missing": missing,
        "close": price, "pct": pct,
        "ma5": ma5, "vs_ma5": vs_ma5,
        "pos60": pos60, "pct_pos60": pos60,
        "vr": vr, "vr_src": "intraday_raw",
        "hi60": hi60, "lo60": lo60,
        "avg20_hand": avg20_hand, "vol_hand": vol_hand,
        "day_last": hist[-1]["d"] if hist else None,
        "day_last_close": hist[-1]["c"] if hist else None,
        "bar_n": len(hist), "src": src,
        "day_file": str(dp) if dp else None,
        "as_of": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "method": ("pos60=(px-lo60)/(hi60-lo60)*100，窗口=最近59根.day+今日实时；"
                   "ma5=近4根收盘+现价均值；vr=今日累计量(手)/前20日均量(手)，盘中未做时间折算"),
    }


def fill_track_items(items, quotes, today=None):
    """给 m28 items 里「入选时」指标为空的票补齐真算值。

    返回 (items, details)；items 为新列表（深拷贝代价小：只改 dict 浅拷贝）。
    只补 None 字段，不覆盖已有真值；每个补过的 item 写 `metric_src`/`metric_as_of`/
    `metric_missing`，保证「算出来的」和「原有」可区分，且缺失原因上墙。
    """
    out, details = [], []
    for it in items or []:
        it = dict(it)
        code = str(it.get("code") or "")
        need = any(it.get(k) is None for k in
                   ("pick_price", "pick_pct", "pos60", "vs_ma5", "vr"))
        if need and code:
            m = compute(code, (quotes or {}).get(code), today=today)
            if it.get("pick_price") is None and m.get("close") is not None:
                it["pick_price"] = m["close"]
            if it.get("pick_pct") is None and m.get("pct") is not None:
                it["pick_pct"] = m["pct"]
            if it.get("pos60") is None and m.get("pos60") is not None:
                it["pos60"] = m["pos60"]
            if it.get("vs_ma5") is None and m.get("vs_ma5") is not None:
                it["vs_ma5"] = m["vs_ma5"]
            if it.get("vr") is None and m.get("vr") is not None:
                it["vr"] = m["vr"]
            it["metric_src"] = m.get("src")
            it["metric_as_of"] = m.get("as_of")
            it["metric_vr_src"] = m.get("vr_src")
            it["metric_missing"] = m.get("missing") or []
            it["metric_method"] = m.get("method")
            details.append({"code": code, "name": it.get("name"),
                            "pick_price": it.get("pick_price"),
                            "pick_pct": it.get("pick_pct"),
                            "pos60": it.get("pos60"), "vs_ma5": it.get("vs_ma5"),
                            "vr": it.get("vr"), "ma5": m.get("ma5"),
                            "hi60": m.get("hi60"), "lo60": m.get("lo60"),
                            "avg20_hand": m.get("avg20_hand"),
                            "vol_hand": m.get("vol_hand"),
                            "missing": m.get("missing"), "src": m.get("src"),
                            "method": m.get("method"), "as_of": m.get("as_of")})
        out.append(it)
    return out, details


def board_tech(code6, quote=None, today=None):
    """打板清单的日K技术分（与 server._pick_score 的 5 项同阈值），替代占位 22.5。"""
    m = compute(code6, quote, today=today)
    if not m.get("ok"):
        return None, m
    parts = {}
    near5 = m.get("vs_ma5")
    parts["距5日线"] = 10 if near5 is not None and 0 <= near5 <= 8 else \
        6 if near5 is not None and 8 < near5 <= 15 else \
        7 if near5 is not None and -2 <= near5 < 0 else \
        4 if near5 is not None and -5 <= near5 < -2 else 2
    # 20 日线：用同一份 .day 的 20 日均值
    bars = read_day(code6)
    hist = [b for b in bars if str(b["d"]) != today] if today else bars
    px = m["close"]
    if len(hist) >= 20:
        ma20 = sum(b["c"] for b in hist[-20:]) / 20
        vs20 = (px / ma20 - 1) * 100 if ma20 else None
    else:
        vs20 = None
    parts["距20日线"] = 10 if vs20 is not None and vs20 >= 0 else 4
    vr20 = None
    if len(hist) >= 20:
        avg20 = sum(b["vol"] for b in hist[-20:]) / 20 / 100.0
        if avg20 and m.get("vol_hand"):
            vr20 = m["vol_hand"] / avg20
    parts["20日量比"] = 10 if vr20 is not None and vr20 >= 2 else 7 if vr20 and vr20 >= 1.5 \
        else 4 if vr20 and vr20 >= 1 else 2
    # 距 60 日高
    space = (m["hi60"] / px - 1) * 100 if px else None
    parts["距60日高"] = 8 if space is not None and space <= 1 else \
        6 if space is not None and space <= 6 else \
        4 if space is not None and space <= 15 else 2
    # 20 日位置（chg20）
    chg20 = None
    if len(hist) >= 21:
        chg20 = (px / hist[-21]["c"] - 1) * 100
    parts["20日位置"] = 7 if chg20 is not None and -10 <= chg20 <= 15 else \
        5 if chg20 is not None and 15 < chg20 <= 30 else 2
    tech = sum(parts.values())
    return {"tech": round(tech, 1), "tech_ok": True, "parts": parts,
            "vs_ma20": round(vs20, 2) if vs20 is not None else None,
            "vr20": round(vr20, 2) if vr20 is not None else None,
            "chg20": round(chg20, 2) if chg20 is not None else None,
            "src": m["src"], "as_of": m["as_of"],
            "method": m["method"]}, m


if __name__ == "__main__":
    import json
    import sys
    codes = sys.argv[1:] or ["603178"]
    for c in codes:
        print(json.dumps(compute(c), ensure_ascii=False, indent=1))
