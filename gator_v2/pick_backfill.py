# -*- coding: utf-8 -*-
"""m35 历史回补（离线，一次性/每日可跑）。

为什么要有它：
    线上 pick_loop 只会「从今天开始积累」，第一天的台账只有 1 条——用户要看的是
    「短剧那波、机器人那波里，这套规则会选谁、后来涨没涨」。所以历史必须**回补**，
    不是等它慢慢长出来。

怎么回补才对（三个坑）：
    ① **窗口必须滚动固定**：腿序号是窗口的函数，把 1000 根一次性喂进去，同一条腿会
       漂成第 5、6 条，stage=2 就判不到（实测只剩 49 条且全挤在半年里）。所以每个
       历史日都回看**当时那 120 根**（`pick.hist_signals`）。
    ② **个股 K 不能一次拉 4 年**：4000 只 × 1000 根会把内存打爆（实测 SIGTERM）。
       按年分批取，每批覆盖「当年 + 前一年下半年 + 次年 1~2 月」（前波低点与 T+10 都要）。
    ③ **成分股是今天的**：TQ 只给当前成分，历史成分拿不到。后上市的票取不到当时价会
       自动排除（安全），但期间调入调出会造成幸存者偏差 —— 结论里必须写明。

跑：
    python -X utf8 -m gator_v2.pick_backfill            # 默认 1000 根（约 4 年）
    python -X utf8 -m gator_v2.pick_backfill --count 500
输出：gator_v2/data/pick_backfill.json
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in __import__("sys").path:
    import sys
    sys.path.insert(0, str(ROOT))

from gator_v2 import pick as PK            # noqa: E402
from gator_v2.version import VERSION       # noqa: E402

DATA = ROOT / "gator_v2" / "data"
OUT = DATA / "pick_backfill.json"


def _tq(prefer="test"):
    from _probe._tqchan import load
    return load(prefer=prefer)


def board_universe():
    doc = json.loads((DATA / "theme_pool.json").read_text(encoding="utf-8"))
    return [(t["code"], t.get("name")) for t in (doc.get("themes") or [])]


def board_meta():
    """板块代码 → {name, main, dir}（来自 m34 的主线归并表，与 /theme 同名）。"""
    try:
        grp = json.loads((DATA / "theme_groups.json").read_text(encoding="utf-8"))
    except Exception:
        return {}
    codes, tree = grp.get("codes") or {}, grp.get("tree") or {}
    out = {}
    for main, dirs in tree.items():
        for d, names in dirs.items():
            for n in names:
                c = codes.get(n)
                if c:
                    out[c] = {"name": n, "main": main, "dir": d}
    return out


def fetch_boards(tq, count):
    codes = board_universe()
    md = tq.get_market_data(field_list=["Close"], stock_list=[c for c, _ in codes],
                            count=count, period="1d", dividend_type="none")
    cl = md["Close"]
    dates = [t.strftime("%Y-%m-%d") for t in cl.index]
    out = {}
    for c, nm in codes:
        if c not in cl.columns:
            continue
        col = cl[c]
        mask = col.notna().values
        # 至少要一个完整窗口 + 一点余量，否则判不出来还占内存
        if int(mask.sum()) < PK.WIN + 20:
            continue
        out[c] = {"name": nm,
                  "dates": [dates[i] for i in range(len(dates)) if mask[i]],
                  "c": [float(x) for x, k in zip(col.values, mask) if k]}
    return out, dates


def all_signals(boards):
    """{board: [sig,...]}，按年份分组用。"""
    sigs = {}
    for c, v in boards.items():
        s = PK.hist_signals(v["c"], v["dates"])
        if s:
            sigs[c] = s
    return sigs


def fetch_stock_k(tq, codes, year):
    """取该年份需要的个股 K：前一年 6 月起 ~ 次年 2 月中（覆盖前波低点与 T+10）。"""
    if not codes:
        return {}
    md = tq.get_market_data(field_list=["Close", "Amount"], stock_list=list(codes),
                            period="1d", start_time=f"{int(year) - 1}0601",
                            end_time=f"{int(year) + 1}0215", count=-1)
    cl = md.get("Close")
    if cl is None or getattr(cl, "empty", True):
        return {}
    idx = cl.index
    dates = [t.strftime("%Y-%m-%d") for t in idx]
    amt = md.get("Amount")
    out = {}
    for s in codes:
        if s not in cl.columns:
            continue
        col = cl[s]
        mask = col.notna().values
        if int(mask.sum()) < 30:
            continue
        c = [float(x) for x, k in zip(col.values, mask) if k]
        ds = [dates[i] for i in range(len(dates)) if mask[i]]
        a = None
        if amt is not None and s in getattr(amt, "columns", []):
            arr = amt[s].reindex(idx).values
            v = [float(x) for x, k in zip(arr, mask) if k]
            a = v if len(v) == len(c) else None
        out[s] = {"dates": ds, "c": c, "a": a}
    return out


def fill_names(tq, rows):
    """给入选题补中文名。TQ 只有 get_stock_info 单只查（原代码拿不到名，页面上一排数字）。

    只查**真正被选中的**票（几百只），不是全市场——7ms/只，几千只要几十秒，没必要。
    """
    codes = sorted({p["code"] for r in rows for p in (r.get("picks") or [])
                    if p.get("code") and (not p.get("name") or p["name"] == p["code"])})
    cache = {}
    for c in codes:
        try:
            cache[c] = (tq.get_stock_info(c) or {}).get("Name") or c
        except Exception:
            cache[c] = c
    n = 0
    for r in rows:
        for p in (r.get("picks") or []):
            nm = cache.get(p.get("code"))
            if nm and nm != p.get("name"):
                p["name"] = nm
                n += 1
    return len(codes), n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=1000, help="板块 K 根数（默认 1000≈4 年）")
    ap.add_argument("--prefer", default="test")
    ap.add_argument("--names-only", action="store_true",
                    help="只给已有 JSON 补股票名（不重算，几秒）")
    args = ap.parse_args()

    if args.names_only:
        doc = json.loads(OUT.read_text(encoding="utf-8"))
        tq = _tq(args.prefer)
        nq, np_ = fill_names(tq, doc["rows"])
        doc["names_filled"] = True
        OUT.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        print(f"[backfill] 补名：查 {nq} 只，写入 {np_} 处")
        return

    t0 = time.time()
    tq = _tq(args.prefer)
    print(f"[backfill] 版本 {VERSION}，板块 K count={args.count}", flush=True)

    boards, alldates = fetch_boards(tq, args.count)
    print(f"[backfill] 板块 {len(boards)}，日历 {alldates[0]} ~ {alldates[-1]} "
          f"{round(time.time() - t0, 1)}s", flush=True)

    sigs = all_signals(boards)
    n_sig = sum(len(v) for v in sigs.values())
    print(f"[backfill] 历史信号 {n_sig} 条，覆盖板块 {len(sigs)}", flush=True)

    # 按「入场年份」分组，每年只取当年需要的成分股 K
    by_year = {}
    for c, sl in sigs.items():
        for s in sl:
            by_year.setdefault(s["ci_day"][:4], {}).setdefault(c, []).append(s)
    print("[backfill] 按年", {y: (len(v), sum(len(x) for x in v.values()))
                            for y, v in sorted(by_year.items())}, flush=True)

    meta = board_meta()

    # 主线观察：每条线最近一次「差一点」的机会（不限波次），用来回答「为什么没信号」
    near_by_main = {}
    for c, v in boards.items():
        nm = PK.near_miss(v["c"], v["dates"])
        if not nm:
            continue
        m = (meta.get(c) or {}).get("main") or "未归并"
        cur = near_by_main.get(m)
        if cur is None or (nm["ci_day"] or "") > (cur.get("ci_day") or ""):
            near_by_main[m] = {**nm, "board": v.get("name") or c,
                               "main": m, "dir": (meta.get(c) or {}).get("dir")}
    print(f"[backfill] 主线观察 {len(near_by_main)} 条", flush=True)

    rows = []
    for y in sorted(by_year):
        ty = time.time()
        bset = by_year[y]
        mem = {}
        for c in bset:
            try:
                mem[c] = [m for m in (tq.get_stock_list_in_sector(c, 0) or [])
                          if isinstance(m, str) and len(m) == 9]
            except Exception:
                mem[c] = []
        codes = sorted({m for v in mem.values() for m in v})
        kd = fetch_stock_k(tq, codes, y)
        secs = {c: boards[c] for c in bset}
        sub = PK.backfill_rows(secs, kd, lambda b: mem.get(b) or [],
                               lambda b: boards[b].get("name") or b,
                               meta_of=meta, sigs=bset)
        rows.extend(sub)
        print(f"[backfill]   {y}: 板块 {len(bset)} 个股 {len(codes)}(有效 {len(kd)}) "
              f"→ {len(sub)} 行  {round(time.time() - ty, 1)}s", flush=True)

    rows.sort(key=lambda x: (x["day"], x["name"] or ""))
    nq, _np = fill_names(tq, rows)
    print(f"[backfill] 补股票名：{nq} 只", flush=True)
    agg = PK.aggregate(rows)
    doc = {
        "ver": VERSION,
        "asof": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "win": PK.WIN, "bars": args.count,
        "cal": {"d0": alldates[0] if alldates else None,
                "d1": alldates[-1] if alldates else None},
        "n_sec": len(boards), "n_sig": n_sig,
        "stage": [PK.STAGE_MIN, PK.STAGE_MAX],
        "near_by_main": near_by_main,
        "n_rows": len(rows), "agg": agg, "rows": rows,
    }
    OUT.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    print(f"[backfill] 写入 {OUT.name}：{len(rows)} 行，{round(OUT.stat().st_size / 1024)}KB，"
          f"总耗时 {round(time.time() - t0, 1)}s", flush=True)
    for h in ("1", "3", "5", "10"):
        st = agg["by_h"].get(h)
        print(f"   T+{h}: {st}" if st else f"   T+{h}: 无样本", flush=True)
    print(f"   至今: {agg['to_now']}", flush=True)


if __name__ == "__main__":
    main()
