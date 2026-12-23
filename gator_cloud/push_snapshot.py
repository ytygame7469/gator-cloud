# -*- coding: utf-8 -*-
"""Muse 云端生成快照 → 推 Daytona DA 同机沙箱静态服务（Daytona 出站抓不了东财，
与 DA infosource 同架构：云端抓数加工，Daytona 只出页面）。"""
import base64, json, os, subprocess, sys
sys.path.insert(0, os.path.expanduser("~/workspace/gator-cloud"))
from gator_cloud import eastmoney as em
from gator_cloud.sources import quotes_multi
SANDBOX = "6aea2a0e-11d0-4e33-b32f-789e7d18eed3"
def snapshot():
    snap = {"generated_at": em._now(), "edition": "gator-cloud",
            "indices": em.indices(), "breadth": em.breadth(),
            "limit_up": em.limit_pool("ZT"), "limit_down": em.limit_pool("DT"),
            "pick": em.gainers(30), "da": em.da_infosource(),
            "watch_quotes": quotes_multi(["600519", "300750", "601127"])}
    return snap
def push(snap):
    b64 = base64.b64encode(json.dumps(snap, ensure_ascii=False).encode()).decode()
    cmd = f"echo {b64} | base64 -d > /root/gator_snapshot.json && wc -c /root/gator_snapshot.json"
    helper = os.path.expanduser("~/workspace/custom-connectors/custom.daytona/bin/daytona_api.py")
    out = subprocess.check_output(["python3", helper, "exec",
        "https://proxy.app.daytona.io/toolbox", SANDBOX, cmd], text=True)
    return out
if __name__ == "__main__":
    s = snapshot(); print(push(s)[:300])
    print("indices", [(i["name"], i["price"]) for i in s["indices"]["indices"]])
    print("breadth", s["breadth"]["total"], s["breadth"]["up"], s["breadth"]["down"])
