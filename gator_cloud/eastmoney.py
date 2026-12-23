# -*- coding: utf-8 -*-
"""东财实时源（纯云端版行情主源，无通达信 TQ 依赖）。
push2 ulist/clist + push2ex 涨跌停池；每条数据带 source/as_of/scope。

涨跌家数（breadth）：
· clist 分页逐页重试 + 指数退避 + 降频（2 并发、页间小延迟），只认完整结果；
· 成功结果原子写入本地缓存 gator_cloud/data/breadth_cache.json（已进 .gitignore）；
· 东财断连 → 新浪全市场 hs_a 翻页兜底（完整翻到自然末页才算数）；
· 两源都断 → 返回上一份好数据并标注 stale=true / 保留原始 as_of，不编数、不空白。
"""
import json, os, tempfile, time, urllib.request, urllib.parse
from datetime import datetime, timezone, timedelta
from pathlib import Path
CST = timezone(timedelta(hours=8))
HOSTS = ["push2.eastmoney.com", "82.push2.eastmoney.com", "48.push2.eastmoney.com"]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
def _now(): return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
def _get(path, host=None, attempts=3, base_sleep=1.0, timeout=10):
    """带指数退避的多主机重试；全部失败抛 RuntimeError。"""
    last = None
    for rnd in range(attempts):
        for h in ([host] if host else HOSTS):
            try:
                req = urllib.request.Request(f"https://{h}{path}",
                    headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/",
                             "Accept": "application/json", "Connection": "close"})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read().decode("utf-8"))
            except Exception as e:
                last = e
        if rnd < attempts - 1:
            time.sleep(base_sleep * (2 ** rnd))
    raise RuntimeError(f"eastmoney unreachable: {type(last).__name__}: {last}")

def secid(code):
    code = str(code).strip().lower().removeprefix("sh").removeprefix("sz").removeprefix("bj")
    return ("1." if code.startswith(("6", "9", "5")) else "0.") + code
INDICES = [("1.000001","上证指数"),("0.399001","深证成指"),("0.399006","创业板指"),
           ("1.000688","科创50"),("1.000300","沪深300"),("1.000852","中证1000")]
def indices():
    ids = ",".join(i for i, _ in INDICES)
    d = _get(f"/api/qt/ulist.np/get?fltt=2&fields=f12,f14,f2,f3,f4,f6&secids={ids}", attempts=1, timeout=6)  # 快失败切新浪兜底，勿拖过分段超时
    out = []
    for x in (d.get("data") or {}).get("diff") or []:
        out.append({"code": x.get("f12"), "name": x.get("f14"), "price": x.get("f2"),
                    "pct": x.get("f3"), "chg": x.get("f4"), "amount_yi": round((x.get("f6") or 0)/1e8, 2)})
    return {"source": "eastmoney push2 ulist", "as_of": _now(), "scope": "六指数", "indices": out}

FS_ALL = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"  # 深主板/创业板/沪主板/科创板/北交所
BREADTH_SCOPE = "沪深北三市含ST"
BREADTH_CACHE_VERSION = 1

def _cache_path():
    p = os.environ.get("GATOR_BREADTH_CACHE")
    if p:
        return Path(p)
    return Path(__file__).resolve().parent / "data" / "breadth_cache.json"

def _cache_read():
    p = _cache_path()
    if not p.exists():
        return None
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
        data = doc.get("data") if isinstance(doc, dict) else None
        if isinstance(data, dict) and data.get("as_of") and data.get("total") is not None:
            return doc
    except Exception:
        pass
    return None

def _cache_write(data):
    """原子写缓存（Windows 上 os.replace 遇 WinError 5 重试）。失败不影响主流程。"""
    p = _cache_path()
    data = {k: v for k, v in data.items()
            if k not in ("stale", "stale_reason", "stale_since", "cache_saved_at")}
    data["stale"] = False
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps({"version": BREADTH_CACHE_VERSION, "saved_at": _now(), "data": data},
                         ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(prefix=".breadth_", dir=str(p.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(raw)
            for i in range(4):
                try:
                    os.replace(tmp, p)
                    break
                except PermissionError:
                    if i == 3:
                        raise
                    time.sleep(0.05 * (i + 1))
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass
        return True
    except Exception:
        return False

def _breadth_eastmoney():
    """clist 全量分页（涨跌幅降序只是排序，统计全量分布）。缺页即判定不完整。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    def page(pn):
        q = urllib.parse.urlencode({"pn": pn, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
            "fid": "f3", "fs": FS_ALL, "fields": "f12,f3,f6"})
        # 单页 3 次尝试 + 退避；页间降频在提交处控制
        d = _get(f"/api/qt/clist/get?{q}", attempts=1, base_sleep=0.4, timeout=6)
        data = d.get("data") or {}
        return data.get("total") or 0, data.get("diff") or []

    total, rows = page(1)
    if not total:
        raise RuntimeError("eastmoney clist returned total=0")
    pages = (total + 99) // 100
    missing = []
    if pages > 1:
        with ThreadPoolExecutor(max_workers=2) as ex:
            futs = {}
            for pn in range(2, pages + 1):
                futs[ex.submit(page, pn)] = pn
                time.sleep(0.08)  # 降频，避免一次性打满触发断连
            for fut in as_completed(futs):
                pn = futs[fut]
                try:
                    rows += fut.result()[1]
                except Exception as e:
                    missing.append((pn, f"{type(e).__name__}: {e}"))
    if missing:
        raise RuntimeError(f"eastmoney breadth incomplete: {len(missing)}/{pages} pages failed "
                           f"(first page {missing[0][0]}: {missing[0][1]})")
    up = sum(1 for r in rows if isinstance(r.get("f3"), (int, float)) and r["f3"] > 0)
    dn = sum(1 for r in rows if isinstance(r.get("f3"), (int, float)) and r["f3"] < 0)
    flat = len(rows) - up - dn
    amt = round(sum(r["f6"] for r in rows if isinstance(r.get("f6"), (int, float))) / 1e8, 2)
    return {"source": "eastmoney push2 clist", "as_of": _now(), "scope": BREADTH_SCOPE,
            "total": len(rows), "partial": len(rows) < total, "up": up, "down": dn,
            "flat": flat, "amount_yi": amt, "pages": pages, "stale": False}

def breadth():
    """全市场涨跌家数：东财主源 → 新浪兜底 → 本地缓存（stale=true 保留原始 as_of）。"""
    # 同花顺全市场快照优先（一次全量约10秒）；东财 clist 云端常挂死只作第二源
    try:
        from .sources import hithink_breadth
        res = hithink_breadth()
        res["cache_as_of"] = res["as_of"]
        _cache_write(res)
        return res
    except Exception as e:
        hithink_err = f"{type(e).__name__}: {e}"
    em_err = None
    try:
        # 东财 clist 云端经常断连/挂死：给 20 秒预算，超时直接切新浪，不拖整轮
        from concurrent.futures import ThreadPoolExecutor as _TPE
        _ex = _TPE(max_workers=1)
        try:
            res = _ex.submit(_breadth_eastmoney).result(timeout=20)
        finally:
            _ex.shutdown(wait=False)
        res["stale"] = False
        res["cache_as_of"] = res["as_of"]
        _cache_write(res)
        return res
    except Exception as e:
        em_err = f"{type(e).__name__}: {e}"

    # 新浪全市场兜底（独立翻页，完整性闸门：必须翻到自然末页）
    try:
        from .sources import sina_breadth
        res = sina_breadth()
        res["stale"] = False
        res["fallback_from"] = "eastmoney"
        res["fallback_reason"] = em_err[:160]
        res["cache_as_of"] = res["as_of"]
        _cache_write(res)
        return res
    except Exception as e:
        sina_err = f"{type(e).__name__}: {e}"

    cached = _cache_read()
    if cached:
        data = dict(cached.get("data") or {})
        data["stale"] = True
        data["stale_reason"] = f"同花顺失败({hithink_err[:80]})；东财断连({em_err[:80]})；新浪兜底失败({sina_err[:80]})"
        data["stale_since"] = _now()
        data["cache_saved_at"] = cached.get("saved_at")
        # 原始 as_of 保持不变：页面据此明示「家数数据截至 HH:MM，源断连用缓存」
        return data

    # 无缓存：如实返回错误空态，不编数
    return {"source": "none", "as_of": _now(), "scope": BREADTH_SCOPE,
            "total": None, "partial": True, "up": None, "down": None, "flat": None,
            "amount_yi": None, "stale": True,
            "error": f"eastmoney: {em_err}; sina: {sina_err}; no_cache"}

def quotes(codes):
    codes = [str(c).strip().lower().removeprefix("sh").removeprefix("sz").removeprefix("bj") for c in codes if c]
    if not codes: return {}
    ids = ",".join(secid(c) for c in codes)
    d = _get(f"/api/qt/ulist.np/get?fltt=2&fields=f12,f14,f2,f3,f5,f6,f15,f16,f17,f18&secids={ids}")
    out = {}
    for x in (d.get("data") or {}).get("diff") or []:
        px = x.get("f2")
        preopen = px in (None, "-", 0)
        if preopen: px = x.get("f18")
        if px in (None, "-", 0): continue
        out[x["f12"]] = {"code":x["f12"],"name":x.get("f14"),"price":px,"preopen_last_close":preopen,"pct":x.get("f3"),
            "vol":x.get("f5"),"amount":x.get("f6"),"high":x.get("f15"),"low":x.get("f16"),
            "open":x.get("f17"),"last_close":x.get("f18"),"src":"eastmoney","as_of":_now()}
    return out
def gainers(n=30):
    q = urllib.parse.urlencode({"pn":1,"pz":n,"po":1,"np":1,"fltt":2,"invt":2,"fid":"f3",
        "fs":FS_ALL,"fields":"f12,f14,f2,f3,f6,f8"})
    d = _get(f"/api/qt/clist/get?{q}", attempts=3, base_sleep=0.6)
    rows = [{"code":r.get("f12"),"name":r.get("f14"),"price":r.get("f2"),"pct":r.get("f3"),
             "amount_yi":round((r["f6"] if isinstance(r.get("f6"),(int,float)) else 0)/1e8,2),"turnover":r.get("f8")}
            for r in (d.get("data") or {}).get("diff") or []]
    return {"source":"eastmoney push2 clist","as_of":_now(),"scope":"沪深北三市涨幅榜","rows":rows}
def limit_pool(kind="ZT", date=None):
    date = date or datetime.now(CST).strftime("%Y%m%d")
    scope = "涨停池(沪深北含ST)" if kind == "ZT" else "跌停池(沪深北含ST)"
    sort = "fbt:asc" if kind == "ZT" else "lbt:asc"  # DT池用fbt排序会返回空pool(tc有数)
    path = (f"/getTopic{kind}Pool?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt"
            f"&Pageindex=0&pagesize=10000&sort={sort}&date={date}")
    try:
        d = _get(path, host="push2ex.eastmoney.com", attempts=2, base_sleep=0.5)
        pool = ((d.get("data") or {}).get("pool")) or []
        return {"source":f"eastmoney push2ex {kind}Pool","as_of":_now(),"scope":scope,"date":date,
                "count":(d.get("data") or {}).get("tc", len(pool)),"rows":[{"code":r.get("c"),"name":r.get("n"),
                "pct":round((r.get("zdp") or 0),2),"boards":r.get("lbc")} for r in pool[:100]]}
    except Exception as e:
        return {"source":f"eastmoney push2ex {kind}Pool","as_of":_now(),"scope":scope,"date":date,
                "count":None,"error":str(e),"rows":[]}
def da_infosource(url=None):
    import os
    url = url or os.environ.get("DA_INFOSOURCE_URL",
        "https://8766-6aea2a0e-11d0-4e33-b32f-789e7d18eed3.daytonaproxy01.net/infosource.json")
    req = urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0","Accept":"application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read().decode("utf-8"))
    return {"source": "DA infosource.json", "as_of": d.get("generated_at") or _now(),
            "scope": "AI盘面判断/题材/风险(DA资讯)",
            "generated_at":d.get("generated_at"),"phase":d.get("phase"),
            "verdict":d.get("verdict"),"themes":d.get("themes"),
            "ai_judgment":d.get("ai_judgment"),"errors":d.get("errors")}


def boards(n=15):
    """行业/概念板块涨幅榜（东财 clist 单页，云端可通；全量分页才挂）。"""
    out = {}
    for fs, key in [("m:90+t:2", "industry"), ("m:90+t:3", "concept")]:
        q = urllib.parse.urlencode({"pn": 1, "pz": n, "po": 1, "np": 1, "fltt": 2,
            "invt": 2, "fid": "f3", "fs": fs,
            "fields": "f12,f14,f3,f6,f104,f105,f128,f136"})
        d = _get(f"/api/qt/clist/get?{q}", attempts=1, timeout=5)  # 5秒硬超时快失败走缓存stale
        out[key] = [{"code": r.get("f12"), "name": r.get("f14"), "pct": r.get("f3"),
                     "amount_yi": round((r["f6"] if isinstance(r.get("f6"), (int, float)) else 0) / 1e8, 1),
                     "up": r.get("f104"), "down": r.get("f105"),
                     "leader": r.get("f128"), "leader_pct": r.get("f136")}
                    for r in (d.get("data") or {}).get("diff") or []]
    result = {"source": "eastmoney push2 clist 板块", "as_of": _now(),
              "scope": "行业/概念板块涨幅榜", **out}
    try:
        cp = _cache_path().parent / "boards_cache.json"
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return result

def boards_cached():
    """板块榜：东财断连时用上一份好数据并明示 stale，不空白不编数。"""
    try:
        return boards()
    except Exception as e:
        cp = _cache_path().parent / "boards_cache.json"
        if cp.exists():
            cached = json.loads(cp.read_text(encoding="utf-8"))
            cached["stale"] = True
            cached["stale_reason"] = f"{type(e).__name__}: {e}"
            return cached
        raise
