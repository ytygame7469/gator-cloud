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
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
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


def sina_breadth(max_pages=80, workers=8, batch=16):
    """新浪全市场涨跌家数兜底（node=hs_a，沪深北含ST；amount 单位元→亿元）。

    完整性闸门：必须翻到自然末页（某页 <100 条/空）且总数合理，否则抛错不冒充截面。
    任一分页失败（重试后）同样判本次失败，交由上层用缓存/报错。
    """
    import time as _time
    from concurrent.futures import ThreadPoolExecutor

    def expected_count():
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "Market_Center.getHQNodeStockCount?node=hs_a")
        for rnd in range(3):
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    return int(r.read().decode("gbk", errors="ignore").strip().strip('"'))
            except Exception:
                if rnd < 2:
                    _time.sleep(0.4 * (2 ** rnd))
        return None

    def fetch(page):
        # 按 symbol 升序翻页：盘中涨跌幅排序会随行情跳动导致跨页漂移，symbol 静态稳定
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "Market_Center.getHQNodeData?page=%d&num=100&sort=symbol"
               "&asc=1&node=hs_a&symbol=&_s_r_a=init" % page)
        last = None
        for rnd in range(3):
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    txt = r.read().decode("gbk", errors="ignore")
                return json.loads(txt) if txt.strip() else []
            except Exception as e:
                last = e
                if rnd < 2:
                    _time.sleep(0.5 * (2 ** rnd))
        raise RuntimeError(f"sina page {page} failed: {type(last).__name__}")

    # 先拿预期总数定页数：盘中某页偶发返回空/短页（限流）不能误判自然末页，
    # 非末页短页必须重试，仍短才判失败（2026-12-23 实测 5300/5583 提前结束）。
    exp = expected_count()
    total_pages = min(max_pages, (exp + 99) // 100) if exp else max_pages
    seen, rows, ended = set(), [], False
    for start in range(1, total_pages + 1, batch):
        pages = list(range(start, min(start + batch, total_pages + 1)))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(fetch, pages))
        for p, items in zip(pages, results):
            tries = 0
            while len(items) < 100 and p < total_pages and tries < 4:
                tries += 1
                _time.sleep(0.6 * tries)
                items = fetch(p)
            if len(items) < 100 and p < total_pages:
                raise RuntimeError(f"sina breadth incomplete: page {p} short ({len(items)}) after retries")
            if p == total_pages:
                ended = True
            for it in items:
                sym = str(it.get("symbol") or it.get("code") or "").strip().lower()
                if not sym or sym in seen:
                    continue
                seen.add(sym)
                rows.append(it)
    min_rows = max(5000, (exp or 0) - 20) if exp else 5000
    if not ended:
        raise RuntimeError(f"sina breadth incomplete: no natural end within {max_pages} pages (rows={len(rows)}, expected={exp})")
    if len(rows) < min_rows:
        raise RuntimeError(f"sina breadth incomplete: only {len(rows)} rows (expected={exp}, min={min_rows})")

    up = dn = flat = 0
    amt = 0.0
    for it in rows:
        try:
            pct = float(it.get("changepercent") or 0)
        except (TypeError, ValueError):
            pct = 0.0
        if pct > 0:
            up += 1
        elif pct < 0:
            dn += 1
        else:
            flat += 1
        try:
            amt += float(it.get("amount") or 0)
        except (TypeError, ValueError):
            pass
    return {"source": "sina Market_Center hs_a", "as_of": em._now(),
            "scope": "沪深北三市含ST（新浪hs_a口径）", "total": len(rows), "partial": False,
            "up": up, "down": dn, "flat": flat, "amount_yi": round(amt / 1e8, 2),
            "pages": (len(rows) + 99) // 100, "stale": False}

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

def hithink_breadth():
    """同花顺 hithink 全市场快照算涨跌家数（免费 Key 走 Muse 连接器 helper，密钥不入仓）。
    一次调用全量约 5587 只、实测约 10 秒；helper 不存在/失败抛错交上层降级。"""
    import subprocess, tempfile
    helper = os.environ.get(
        "HITHINK_HELPER",
        os.path.expanduser("~/workspace/custom-connectors/custom.hithink-finance/bin/client.py"))
    if not os.path.exists(helper):
        raise RuntimeError("hithink helper not found")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump({"limit": 6000, "offset": 0}, f)
        args_file = f.name
    try:
        out = subprocess.check_output(
            ["python3", helper, "--service", "a-share", "call-tool",
             "--name", "get_a_share_prices_snapshot", "--arguments-file", args_file],
            text=True, timeout=30)
    finally:
        try: os.remove(args_file)
        except Exception: pass
    doc = json.loads(out)
    inner = json.loads(doc["content"][0]["text"])
    if inner.get("code") != 0:
        raise RuntimeError(f"hithink code={inner.get('code')} {inner.get('message')}")
    items = (inner.get("data") or {}).get("item") or []
    if len(items) < 5000:
        raise RuntimeError(f"hithink breadth incomplete: {len(items)} items")
    up = sum(1 for x in items if (x.get("price_change_ratio_pct") or 0) > 0)
    dn = sum(1 for x in items if (x.get("price_change_ratio_pct") or 0) < 0)
    buckets = [("<-7%", -1e9, -7), ("-7~-5%", -7, -5), ("-5~-3%", -5, -3),
               ("-3~-1%", -3, -1), ("-1~0%", -1, 0), ("0~1%", 0, 1),
               ("1~3%", 1, 3), ("3~5%", 3, 5), ("5~7%", 5, 7), (">7%", 7, 1e9)]
    dist = [{"label": lab, "count": sum(1 for x in items
             if lo <= (x.get("price_change_ratio_pct") or 0) < hi)}
            for lab, lo, hi in buckets]
    top_amt = sorted(items, key=lambda x: x.get("turnover") or 0, reverse=True)[:20]
    top_gain = sorted(items, key=lambda x: x.get("price_change_ratio_pct") or 0,
                      reverse=True)[:20]
    # 东财涨跌停池断连时的推算兜底：按板块涨跌幅限制筛接近涨/跌停者。
    # 这是推算口径（无连板数、ST 5% 需名称确认），页面须标注，不得冒充东财池。
    def _limit_pct(code):
        code = str(code or "")
        if code.startswith(("688", "689", "300", "301")):
            return 20.0
        if code.startswith(("920", "4", "8")):
            return 30.0
        return 10.0
    cand_up = [x for x in items
               if _limit_pct(x.get("ticker")) - 0.35
               <= (x.get("price_change_ratio_pct") or 0)
               <= _limit_pct(x.get("ticker")) + 0.6]
    cand_dn = [x for x in items
               if -_limit_pct(x.get("ticker")) - 0.6
               <= (x.get("price_change_ratio_pct") or 0)
               <= -_limit_pct(x.get("ticker")) + 0.35]
    cand_up.sort(key=lambda x: x.get("turnover") or 0, reverse=True)
    cand_dn.sort(key=lambda x: x.get("turnover") or 0, reverse=True)
    # ST 主板 5% 档：先按涨跌幅圈候选，再用名称确认 ST（东财跌停池不含 ST，
    # 同花顺口径含 ST，两边差的就是这批）
    st_cand = [x for x in items if _limit_pct(x.get("ticker")) == 10.0
               and (4.65 <= (x.get("price_change_ratio_pct") or 0) <= 5.6
                    or -5.6 <= (x.get("price_change_ratio_pct") or 0) <= -4.65)]
    names = {}
    try:
        codes = [x["ticker"] for x in top_amt + top_gain + cand_up[:100] + cand_dn[:100] + st_cand[:200]]
        names = {c: q.get("name") for c, q in em.quotes(sorted(set(codes))).items()}
    except Exception:
        names = {}
    if len(names) < len(set(codes)) // 2:  # 东财断连时名称切新浪（ST确认靠名称）
        try:
            uniq = sorted(set(codes))
            for i in range(0, len(uniq), 80):
                for c, q in sina_quotes(uniq[i:i + 80]).items():
                    names.setdefault(c, q.get("name"))
        except Exception:
            pass
    for x in st_cand:
        if "ST" in (names.get(x.get("ticker")) or ""):
            pct = x.get("price_change_ratio_pct") or 0
            (cand_up if pct > 0 else cand_dn).append(x)
    # 主板 ST 为 5% 限制、无名称批量确认，推算口径不含 ST 5% 档，页面标注说明
    def row(x):
        return {"code": x.get("ticker"), "name": names.get(x.get("ticker")) or x.get("ticker"),
                "price": x.get("last_price"),
                "pct": round(x.get("price_change_ratio_pct") or 0, 2),
                "amount_yi": round((x.get("turnover") or 0) / 1e8, 2)}
    return {"source": "同花顺 hithink 全市场快照", "as_of": em._now(),
            "scope": "沪深北三市含ST（同花顺全A口径）", "total": len(items),
            "partial": False, "up": up, "down": dn, "flat": len(items) - up - dn,
            "amount_yi": round(sum(x.get("turnover") or 0 for x in items) / 1e8, 2),
            "distribution": dist,
            "top_amount": [row(x) for x in top_amt],
            "top_gainers": [row(x) for x in top_gain],
            "limit_up_approx": {"count": len(cand_up),
                                "rows": [{**row(x), "boards": None} for x in cand_up[:100]]},
            "limit_down_approx": {"count": len(cand_dn),
                                  "rows": [{**row(x), "boards": None} for x in cand_dn[:100]]},
            "stale": False}


def indices_multi():
    """六指数：东财主源，断连切新浪（指数代码显式前缀，000001是上证不是平安银行）。"""
    try:
        r = em.indices()
        if r.get("indices"):
            return r
        raise RuntimeError("eastmoney indices empty")
    except Exception as e:
        lst = "sh000001,sz399001,sz399006,sh000688,sh000300,sz399852"
        names = {"000001": "上证指数", "399001": "深证成指", "399006": "创业板指",
                 "000688": "科创50", "000300": "沪深300", "399852": "中证1000"}
        req = urllib.request.Request(f"https://hq.sinajs.cn/list={lst}",
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            text = resp.read().decode("gbk", errors="ignore")
        out = []
        for m in re.finditer(r'hq_str_\w{2}(\d{6})="([^"]*)"', text):
            f = m.group(2).split(",")
            if len(f) < 10 or not f[3]:
                continue
            px, last = float(f[3]), float(f[2] or 0)
            out.append({"code": m.group(1), "name": names.get(m.group(1), f[0]),
                        "price": px, "pct": round((px / last - 1) * 100, 2) if last else None,
                        "chg": round(px - last, 2),
                        "amount_yi": round(float(f[9] or 0) / 1e8, 2)})
        if not out:
            raise RuntimeError(f"sina indices empty (eastmoney: {e})")
        return {"source": "sina hq（东财断连兜底）", "as_of": em._now(),
                "scope": "六指数", "indices": out}

def intraday():
    """6指数今日分时（腾讯 ifzq，云端实测通；东财 trends2 云端断连）。"""
    from concurrent.futures import ThreadPoolExecutor
    lst = [("sh000001","上证指数"),("sz399001","深证成指"),("sz399006","创业板指"),
           ("sh000688","科创50"),("sh000300","沪深300"),("sz399852","中证1000")]
    def one(item):
        code, name = item
        req = urllib.request.Request(
            f"https://web.ifzq.gtimg.cn/appstock/app/day/query?code={code}",
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        node = d["data"][code]["data"]
        rows = node["data"] if isinstance(node, dict) else node[0]["data"]
        pts = []
        for row in rows:
            f = row.split()
            if len(f) >= 4:
                pts.append({"t": f"{f[0][:2]}:{f[0][2:]}", "price": float(f[1]),
                            "cum_amount_yi": round(float(f[3]) / 1e8, 1)})
        return {"code": code[2:], "name": name, "points": pts}
    series, errors = {}, {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for item, fut in zip(lst, [ex.submit(one, i) for i in lst]):
            try:
                s = fut.result(timeout=12); series[s["code"]] = s
            except Exception as e:
                errors[item[0]] = f"{type(e).__name__}: {e}"
    if not series:
        raise RuntimeError(f"tencent intraday all failed: {errors}")
    return {"source": "腾讯 ifzq 分时", "as_of": em._now(),
            "scope": "6指数今日分钟线(价+累计成交额)", "series": series, "errors": errors}

def volume_compare(today_amount_yi, hhmm):
    """今日累计成交额 vs 数据湖昨日同时刻累计（曲线缓存由湖分钟线预计算）。"""
    import os as _os
    p = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "data", "yesterday_amount_curve.json")
    try:
        cache = json.load(open(p, encoding="utf-8"))
    except Exception as e:
        return {"error": f"昨日量能曲线缺失: {e}"}
    curve = cache.get("curve") or {}
    keys = [k for k in sorted(curve) if k <= hhmm]
    if not keys or not today_amount_yi:
        return {"error": "量能对比数据不足", "yesterday_date": cache.get("date")}
    y = curve[keys[-1]]
    ratio = today_amount_yi / y if y else None
    verdict = "缩量" if ratio < 0.95 else ("放量" if ratio > 1.05 else "量能持平")
    return {"today_amount_yi": round(today_amount_yi, 1), "yesterday_amount_yi": y,
            "yesterday_date": cache.get("date"), "at": keys[-1],
            "ratio": round(ratio, 3), "pct_change": round((ratio - 1) * 100, 1),
            "verdict": verdict,
            "scope": "今日同花顺全A累计 vs 昨日数据湖分钟线5213只累计，口径略差仅作量能方向"}
