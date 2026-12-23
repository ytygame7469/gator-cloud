# -*- coding: utf-8 -*-
"""鳄鱼派纯云端版入口：东财实时源 + DA 资讯/AI 判断，零通达信 TQ 依赖。
四块：竞价留痕 /auction、持仓跟踪 /position（私有配置不入仓）、
机会池 /pick、模拟账户 /account（复用 gator_v2.sim 纪律硬拦截）。
启动：python3 -m gator_cloud.server [--port 8645]
"""
import argparse, json, os, threading, time
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from . import eastmoney as em

CST = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parents[1]
TRACE_DIR = ROOT / "gator_v2" / "data" / "auction_trace"
_cache = {}
def cached(key, ttl, fn):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    try:
        val = fn()
    except Exception:
        if hit:
            return dict(hit[1], stale=True) if isinstance(hit[1], dict) else hit[1]
        raise
    _cache[key] = (now, val)
    return val

def watchlist():
    """关注票只从私有配置读取（环境变量 GATOR_PRIVATE_WATCH 或 ~/.gator_private/）；
    未配置返回空列表，绝不写死示例票。"""
    from .private_cfg import load_watchlist
    codes, _meta = load_watchlist()
    return codes

def positions_payload():
    """持仓只走私有配置（环境变量/家目录），页面只出代码与行情，不回显股数成本。"""
    try:
        from gator_v2.private_positions import load
        holdings = (load() or {}).get("holdings") or []
    except Exception:
        holdings = []
    codes = [str(h.get("code") or "")[-6:] for h in holdings if h.get("code")]
    q = em.quotes(codes) if codes else {}
    rows = [{"code": c, "name": (q.get(c) or {}).get("name"),
             "price": (q.get(c) or {}).get("price"), "pct": (q.get(c) or {}).get("pct"),
             "src": "eastmoney"} for c in codes]
    return {"source": "eastmoney push2", "as_of": em._now(),
            "configured": bool(codes), "count": len(rows), "rows": rows,
            "note": "股数/成本只存私有配置，不入仓不回显" if codes else "未配置私有持仓（GATOR_PRIVATE_POS）"}

def auction_capture():
    codes = watchlist()
    snap = {"captured_at": em._now(), "source": "eastmoney push2 ulist",
            "indices": em.indices()["indices"], "quotes": em.quotes(codes)}
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    day = datetime.now(CST).strftime("%Y%m%d")
    f = TRACE_DIR / f"auction_{day}.jsonl"
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(snap, ensure_ascii=False) + "\n")
    return {"ok": True, "file": f.name, "captured_at": snap["captured_at"],
            "codes": len(snap["quotes"])}

def scheduler():
    """工作日 09:15-09:25 竞价留痕（每分钟一帧）、15:05 模拟勾稽。"""
    done_close = None
    while True:
        now = datetime.now(CST)
        hm = now.strftime("%H:%M")
        if now.weekday() < 5 and "09:15" <= hm <= "09:25":
            try: auction_capture()
            except Exception: pass
            time.sleep(60)
            continue
        if now.weekday() < 5 and hm == "15:05" and done_close != now.date():
            done_close = now.date()
            try:
                from gator_v2 import sim
                sim.init_schema(); sim.ensure_accounts()
                sim.snapshot(slot="close")
            except Exception:
                pass
        time.sleep(20)

SNAP_FILE = Path(os.environ.get("GATOR_SNAPSHOT_FILE", "/root/gator_snapshot.json"))
def snap_file():
    try:
        return json.loads(SNAP_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None

PAGE = """<!doctype html><html lang=zh><meta charset=utf-8>
<title>鳄鱼派云端版</title><style>body{font-family:sans-serif;margin:24px;background:#0f1419;color:#e6e6e6}
a{color:#7cc7ff}table{border-collapse:collapse}td,th{border:1px solid #333;padding:6px 12px}
.card{background:#1a222c;border-radius:8px;padding:16px;margin:12px 0}small{color:#9aa}</style>
<h2>鳄鱼派 · 纯云端版（东财实时源）</h2>
<nav><a href=/>盘面</a> · <a href=/snapshot>实时快照页</a> · <a href=/auction>竞价留痕</a> · <a href=/position>持仓跟踪</a> ·
<a href=/pick>机会池</a> · <a href=/account>模拟账户</a></nav><div id=app>加载中…</div>
<script>
const api=location.pathname=='/'?'/api/data':location.pathname=='/auction'?'/api/auction':
location.pathname=='/position'?'/api/position':location.pathname=='/pick'?'/api/pick':'/api/account';
fetch(api).then(r=>r.json()).then(d=>{
 document.getElementById('app').innerHTML='<div class=card><pre>'+JSON.stringify(d,null,1)+'</pre></div>'})
.catch(e=>document.getElementById('app').textContent='取数失败 '+e);
</script></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        u = urlparse(self.path); p = u.path
        try:
            if p in ("/", "/snapshot", "/snapshot/"):
                page = (ROOT / "gator_cloud" / "snapshot_page.html").read_bytes()
                nav = ('<nav style="max-width:1680px;margin:0 auto;padding:10px 14px 0;'
                       'font-size:13px"><a style="color:#7cc7ff" href="/">盘面</a> · '
                       '<a style="color:#7cc7ff" href="/auction">竞价留痕</a> · '
                       '<a style="color:#7cc7ff" href="/position">持仓跟踪</a> · '
                       '<a style="color:#7cc7ff" href="/pick">机会池</a> · '
                       '<a style="color:#7cc7ff" href="/account">模拟账户</a></nav>').encode()
                page = page.replace(b'<div class="wrap">', nav + b'<div class="wrap">', 1)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers(); self.wfile.write(page)
            elif p in ("/data.json", "/etf-monitor.html", "/emo.html",
                       "/etf_data.json", "/emo_data.json"):
                f = Path("/root/replica") / p.lstrip("/")
                if f.exists():
                    body = f.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type",
                        "text/html; charset=utf-8" if p.endswith(".html")
                        else "application/json; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers(); self.wfile.write(body)
                else:
                    self._json({"error": "replica file not pushed yet"}, 404)
            elif p == "/gator_snapshot.json":
                snap = snap_file()
                if snap:
                    self._json(snap)
                else:
                    from .push_snapshot import snapshot
                    self._json(cached("snapshot", 20, snapshot))
            elif p in ("/auction", "/position", "/pick", "/account"):
                body = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)
            elif p == "/api/data":
                snap = snap_file()
                if snap:
                    self._json({k: snap.get(k) for k in
                                ("generated_at", "indices", "breadth", "limit_up",
                                 "limit_down", "boards", "da")})
                else:
                    self._json({"indices": cached("idx", 15, em.indices),
                                "breadth": cached("br", 120, em.breadth),
                                "limit_up": cached("zt", 120, lambda: em.limit_pool("ZT")),
                                "limit_down": cached("dt", 120, lambda: em.limit_pool("DT")),
                                "da": cached("da", 120, em.da_infosource)})
            elif p == "/api/auction":
                day = datetime.now(CST).strftime("%Y%m%d")
                f = TRACE_DIR / f"auction_{day}.jsonl"
                frames = []
                if f.exists():
                    frames = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
                self._json({"date": day, "frames": len(frames),
                            "latest": frames[-1] if frames else None,
                            "note": "09:15-09:25 自动留痕；/api/auction/capture 手动抓一帧"})
            elif p == "/api/auction/capture":
                self._json(auction_capture())
            elif p == "/api/position":
                snap = snap_file()
                payload = positions_payload()
                if not payload.get("configured") and snap:
                    payload["watch_quotes"] = snap.get("watch_quotes")
                self._json(payload)
            elif p == "/api/pick":
                snap = snap_file()
                if snap:
                    self._json({"generated_at": snap.get("generated_at"),
                                "gainers": snap.get("pick"),
                                "top_gainers": (snap.get("breadth") or {}).get("top_gainers"),
                                "top_amount": (snap.get("breadth") or {}).get("top_amount"),
                                "boards": snap.get("boards"),
                                "limit_up": snap.get("limit_up")})
                else:
                    self._json({"gainers": cached("gain", 60, lambda: em.gainers(30)),
                                "limit_up": cached("zt", 120, lambda: em.limit_pool("ZT"))})
            elif p == "/api/account":
                from gator_v2 import sim
                sim.init_schema(); sim.ensure_accounts()
                self._json(sim.account_payload())
            elif p == "/api/quote":
                from .sources import quotes_multi
                codes = (parse_qs(u.query).get("codes") or [""])[0].split(",")
                self._json(dict({"ok": True}, **quotes_multi(codes)))
            elif p == "/api/snapshot":
                self._json({"generated_at": em._now(),
                            "indices": cached("idx", 15, em.indices),
                            "breadth": cached("br", 120, em.breadth),
                            "limit_up": cached("zt", 120, lambda: em.limit_pool("ZT")),
                            "limit_down": cached("dt", 120, lambda: em.limit_pool("DT")),
                            "pick": cached("gain", 60, lambda: em.gainers(30)),
                            "da": cached("da", 120, em.da_infosource)})
            elif p == "/health":
                self._json({"ok": True, "edition": "cloud-eastmoney", "as_of": em._now()})
            else:
                self._json({"ok": False, "err": "not found"}, 404)
        except Exception as e:
            self._json({"ok": False, "err": f"{type(e).__name__}: {e}"}, 500)
    def do_POST(self):
        u = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/api/sim/order":
                from gator_v2 import sim
                sim.init_schema(); sim.ensure_accounts()
                self._json(sim.execute_order(req, dry_run=bool(req.get("dry_run", True))))
            else:
                self._json({"ok": False, "err": "not found"}, 404)
        except Exception as e:
            self._json({"ok": False, "err": f"{type(e).__name__}: {e}"}, 500)

def main():
    os.environ.setdefault("TZ", "Asia/Shanghai")
    try: time.tzset()
    except Exception: pass
    ap = argparse.ArgumentParser(); ap.add_argument("--port", type=int, default=8645)
    ap.add_argument("--host", default="0.0.0.0"); a = ap.parse_args()
    threading.Thread(target=scheduler, daemon=True).start()
    print(f"gator-cloud (eastmoney) http://{a.host}:{a.port}", flush=True)
    ThreadingHTTPServer((a.host, a.port), H).serve_forever()

if __name__ == "__main__":
    main()
