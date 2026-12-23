# -*- coding: utf-8 -*-
"""盯盘CLI：
  python -m gator_watch.cli            # 常驻盯盘（交易时段自动轮询，非时段休眠）
  python -m gator_watch.cli --once     # 单次快照（测试/定时任务）
  python -m gator_watch.cli --ai "问题"  # 向AI提盘中问题（带盘面快照上下文）
  python -m gator_watch.cli --selftest # 体检：数据源+AI连通性
"""
import argparse
import json
import sys

from . import free_backend
from .ai_client import AgnesClient, load_config
from .monitor import Monitor, run_once


def main(argv=None):
    p = argparse.ArgumentParser(prog="gator_watch", description="鳄鱼派实时盯盘+预警+AI分析")
    p.add_argument("--once", action="store_true", help="单次快照后退出")
    p.add_argument("--ai", metavar="问题", help="向AI提问（自动附当前盘面快照）")
    p.add_argument("--selftest", action="store_true", help="数据源与AI体检")
    args = p.parse_args(argv)

    cfg = load_config()

    if args.selftest:
        q = free_backend.tencent_quotes(["sh000001", "sh600519"])
        print("[1] 腾讯快照 ...", "OK" if q else "FAIL")
        pool = free_backend.limit_up_pool()
        print("[2] 东财涨停池 ...", f"OK（{len(pool)}只）" if pool is not None else "FAIL")
        ai = AgnesClient(cfg)
        print("[3] AI接口 ...", end=" ")
        r = ai.chat("回复两个字：正常", use_history=False)
        print("OK" if r == "正常" else f"异常: {r[:80]}")
        return 0

    if args.ai:
        snap = run_once(cfg)
        ai = AgnesClient(cfg)
        if not ai.key:
            print("未配置 AI key（watch_config.json）")
            return 1
        ctx = f"盘面快照：{json.dumps(snap['metrics'], ensure_ascii=False)}。"
        print(ai.chat(ctx + "用户问题：" + args.ai))
        return 0

    if args.once:
        snap = run_once(cfg)
        print(json.dumps(snap["metrics"], ensure_ascii=False, indent=1))
        return 0

    Monitor(cfg).run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
