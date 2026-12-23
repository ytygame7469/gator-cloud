# -*- coding: utf-8 -*-
"""东财实时源（纯云端版唯一行情源，无通达信 TQ 依赖）。
push2 ulist/clist + push2ex 涨跌停池；每条数据带 source/as_of/scope。
"""
import json, time, urllib.request, urllib.parse
from datetime import datetime, timezone, timedelta
CST = timezone(timedelta(hours=8))
HOSTS = ["push2.eastmoney.com", "82.push2.eastmoney.com", "48.push2.eastmoney.com"]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
def _now(): return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
def _get(path, host=None):
    last = None
    for _round in range(3):
     for h in ([host] if host else HOSTS):
        try:
            req = urllib.request.Request(f"https://{h}{path}",
                headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
     time.sleep(1.5)
    raise RuntimeError(f"eastmoney unreachable: {type(last).__name__}")
def secid(code):
    code = str(code).strip().lower().removeprefix("sh").removeprefix("sz").removeprefix("bj")
    return ("1." if code.startswith(("6", "9", "5")) else "0.") + code
INDICES = [("1.000001","上证指数"),("0.399001","深证成指"),("0.399006","创业板指"),
           ("1.000688","科创50"),("1.000300","沪深300"),("1.000852","中证1000")]
def indices():
    ids = ",".join(i for i, _ in INDICES)
    d = _get(f"/api/qt/ulist.np/get?fltt=2&fields=f12,f14,f2,f3,f4,f6&secids={ids}")
    out = []
    for x in (d.get("data") or {}).get("diff") or []:
        out.append({"code": x.get("f12"), "name": x.get("f14"), "price": x.get("f2"),
                    "pct": x.get("f3"), "chg": x.get("f4"), "amount_yi": round((x.get("f6") or 0)/1e8, 2)})
    return {"source": "eastmoney push2 ulist", "as_of": _now(), "scope": "六指数", "indices": out}
FS_ALL = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"  # 深主板/创业板/沪主板/科创板/北交所
def breadth():
    """全市场涨跌家数：clist 分页拉全量 f3 分布（沪深北三市含ST），pz 上限100。"""
    from concurrent.futures import ThreadPoolExecutor
    def page(pn):
        q = urllib.parse.urlencode({"pn":pn,"pz":100,"po":1,"np":1,"fltt":2,"invt":2,"fid":"f3",
            "fs":FS_ALL,"fields":"f12,f3,f6"})
        d = _get(f"/api/qt/clist/get?{q}")
        data = d.get("data") or {}
        return data.get("total") or 0, data.get("diff") or []
    total, rows = page(1)
    pages = (total + 99)//100
    if pages > 1:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for fut in [ex.submit(page, pn) for pn in range(2, pages+1)]:
                try:
                    rows += fut.result()[1]
                except Exception:
                    pass  # 缺页如实反映在 total<5939，口径标注 partial
    up = sum(1 for r in rows if isinstance(r.get("f3"),(int,float)) and r["f3"] > 0)
    dn = sum(1 for r in rows if isinstance(r.get("f3"),(int,float)) and r["f3"] < 0)
    flat = len(rows) - up - dn
    amt = round(sum(r["f6"] for r in rows if isinstance(r.get("f6"),(int,float)))/1e8, 2)
    return {"source":"eastmoney push2 clist","as_of":_now(),"scope":"沪深北三市含ST",
            "total":len(rows),"partial":len(rows)<total,"up":up,"down":dn,"flat":flat,"amount_yi":amt}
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
    d = _get(f"/api/qt/clist/get?{q}")
    rows = [{"code":r.get("f12"),"name":r.get("f14"),"price":r.get("f2"),"pct":r.get("f3"),
             "amount_yi":round((r["f6"] if isinstance(r.get("f6"),(int,float)) else 0)/1e8,2),"turnover":r.get("f8")}
            for r in (d.get("data") or {}).get("diff") or []]
    return {"source":"eastmoney push2 clist","as_of":_now(),"scope":"沪深北三市涨幅榜","rows":rows}
def limit_pool(kind="ZT", date=None):
    date = date or datetime.now(CST).strftime("%Y%m%d")
    path = (f"/getTopic{kind}Pool?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt"
            f"&Pageindex=0&pagesize=10000&sort=fbt:asc&date={date}")
    try:
        d = _get(path, host="push2ex.eastmoney.com")
        pool = ((d.get("data") or {}).get("pool")) or []
        return {"source":f"eastmoney push2ex {kind}Pool","as_of":_now(),"date":date,
                "count":len(pool),"rows":[{"code":r.get("c"),"name":r.get("n"),
                "pct":round((r.get("zdp") or 0),2),"boards":r.get("lbc")} for r in pool[:100]]}
    except Exception as e:
        return {"source":f"eastmoney push2ex {kind}Pool","as_of":_now(),"date":date,
                "count":None,"error":str(e),"rows":[]}
def da_infosource(url=None):
    import os
    url = url or os.environ.get("DA_INFOSOURCE_URL",
        "https://8766-6aea2a0e-11d0-4e33-b32f-789e7d18eed3.daytonaproxy01.net/infosource.json")
    req = urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0","Accept":"application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read().decode("utf-8"))
    return {"generated_at":d.get("generated_at"),"phase":d.get("phase"),
            "verdict":d.get("verdict"),"themes":d.get("themes"),
            "ai_judgment":d.get("ai_judgment"),"errors":d.get("errors")}
