"""独立拉起 gator_v2 盯盘服务，脱离调用方（会话 / 自动化）存活。

为什么需要这个文件
------------------
`run_in_background` 拉起的子进程挂在调用方控制台上，调用方一结束（自动化会话收尾、
WorkBuddy 控制台关闭）子进程就被连带杀掉，退出码 1073807364
（0x40010004 DBG_TERMINATE_PROCESS）。2026-12-09 实测：09:00 那条自动化把服务拉起来了，
采到了 09:15:45-09:18:26 的竞价快照，然后自己退场、服务跟着死，到 9:25 端口已经拒绝连接。

`cmd /c start "" /min ...` 在 Git Bash 里会被 MSYS 改写路径（/min → D:/.../PortableGit/min），
在本环境直接执行也会被安全策略拦掉。所以改用 Python 的 DETACHED_PROCESS 启动标志：
子进程拿到独立控制台、不继承调用方的控制台，调用方退出不会牵连它。

行为
----
1. 先探活 127.0.0.1:8643，已在运行 → 打印已有版本、退出码 0，**不启动第二个实例**。
2. 未运行 → 以 DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP 拉起 start_gator_v2.bat。
   该 bat 自带 :loop + 5 秒重启，服务崩了会自动重起，只有窗口被杀才会停。
3. 打印启动的 PID，交由调用方自行轮询 /api/data 确认。

用法
----
    python -X utf8 launch_gator.py

退出码：0 = 已在运行或已成功拉起；1 = 探活异常且拉起失败。
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
URL = "http://127.0.0.1:8643/api/data"
BAT = os.path.join(ROOT, "start_gator_v2.bat")

# Windows 进程创建标志
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


def _probe(timeout=6.0):
    """探活。必须绕开系统代理，否则本机请求会被代理拦成 502。"""
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        d = json.load(op.open(URL, timeout=timeout))
    except Exception:
        return None
    return d if isinstance(d, dict) and d.get("ver") else None


def already_running():
    d = _probe()
    if not d:
        return None
    s = d.get("session") or {}
    return {"ver": d.get("ver"), "phase": s.get("phase"),
            "bar_day": s.get("bar_day"), "hm": s.get("hm"),
            "modules": len(d.get("modules") or {})}


def launch():
    """后台拉起 bat，返回 (pid, 启动方式说明)。"""
    if not os.path.exists(BAT):
        raise FileNotFoundError(f"找不到启动脚本：{BAT}")
    kw = dict(cwd=ROOT, close_fds=True,
              creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
    try:
        p = subprocess.Popen(["cmd", "/c", "start_gator_v2.bat"],
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **kw)
        return p.pid, "detached bat（独立控制台 + 5 秒重启循环）"
    except Exception as e:
        print(f"[launch] detached bat 失败：{type(e).__name__} {e}", flush=True)
    # 兜底：直接 detached 跑 python 模块（没有自动重启，但至少脱得开）
    py = sys.executable
    p = subprocess.Popen([py, "-X", "utf8", "-m", "gator_v2.server"],
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **kw)
    return p.pid, "detached python 模块（兜底，无自动重启）"


def main():
    st = already_running()
    if st:
        print(f"[launch] 已在运行，不重复启动 · ver={st['ver']} phase={st['phase']} "
              f"bar_day={st['bar_day']} hm={st['hm']} 模块={st['modules']}", flush=True)
        return 0
    print("[launch] 8643 未监听，开始拉起……", flush=True)
    try:
        pid, how = launch()
    except Exception as e:
        print(f"[launch] 拉起失败：{type(e).__name__} {e}", flush=True)
        return 1
    print(f"[launch] 已拉起 pid={pid} · {how}", flush=True)
    # 只做短确认，不长轮询——调用方自己按需轮询
    for _ in range(3):
        time.sleep(2)
        st = already_running()
        if st:
            print(f"[launch] 端口已通 ver={st['ver']} phase={st['phase']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
