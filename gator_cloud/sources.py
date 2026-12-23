# -*- coding: utf-8 -*-
"""多源降级：东财主源 → 新浪 → 腾讯；同花顺 hithink / Wind 需 Key 走环境变量可选接入。
任一源断自动切换，每条标注 source/as_of/scope；双源涨跌幅差 >0.3pct 标注存疑。
"""
import json, os, re, urllib.request
from . import eastmoney as em

def _prefix(code):
    code = str(code)[-6:]
    return ("sh" if code.startswith(("6", "9", "5")) else "sz") + code

def sina_quotes(codes):
    lst = ",".join(_prefix(c) for c in codes)
    req = urllib.request.Request(f"https://hq.sinajs.cn/list={lst}",
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"})
    with urllib.request.urlopen(req, timeout=10) as r:
        text = r.read().decode("gbk", errors="ignore")
    out = {}
    for m in re.finditer(r'hq_str_(\w+)="([^"]*)"', text):
        f = m.group(2).split(",")
        if len(f) < 4 or not f[3]:
            continue
        code = m.group(1)[-6:]
        px, last = float(f[3]), float(f[2] or 0)
        if px <= 0:
            px = last
        out[code] = {"code": code, "name": f[0], "price": px, "last_close": last,
                     "pct": round((px / last - 1) * 100, 2) if last else None,
                     "src": "sina", "as_of": em._now()}
    return out

def tencent_quotes(codes):
    lst = ",".join(_prefix(c) for c in codes)
    req = urllib.request.Request(f"https://qt.gtimg.cn/q={lst}",
        headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        text = r.read().decode("gbk", errors="ignore")
    out = {}
    for m in re.finditer(r'v_(\w+)="([^"]+)"', text):
        f = m.group(2).split("~")
        if len(f) < 33:
            continue
        code = m.group(1)[-6:]
        px = float(f[3] or 0)
        if px <= 0:
            continue
        out[code] = {"code": code, "name": f[1], "price": px,
                     "last_close": float(f[4] or 0), "pct": float(f[32] or 0),
                     "src": "tencent", "as_of": em._now()}
    return out

def optional_sources_status():
    return {"hithink": "configured" if os.environ.get("HITHINK_API_KEY") else "no_key_env",
            "wind": "configured" if os.environ.get("WIND_API_KEY") else "no_key_env",
            "note": "同花顺/Wind 填环境变量后接入交叉验证，未配置不冒充已接入"}

def quotes_multi(codes):
    """东财主源，缺票/断源自动降级新浪→腾讯；双源核对标存疑。"""
    codes = [str(c)[-6:] for c in codes if c]
    out, tried = {}, []
    for name, fn in (("eastmoney", em.quotes), ("sina", sina_quotes), ("tencent", tencent_quotes)):
        missing = [c for c in codes if c not in out]
        if not missing:
            break
        tried.append(name)
        try:
            got = fn(missing)
        except Exception:
            got = {}
        for c, q in got.items():
            if c in out:
                continue
            out[c] = q
    # 双源抽查存疑：东财价 vs 新浪价
    if out and "eastmoney" in tried:
        try:
            chk = sina_quotes(list(out)[:20])
            for c, q in chk.items():
                base = out.get(c)
                if base and q.get("pct") is not None and base.get("pct") is not None \
                        and abs(q["pct"] - base["pct"]) > 0.3:
                    base["suspect"] = f"口径存疑: {base['src']} pct={base['pct']} vs sina pct={q['pct']}"
        except Exception:
            pass
    return {"source": "+".join(sorted({q["src"] for q in out.values()})) or "none",
            "as_of": em._now(), "scope": "个股实时行情多源降级",
            "tried": tried, "quotes": out, "optional": optional_sources_status()}
