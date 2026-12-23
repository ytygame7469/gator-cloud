# -*- coding: utf-8 -*-
"""鳄鱼派工作日定时任务（Windows 任务计划调用）。

子命令：
  start8644  08:50  确保 8643 主服务在线（仅未监听时拉起，绝不动已在跑的进程），再拉起 8644 影子盘
  auction    09:15  竞价留痕 + 影子轮询（默认窗口 09:15-09:30）
  close      15:05  收盘勾稽（调 8644 /api/sim/snapshot?slot=close，幂等；8644 不在则本地直跑 SIM.snapshot）
  status            探活 + 当日调度状态

红线：只读行情 / 只写本地模拟账本与留痕文件；无任何真实下单路径；不 import tqcenter。
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MAIN_PORT = 8643
SIM_PORT = 8644
MAIN = f"http://127.0.0.1:{MAIN_PORT}"
SIM = f"http://127.0.0.1:{SIM_PORT}"
LOG_DIR = ROOT / "logs" / "jobs"
TRACE_DIR = ROOT / "gator_v2" / "data" / "auction_trace"


def _log(msg):
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        p = LOG_DIR / f"jobs_{datetime.now().strftime('%Y%m%d')}.log"
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def _alive(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _http_json(url, timeout=15, method="GET"):
    req = urllib.request.Request(url, method=method)
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def _detached(cmd, cwd, log_path, env=None):
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    f = open(log_path, "ab")
    p = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=f, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    return p.pid


def _hm_now():
    n = datetime.now()
    return n.hour * 60 + n.minute


def _parse_hm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


# ---------------------------------------------------------------- start8644
def cmd_start8644(args):
    out = {"job": "start8644", "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "started_8643": False, "started_8644": False, "pid_8644": None}
    if not _alive(MAIN_PORT):
        _log("8643 未监听，拉起主服务（launch_gator.py）")
        _detached([sys.executable, "-X", "utf8", str(ROOT / "launch_gator.py")],
                  ROOT, LOG_DIR / "launch_gator.log")
        out["started_8643"] = True
        for _ in range(20):
            if _alive(MAIN_PORT):
                break
            time.sleep(1)
    out["8643_alive"] = _alive(MAIN_PORT)

    if not _alive(SIM_PORT):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUTF8"] = "1"
        pid = _detached([sys.executable, "-X", "utf8", "-m", "gator_v2.sim_server"],
                        ROOT, LOG_DIR / "sim8644_stdout.log", env=env)
        out["started_8644"] = True
        out["pid_8644"] = pid
        _log(f"8644 未监听，已拉起 sim_server pid={pid}")
        for _ in range(20):
            if _alive(SIM_PORT):
                break
            time.sleep(1)
    out["8644_alive"] = _alive(SIM_PORT)
    if out["8644_alive"]:
        try:
            h = _http_json(f"{SIM}/health", timeout=5)
            out["8644_pid"] = h.get("pid")
            out["8644_started_at"] = h.get("started_at")
        except Exception as e:
            out["health_err"] = f"{type(e).__name__}: {e}"
    out["ok"] = bool(out["8644_alive"])
    _log(f"start8644 ok={out['ok']} started_8643={out['started_8643']} started_8644={out['started_8644']} pid={out.get('8644_pid')}")
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out["ok"] else 1


# ---------------------------------------------------------------- auction
def _pick_auction_snapshot():
    """从 8643 /api/data 抠竞价留痕所需块（m37 竞价跟踪 + m29 异动 + session）。"""
    d = _http_json(f"{MAIN}/api/data", timeout=12)
    mods = d.get("modules") or {}
    m37 = mods.get("m37") or {}
    m29 = mods.get("m29") or {}
    return {
        "ts": time.time(),
        "hm": datetime.now().strftime("%H:%M:%S"),
        "session": d.get("session"),
        "ver": d.get("ver"),
        "m37": {
            "day": m37.get("day"), "hm": m37.get("hm"), "phase": m37.get("phase"),
            "frozen_hm": m37.get("frozen_hm"), "note": m37.get("note"),
            "items": m37.get("items") or [],
        },
        "m29_summary": {
            "hm": m29.get("hm"), "sum": m29.get("sum"), "mkt": m29.get("mkt"),
            "items_n": len(m29.get("items") or []),
        },
    }


def cmd_auction(args):
    now = datetime.now()
    day = now.strftime("%Y%m%d")
    out = {"job": "auction", "day": day, "at": now.strftime("%Y-%m-%d %H:%M:%S"),
           "window": f"{args.start}-{args.end}", "rounds": 0, "trace_rows": 0,
           "shadow_runs": 0, "shadow_ok": 0, "errs": []}
    if now.weekday() >= 5 and not args.force:
        out["skipped"] = "非工作日"
        print(json.dumps(out, ensure_ascii=False))
        return 0
    t_start, t_end = _parse_hm(args.start), _parse_hm(args.end)
    hm = _hm_now()
    if not args.force and not args.once and not (t_start - 1 <= hm <= t_end + 1):
        out["skipped"] = f"当前 {now.strftime('%H:%M')} 不在窗口 {args.start}-{args.end}"
        print(json.dumps(out, ensure_ascii=False))
        return 0
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    trace_file = TRACE_DIR / f"{day}.jsonl"
    last_shadow = 0.0
    _log(f"auction 启动 window={args.start}-{args.end} once={args.once} force={args.force}")
    while True:
        now = datetime.now()
        hm = now.hour * 60 + now.minute
        if not args.once and hm > t_end:
            break
        # 1) 竞价留痕：追加一行
        try:
            snap = _pick_auction_snapshot()
            with open(trace_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(snap, ensure_ascii=False) + "\n")
            out["trace_rows"] += 1
        except Exception as e:
            out["errs"].append(f"trace: {type(e).__name__}: {e}")
        # 2) 影子轮询：按间隔触发 8644 intraday 快照
        if args.once or time.time() - last_shadow >= args.shadow_every:
            last_shadow = time.time()
            out["shadow_runs"] += 1
            try:
                r = _http_json(f"{SIM}/api/sim/snapshot?slot=intraday", timeout=30)
                if r.get("ok"):
                    out["shadow_ok"] += 1
                else:
                    out["errs"].append(f"shadow: {r.get('err')}")
            except Exception as e:
                out["errs"].append(f"shadow: {type(e).__name__}: {e}")
        out["rounds"] += 1
        if args.once:
            break
        time.sleep(args.interval)
    out["ok"] = out["trace_rows"] > 0
    out["trace_file"] = str(trace_file)
    summary = TRACE_DIR / f"summary_{day}.json"
    summary.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    _log(f"auction 完成 rounds={out['rounds']} trace_rows={out['trace_rows']} shadow={out['shadow_ok']}/{out['shadow_runs']}")
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out["ok"] else 1


# ---------------------------------------------------------------- close
def _has_close(day):
    try:
        import sqlite3
        from gator_v2 import sim as SIMOD
        c = sqlite3.connect(str(SIMOD.DB_PATH))
        try:
            r = c.execute("SELECT COUNT(*) FROM sim_ledger WHERE day=? AND slot='close'", (day,)).fetchone()
            return bool(r and r[0] > 0)
        finally:
            c.close()
    except Exception:
        return False


def cmd_close(args):
    now = datetime.now()
    day = now.strftime("%Y%m%d")
    out = {"job": "close", "day": day, "at": now.strftime("%Y-%m-%d %H:%M:%S")}
    if _has_close(day) and not args.force:
        out["skipped"] = "当日 close 账本已存在（幂等跳过）"
        out["ok"] = True
        print(json.dumps(out, ensure_ascii=False))
        return 0
    res = None
    if _alive(SIM_PORT):
        try:
            res = _http_json(f"{SIM}/api/sim/snapshot?slot=close", timeout=60)
            out["via"] = "8644 /api/sim/snapshot?slot=close"
        except Exception as e:
            out["err_8644"] = f"{type(e).__name__}: {e}"
    if not (isinstance(res, dict) and res.get("ok")):
        from gator_v2 import sim as SIMOD
        res = SIMOD.snapshot(slot="close", today=day)
        out["via"] = "本地 SIM.snapshot(slot=close)"
    out["ok"] = bool(isinstance(res, dict) and res.get("ok"))
    out["audit_all_ok"] = res.get("audit_all_ok") if isinstance(res, dict) else None
    out["accounts"] = {k: {kk: v.get(kk) for kk in ("total_assets", "cash", "market_value", "audit_status")}
                       for k, v in ((res.get("accounts") or {}) if isinstance(res, dict) else {}).items()}
    _log(f"close ok={out['ok']} audit_all_ok={out['audit_all_ok']} via={out.get('via')}")
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out["ok"] else 1


# ---------------------------------------------------------------- status
def cmd_status(args):
    day = datetime.now().strftime("%Y%m%d")
    out = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "day": day,
           "8643_alive": _alive(MAIN_PORT), "8644_alive": _alive(SIM_PORT),
           "today_close_done": _has_close(day)}
    if out["8644_alive"]:
        try:
            out["sim_status"] = _http_json(f"{SIM}/api/sim/status", timeout=5)
        except Exception as e:
            out["sim_status_err"] = f"{type(e).__name__}: {e}"
    tf = TRACE_DIR / f"{day}.jsonl"
    out["auction_trace_exists"] = tf.exists()
    out["auction_trace_lines"] = sum(1 for _ in tf.open("r", encoding="utf-8")) if tf.exists() else 0
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("start8644")
    p = sub.add_parser("auction")
    p.add_argument("--start", default="09:15")
    p.add_argument("--end", default="09:30")
    p.add_argument("--interval", type=int, default=20)
    p.add_argument("--shadow-every", type=int, default=60)
    p.add_argument("--once", action="store_true")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("close")
    p.add_argument("--force", action="store_true")
    sub.add_parser("status")
    args = ap.parse_args()
    return {"start8644": cmd_start8644, "auction": cmd_auction,
            "close": cmd_close, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main() or 0)
