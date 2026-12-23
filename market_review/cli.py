# -*- coding: utf-8 -*-
"""CLI：python -m market_review.cli [--date YYYY-MM-DD] [--force] [--list] [--show DATE] [--selftest]"""
import argparse
import sys
from datetime import date as _date


def main(argv=None):
    p = argparse.ArgumentParser(prog="market_review", description="鳄鱼派流盘后复盘程序")
    p.add_argument("--date", help="复盘日期 YYYY-MM-DD（默认今天）")
    p.add_argument("--force", action="store_true", help="强制运行（忽略非交易日检查）")
    p.add_argument("--list", action="store_true", help="列出历史存档")
    p.add_argument("--show", help="查看某日 data.json 摘要")
    p.add_argument("--selftest", action="store_true", help="数据源体检")
    args = p.parse_args(argv)

    from . import storage

    if args.list:
        for d in storage.list_archive():
            print(d)
        return 0

    if args.show:
        data = storage.load_data(args.show)
        if not data:
            print(f"无 {args.show} 的存档")
            return 1
        m = data["metrics"]
        print(f"{args.show} 情绪分 {m['sentiment_score']:.0f} 评级 {m['rating']} "
              f"仓位上限 {m['position_cap']}")
        return 0

    if args.selftest:
        from . import feeds_free, feeds_tq
        print("[1] TQ 指数日K ...", end=" ")
        ok = feeds_tq.index_kline(["999999.SH"], count=3)
        print("OK" if ok else "FAIL")
        print("[2] TQ 板块榜 ...", end=" ")
        codes, _, names = feeds_tq.sector_kline(count=2)
        print(f"OK（{len(codes or [])}个板块）" if codes else "FAIL")
        print("[3] 腾讯指数快照 ...", end=" ")
        print("OK" if feeds_free.fetch_indices_free() else "FAIL")
        print("[4] 新浪全市场宽度 ...", end=" ")
        b = feeds_free.fetch_breadth_sina()
        print(f"OK（{b.total}只）" if b else "FAIL")
        print("[5] akshare 涨停池 ...", end=" ")
        print("OK" if feeds_free.fetch_limit_ups_ak(
            _date.today().strftime("%Y%m%d")) is not None else "FAIL/空")
        return 0

    d = args.date or _date.today().isoformat()
    from . import pipeline
    report = pipeline.run(d, force=args.force)
    print(report.markdown)
    print(f"\n[已存档] archive/{d}/report.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
