# -*- coding: utf-8 -*-
"""Muse 云端生成快照 → 推 Daytona DA 同机沙箱静态服务（Daytona 出站抓不了东财，
与 DA infosource 同架构：云端抓数加工，Daytona 只出页面）。

关注票只从私有配置读取（GATOR_PRIVATE_WATCH 或 ~/.gator_private/watchlist.json），
未配置返回空并标注 no_private_config；公开仓不写死任何示例/真实代码。
"""
import base64, json, os, subprocess, sys
sys.path.insert(0, os.path.expanduser("~/workspace/gator-cloud"))
from gator_cloud import eastmoney as em
from gator_cloud.sources import quotes_multi, indices_multi, intraday, volume_compare
from gator_cloud.private_cfg import load_watchlist

SANDBOX = os.environ.get("GATOR_DAYTONA_SANDBOX", "6aea2a0e-11d0-4e33-b32f-789e7d18eed3")
PAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "snapshot_page.html")


def watch_payload():
    codes, meta = load_watchlist()
    if not codes:
        return {"source": "private_config", "as_of": em._now(), "scope": "关注票(私有配置)",
                "configured": False, "status": meta.get("status", "no_private_config"),
                "quotes": {}, "note": "no_private_config",
                "hint": "在 ~/.gator_private/watchlist.json 或 GATOR_PRIVATE_WATCH 配置关注票"}
    res = quotes_multi(codes)
    res.update({"configured": True, "status": "ok", "scope": "关注票(私有配置)"})
    return res


def snapshot():
    def safe(fn, source, scope):
        try:
            return fn()
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}", "as_of": em._now(),
                    "source": source, "scope": scope}
    from concurrent.futures import ThreadPoolExecutor
    jobs = {
        "indices": (indices_multi, "eastmoney push2 ulist", "六指数"),
        "breadth": (em.breadth, "eastmoney push2 clist", "沪深北三市含ST"),
        "limit_up": (lambda: em.limit_pool("ZT"), "eastmoney push2ex ZTPool", "涨停池(沪深北含ST)"),
        "limit_down": (lambda: em.limit_pool("DT"), "eastmoney push2ex DTPool", "跌停池(沪深北含ST)"),
        "pick": (lambda: em.gainers(30), "eastmoney push2 clist", "沪深北三市涨幅榜"),
        "boards": (em.boards_cached, "eastmoney push2 clist 板块", "行业/概念板块涨幅榜"),
        "intraday": (intraday, "腾讯 ifzq 分时", "6指数今日分钟线"),
        "da": (em.da_infosource, "DA infosource.json", "AI盘面判断/题材/风险(DA资讯)"),
        "watch_quotes": (watch_payload, "private_config", "关注票(私有配置)"),
    }
    snap = {"generated_at": em._now(), "edition": "gator-cloud"}
    # 分段超时：任一源挂死不能拖垮整轮（2026-12-23 09:37 两轮超时教训）
    limits = {"breadth": 80}
    ex = ThreadPoolExecutor(max_workers=4)
    try:
        futs = {k: ex.submit(safe, fn, src, scope) for k, (fn, src, scope) in jobs.items()}
        for k, (fn, src, scope) in jobs.items():
            try:
                snap[k] = futs[k].result(timeout=limits.get(k, 30))
            except Exception as e:
                print(f"section {k} timeout/error: {type(e).__name__}", flush=True)
                if k == "breadth":
                    cached = em._cache_read()
                    if cached:
                        data = dict(cached.get("data") or {})
                        data.update({"stale": True, "stale_reason": "breadth section timeout, cache used",
                                     "stale_since": em._now()})
                        snap[k] = data
                        continue
                snap[k] = {"error": f"section timeout: {type(e).__name__}",
                           "as_of": em._now(), "source": src, "scope": scope}
    finally:
        ex.shutdown(wait=False)  # 挂死线程不阻塞整轮，进程退出时回收
    # 东财 clist/push2ex 断连兜底（2026-12-23 10:22 实测三卡同时 error）：
    # 涨幅榜用同花顺 top_gainers，涨跌停池用同花顺快照推算并明示口径；
    # 板块榜无同等免费源，保持 error 如实显示，不编数。
    br = snap.get("breadth") or {}
    if (snap.get("pick") or {}).get("error") and br.get("top_gainers"):
        snap["pick"] = {"source": "同花顺 hithink 全市场快照（东财断连兜底）",
                        "as_of": br.get("as_of"), "scope": "沪深北三市涨幅榜 TOP20",
                        "rows": br["top_gainers"]}
    for key, approx_key, label in (("limit_up", "limit_up_approx", "涨停"),
                                   ("limit_down", "limit_down_approx", "跌停")):
        sec = snap.get(key) or {}
        approx = br.get(approx_key) or {}
        if approx and not sec.get("error"):  # 成员不同也要补（计数相等也可能差ST）
            # 东财池不含 ST，推算含 ST 档：补齐差额并标注口径
            have = {r.get("code") for r in sec.get("rows") or []}
            extra = [r for r in approx.get("rows") or [] if r.get("code") not in have]
            if extra:
                sec = dict(sec, count=(sec.get("count") or 0) + len(extra),
                           rows=(sec.get("rows") or []) + extra,
                           scope=(sec.get("scope") or "") + "+ST推算补充(同花顺)")
                snap[key] = sec
        if (sec.get("error") or sec.get("count") is None) and approx:
            snap[key] = {"source": "同花顺 hithink 快照推算（东财池断连兜底）",
                         "as_of": br.get("as_of"),
                         "scope": f"{label}推算(沪深北,不含ST 5%档,连板数未知)",
                         "count": approx.get("count"), "rows": approx.get("rows") or [],
                         "approx": True, "fallback_from": sec.get("error")}
    # 决策层：复用罗盘V9复刻页 data.json 的 hero+cockpit（已验收），不重复造轮子
    try:
        rp = os.path.expanduser("~/workspace/compass-v9-replica/data.json")
        rd = json.load(open(rp, encoding="utf-8"))
        hero, cock = rd.get("hero") or {}, rd.get("cockpit") or {}
        snap["decision"] = {
            "source": "罗盘V9复刻 data.json hero+cockpit",
            "as_of": (hero.get("meta") or {}).get("as_of") or rd.get("generated_at"),
            "scope": "决策驾驶舱(五证唯一触发/硬锁覆盖/过门≠可下单)",
            "hero": {k: hero.get(k) for k in ("verdict","l1_state","l1_band","l2_state","l3_state",
                     "allowed_new_buy","max_equity","one_line","money_core","mainline_verdict",
                     "capsules","evidences","xixue_line")},
            "cockpit": {k: cock.get(k) for k in ("mainline_top3","candidates","candidates_gated",
                        "candidates_watch","candidates_removed","discipline","candidates_as_of",
                        "candidates_date","candidates_is_today")},
            "sediment_top": ((cock.get("sediment") or {}).get("top_true") or [])[:6],
            "sediment_caliber": (cock.get("sediment") or {}).get("caliber"),
            "sediment_as_of": (cock.get("sediment") or {}).get("as_of"),
        }
    except Exception as e:
        snap["decision"] = {"error": f"决策层读取失败: {type(e).__name__}: {e}",
                            "as_of": em._now(), "source": "罗盘V9复刻 data.json", "scope": "决策驾驶舱"}
    # 量能对比：今日累计成交额 vs 数据湖昨日同时刻
    try:
        hhmm = em._now()[11:16]
        if "11:30" < hhmm < "13:00":
            hhmm = "11:30"
        snap["volume_compare"] = volume_compare(br.get("amount_yi"), hhmm)
    except Exception as e:
        snap["volume_compare"] = {"error": f"{type(e).__name__}: {e}"}
    return snap


def push(snap, page_path=None):
    """分块写入（快照含分时后超命令行长度上限，Gemini P0 实锤）：b64 切 24KB 逐块 append。"""
    helper = os.environ.get("DAYTONA_HELPER",
        os.path.expanduser("~/workspace/custom-connectors/custom.daytona/bin/daytona_api.py"))
    def run(cmd):
        return subprocess.check_output(["python3", helper, "exec",
            "https://proxy.app.daytona.io/toolbox", SANDBOX, cmd], text=True)
    def write_file(data: bytes, dest: str):
        b64 = base64.b64encode(data).decode()
        run(f"rm -f {dest}.b64 {dest}.tmp")
        for i in range(0, len(b64), 24000):
            run(f"printf %s '{b64[i:i+24000]}' >> {dest}.b64")
        run(f"base64 -d {dest}.b64 > {dest}.tmp && mv {dest}.tmp {dest} && rm -f {dest}.b64")
    write_file(json.dumps(snap, ensure_ascii=False).encode(), "/root/gator_snapshot.json")
    page_src = page_path or PAGE_FILE
    if os.path.exists(page_src):
        with open(page_src, "rb") as fh:
            write_file(fh.read(), "/root/gator_snapshot.html")
    out = run("cp /root/gator_snapshot.html /root/gator-cloud/gator_cloud/snapshot_page.html 2>/dev/null || true; "
              "curl -s --max-time 5 http://127.0.0.1:8645/health >/dev/null || "
              "(cd /root/gator-cloud && setsid python3 -m gator_cloud.server --port 8645 "
              "< /dev/null > /root/gator_server.log 2>&1 & sleep 2); "
              "wc -c /root/gator_snapshot.json /root/gator_snapshot.html")
    return out


if __name__ == "__main__":
    s = snapshot(); print(push(s)[:300])
    print("indices", [(i["name"], i["price"]) for i in s["indices"].get("indices", [])])
    br = s["breadth"]
    print("breadth", br.get("total"), br.get("up"), br.get("down"), br.get("flat"),
          "stale=", br.get("stale"), br.get("error"))
    wq = s["watch_quotes"]
    print("watch_quotes", wq.get("configured"), wq.get("status"), len(wq.get("quotes") or {}), flush=True)
    os._exit(0)  # 分段超时后可能有挂死线程，不等它们拖住进程
