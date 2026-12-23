# -*- coding: utf-8 -*-
"""个股级涨停台账 —— 打板专项(m32)与断板锚的唯一地基。

为什么必须有个股级台账：
`daily_archive.json` 只有聚合值（hy_first / ladder / themes），算不出这三件事——
  · 谁在几天前断的板：大业股份 10-26 断板，10-27 才是 T+1，需要回看 10-23 的涨停池；
  · 谁先启动：龙头认定的核心变量 lead_days（个股首板日 − 板块启动日）；
  · 断板后第几天：衰减权重 W_decay（当日 1.00 / T+2 0.60 / T+3 0.30 / T+4 退役）。
没有台账，断板锚只能靠"昨日涨停池减今日涨停池"推一天，再往前全是黑的。

口径说明：
  · 只落**事件日**（涨停 / 炸板 / 跌停），普通交易日不落行 —— 台账是事件流，不是行情库；
  · 东财池的三类单位：amount / fund / ltsz 是**元**，hs 是**百分比**；
  · 涨跌幅、开高低收一律从本地 TQ 日K 重算，不用池里的 zdp（池里 zdp 与 K 线口径偶有偏差，
    而且断板日根本不在池里，必须用 K 才能统一）；
  · amt_ma5 是**不含当日**的前 5 日均额（量比基准），ma5/ma10/ma20 含当日。

东财涨停池支持历史日期、约保留 1 个月 → 上线当天就能回填 30 个交易日。
"""
import json
import math
import sys
import time
from datetime import datetime, date
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "gator_v2" / "data" / "zt_ledger.jsonl"

_EM_UT = "7eea3edcaed734bea9cbfc24409ed989"
_EM_UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}

# trust_env=False：本机系统代理会挡掉东财/腾讯/新浪全部外网源（server.py 同一个坑）
_S = requests.Session()
_S.trust_env = False


# ---------------- 东财情绪池 ----------------
def _em(kind: str, ds: str):
    """kind ∈ ZT 涨停 / ZB 炸板 / DT 跌停。失败返回 None（**绝不返回空列表冒充"0 家"**）。"""
    ep = f"getTopic{kind}Pool"
    sort = "fbt%3Aasc"
    url = (f"https://push2ex.eastmoney.com/{ep}?ut={_EM_UT}"
           f"&dpt=wz.ztzt&Pageindex=0&pagesize=600&sort={sort}&date={ds}")
    for attempt in range(3):
        try:
            r = _S.get(url, headers=_EM_UA, timeout=12)
            pool = (r.json().get("data") or {}).get("pool")
            if pool is not None:
                return pool
        except Exception:
            pass
        time.sleep(1.5 + attempt)
    return None


# ---------------- TQ 日K ----------------
def _tq_load(prefer="test"):    # v5.9.4 恢复测试版（主服务同通道，2026-11-06）
    """独立进程连 TQ。ledger 是离线/盘后重活，测试版正式版都行，默认测试版。"""
    path = r"D:\new_tdx_hd_test\PYPlugins\user" if prefer == "test" else r"D:\new_tdx64\PYPlugins\user"
    sys.path.insert(0, path)
    import pandas  # noqa: F401
    from tqcenter import tq as _tq
    _tq.initialize(__file__)
    return _tq


def limit_pct(code, name=""):
    """该票的涨跌停幅度（%）。北交所 30 / 创业科创 20 / ST 5 / 主板 10。

    台账里跌停要用它从 K 线判：东财跌停池连历史日期都经常返空列表（≠0 家），
    不能拿"池子是空的"当"没有跌停"。
    """
    c, n = str(code or "").split(".")[0], str(name or "")
    if c.startswith(("83", "87", "88", "92", "43", "40")):
        return 30.0
    if "ST" in n.upper():
        return 5.0
    if c.startswith(("30", "68")):
        return 20.0
    return 10.0


def _tqc(code6):
    """6 位代码 → TQ 代码（603278 → 603278.SH）。东财池给的是裸 6 位。"""
    c = str(code6).split(".")[0].strip()
    if len(c) != 6:
        return str(code6)
    if c.startswith(("6", "9")):
        return c + ".SH"
    if c.startswith(("0", "2", "3")):
        return c + ".SZ"
    if c.startswith(("4", "8")):
        return c + ".BJ"
    return c + ".SH"


def _tq_k(tq, codes, count=45):
    """批量日K，返 {code: [(day, o,h,l,c,amt), ...]}（按日期升序）。

    一次 200 只是实测比较稳的批大小；再大容易超时。
    """
    out = {}
    codes = [c for c in codes if c]
    for i in range(0, len(codes), 200):
        batch = codes[i:i + 200]
        try:
            md = tq.get_market_data(field_list=["Open", "High", "Low", "Close", "Amount"],
                                    stock_list=batch, count=count, period="1d",
                                    dividend_type="none") or {}
        except Exception as e:
            print(f"  [K] 批次 {i} 失败 {e}", flush=True)
            continue
        op, hi, lo, cl, am = (md.get(k) for k in ("Open", "High", "Low", "Close", "Amount"))
        if cl is None:
            continue
        for c in batch:
            try:
                s = cl[c].dropna()
            except Exception:
                continue
            if s is None or len(s) == 0:
                continue
            rows = []
            for ts in s.index:
                try:
                    # Amount 单位是**万元**，台账统一存**元**（东财池的 amount/fund/ltsz 都是元）
                    rows.append((ts.strftime("%Y%m%d"),
                                 float(op[c][ts]), float(hi[c][ts]), float(lo[c][ts]),
                                 float(cl[c][ts]), float(am[c][ts]) * 1e4))
                except Exception:
                    continue
            if rows:
                out[c] = rows
    return out


def _idx(rows):
    """[(day,...)] → {day: i}"""
    return {r[0]: i for i, r in enumerate(rows)}


def _ma(rows, i, n):
    if i + 1 < n:
        return None
    seg = [rows[j][4] for j in range(i + 1 - n, i + 1)]
    return round(sum(seg) / n, 3)


def _amt_ma5(rows, i, n=5):
    """前 n 日均额（**不含当日**），量比/放量的基准。"""
    if i < n:
        return None
    seg = [rows[j][5] for j in range(i - n, i)]
    return round(sum(seg) / n, 1)


# ---------------- 台账构建 ----------------
def _trading_days(tq, n=35):
    """从指数日K取真实交易日（比维护 HOLIDAYS 骨架可靠）。"""
    k = _tq_k(tq, ["000001.SH"], count=n + 5)
    rows = k.get("000001.SH") or []
    return [r[0] for r in rows[-n:]]


def _build_rows(tq, tdays, pools, k=None, verbose=False):
    """给定日期列表与各日池子 → 台账行。日K 可外部传入（增量场景只拉一天）。"""
    codes = set()
    for ds in tdays:
        for kind in ("ZT", "ZB", "DT"):
            for x in (pools.get(ds, {}).get(kind) or []):
                if x.get("c"):
                    codes.add(str(x["c"]))
    if k is None:
        if not codes:
            return []
        if verbose:
            print(f"共 {len(codes)} 只标的，开始拉日K...", flush=True)
        # 东财池是裸 6 位代码，TQ 必须带交易所后缀；回查时再映射回 6 位
        c2t = {c: _tqc(c) for c in codes}
        k_raw = _tq_k(tq, sorted(c2t.values()), count=45)
        k = {c: k_raw.get(t) for c, t in c2t.items() if k_raw.get(t)}
        if verbose:
            print(f"日K 到手 {len(k)} / {len(codes)} 只", flush=True)

    rows = []
    for ds in tdays:
        p = pools[ds]
        zt = {str(x.get("c")): x for x in (p["ZT"] or []) if x.get("c")}
        zb = {str(x.get("c")): x for x in (p["ZB"] or []) if x.get("c")}
        dt = {str(x.get("c")): x for x in (p["DT"] or []) if x.get("c")}
        for c in set(zt) | set(zb) | set(dt):
            src = zt.get(c) or zb.get(c) or dt.get(c) or {}
            kr = k.get(c) or []
            ix = _idx(kr)
            i = ix.get(ds)
            if i is None:          # K 线里没这天（停牌/新股），用池字段兜底
                o = h = l = cl = pc = None
                amt = float(src.get("amount") or 0)
                pct = src.get("zdp")
            else:
                _, o, h, l, cl, amt = kr[i]
                pc = kr[i - 1][4] if i > 0 else None
                pct = round((cl / pc - 1) * 100, 2) if pc else src.get("zdp")
            lbc = int(src.get("lbc") or 1)
            tj = src.get("zttj") or {}
            d2 = int(tj.get("days") or lbc or 1)
            rows.append({
                "d": ds, "c": c, "n": src.get("n"), "hy": src.get("hybk"),
                "lbc": lbc, "days": d2, "ct": int(tj.get("ct") or lbc or 1),
                "fbt": src.get("fbt"), "lbt": src.get("lbt"), "zbc": int(src.get("zbc") or 0),
                "fund": float(src.get("fund") or 0), "amount": amt,
                "ltsz": float(src.get("ltsz") or 0), "hs": src.get("hs"),
                "o": o, "h": h, "l": l, "cl": cl, "pc": pc, "pct": pct,
                "is_zt": 1 if c in zt else 0,
                "is_zb": 1 if c in zb else 0,
                # 跌停主力口径走 K 线（东财跌停池历史日期常返空），池子命中只是加分
                "is_dt": 1 if (c in dt or (pct is not None and
                                           pct <= -(limit_pct(c, src.get("n")) - 0.3))) else 0,
                "is_fb": 1 if (c in zt and lbc <= 1 and d2 <= 1) else 0,
                "amt_ma5": _amt_ma5(kr, i) if i is not None else None,
                "ma5": _ma(kr, i, 5) if i is not None else None,
                "ma10": _ma(kr, i, 10) if i is not None else None,
                "ma20": _ma(kr, i, 20) if i is not None else None,
            })
    return rows


def rebuild(tq, days=30, verbose=True):
    """回填最近 N 个交易日的台账，返回统计。**整份重写**（幂等）。"""
    tdays = _trading_days(tq, days + 5)[-days:]
    # **盘中不写今天**：今天那根日K的 Amount 是「到此刻累计」，重算等于把半天
    # 成交额钉成全天。今天的行交 `append_day`（15:05 后跑），这里只回填历史。
    today = datetime.now().strftime("%Y%m%d")
    if tdays and tdays[-1] == today and datetime.now().hour * 100 + datetime.now().minute < 1500:
        tdays = tdays[:-1]
        if verbose:
            print(f"盘中：跳过今天 {today}（成交额仍是累计值，收盘后走 --append）", flush=True)
    if not tdays:
        return {"ok": False, "msg": "没有可回填的历史交易日"}
    if verbose:
        print(f"台账回填 {len(tdays)} 个交易日 {tdays[0]} ~ {tdays[-1]}", flush=True)

    pools, codes = {}, set()
    for ds in tdays:
        p = {}
        for kind in ("ZT", "ZB", "DT"):
            got = _em(kind, ds)
            p[kind] = got
            if got:
                codes |= {str(x.get("c")) for x in got if x.get("c")}
            if verbose:
                flag = "缺" if got is None else len(got)
                print(f"  {ds} {kind}: {flag}", flush=True)
        pools[ds] = p
        time.sleep(0.4)

    if not codes:
        return {"ok": False, "msg": "一个池子都没取到，检查外网/代理"}

    rows = _build_rows(tq, tdays, pools, verbose=verbose)

    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(PATH)

    st = {"ok": True, "days": len(tdays), "rows": len(rows), "codes": len(codes),
          "from": tdays[0], "to": tdays[-1]}
    if verbose:
        n_zt = sum(r["is_zt"] for r in rows)
        n_zb = sum(r["is_zb"] for r in rows)
        n_fb = sum(r["is_fb"] for r in rows)
        print(f"写入 {len(rows)} 行（涨停 {n_zt} / 炸板 {n_zb} / 首板 {n_fb}）→ {PATH}", flush=True)
        # 断板检测自检
        b = broken_on(load(), tdays[-1], n=5)
        print(f"自检：{tdays[-1]} 断板候选 {len(b)} 只，前 5: "
              f"{[(x['name'], x['lbc'], x['td']) for x in b[:5]]}", flush=True)
    return st


def append_day(tq, ds=None, verbose=True):
    """增量追加/更新**当天**台账（日终跑一次）。

    为什么需要它：`rebuild` 是整份重写，每天全量重建要拉 30 天池子 + 几百只日K，
    盘后跑一次很重、还会把当时的实时字段一起改写掉。日常只需要把今天这批
    「涨停/炸板/跌停」的行并进去，其余日期原样保留。
    **同一天重复跑是幂等的**（先删该日旧行再写新行）。
    """
    ds = ds or datetime.now().strftime("%Y%m%d")
    # **盘中不许追加**：日K 当天的 Amount 是"到此刻累计"，10:30 写进去等于把
    # 半天的成交额永久钉成全天（台账本身没有"这条是半天的"标记，事后无法分辨）。
    if ds == datetime.now().strftime("%Y%m%d"):
        now = datetime.now()
        if now.hour * 100 + now.minute < 1500:
            return {"ok": False, "msg": "盘中不追加（当天K线成交额还是累计值，须 15:00 后）",
                    "day": ds}
    pools = {ds: {"ZT": _em("ZT", ds), "ZB": _em("ZB", ds), "DT": _em("DT", ds)}}
    if not any(pools[ds].values()):
        return {"ok": False, "msg": f"{ds} 三个池子都没取到，跳过（不写空日）", "day": ds}
    rows = _build_rows(tq, [ds], pools, verbose=verbose)
    if not rows:
        return {"ok": False, "msg": f"{ds} 无事件行", "day": ds}

    old = []
    try:
        with PATH.open(encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    r = json.loads(ln)
                except Exception:
                    continue
                if r.get("d") != ds:
                    old.append(r)
    except FileNotFoundError:
        pass
    merged = old + rows
    merged.sort(key=lambda r: (r["d"], r["c"]))
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for r in merged:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(PATH)
    _LOAD["data"] = None            # 让下次 load 重新读
    st = {"ok": True, "day": ds, "rows": len(rows), "total": len(merged),
          "replaced": len(old) != len(merged) - len(rows)}
    if verbose:
        print(f"[ledger] {ds} 追加 {len(rows)} 行（涨停 {sum(r['is_zt'] for r in rows)} / "
              f"炸板 {sum(r['is_zb'] for r in rows)} / 首板 {sum(r['is_fb'] for r in rows)}），"
              f"总 {len(merged)} 行", flush=True)
    return st


def audit(days=None):
    """台账一致性核对（用户要求「各项数据要核实清楚」）。

    台账是按「某日池子」落的，池子偶发错位会把**别的票的字段**写进这一行：
    实测 20261026 的 603719（良品铺子 1 板）被写成「赛福天 3 板」，
    于是它被当成「赛福天断板第 1 天」进了锚池——而真赛福天当天是四板一字。
    这类错误从单行看不出来（代码/价格/成交额都是它自己的），只有跨行比才暴露。

    四类检查：
      ① 同一 code 跨日名称不一致
      ② 同一 (日, 名称) 对应多个 code（名字撞车 = 有错位）
      ③ 同一 (日, 名称) 的 lbc/fund/ltsz 完全一致但 code 不同（整行复制）
      ④ 名称在不同 code 之间「借用」（A 的名字出现在 B 的号上）
    """
    days = days or load(ttl=0)
    ds_list = days_sorted(days)
    issues = []
    # ① 跨日名称不一致
    names = {}
    for ds in ds_list:
        for c, r in (days.get(ds) or {}).items():
            names.setdefault(c, {}).setdefault(str(r.get("n") or ""), []).append(ds)
    for c, m in names.items():
        if len(m) > 1:
            major = max(m.items(), key=lambda kv: len(kv[1]))[0]
            for nm, dds in m.items():
                if nm != major:
                    issues.append({"kind": "跨日名称不一致", "code": c, "name": nm,
                                   "expect": major, "days": dds[:6], "n": len(dds)})
    # ② / ③ 同日名称撞车与整行复制
    for ds in ds_list:
        byname = {}
        for c, r in (days.get(ds) or {}).items():
            byname.setdefault(str(r.get("n") or ""), []).append(r)
        for nm, rs in byname.items():
            if len(rs) > 1:
                sig = {(r.get("lbc"), r.get("fund"), r.get("ltsz")) for r in rs}
                kind = "整行复制（同源字段一致）" if len(sig) == 1 else "同日名称撞车"
                issues.append({"kind": kind, "code": "/".join(r["c"] for r in rs),
                               "name": nm, "days": [ds], "n": len(rs)})
    # ④ 名称借用：某 code 的历史名称出现在另一个 code 上
    for c, m in names.items():
        for nm in m:
            owners = [c2 for c2, m2 in names.items() if c2 != c and nm in m2]
            if owners:
                issues.append({"kind": "名称借用", "code": c, "name": nm,
                               "expect": "属 " + "/".join(owners[:3]), "days": m[nm][:3],
                               "n": len(m[nm])})
    return issues


def repair_meta(days_back=20, verbose=True):
    """只重刷台账的**池子字段**（名称/行业/连板/封单/流通/换手），不动任何 K 线字段。

    为什么不直接 `--rebuild`：rebuild 会重算 amount/o/h/l/cl，而**今天的日K成交额
    还是盘中累计值**，重算等于把半天成交额钉成全天。repair 只修元数据，安全。
    """
    days = load(ttl=0)
    ds_list = [d for d in days_sorted(days)][-days_back:]
    today = datetime.now().strftime("%Y%m%d")
    fixed, checked = 0, 0
    for ds in ds_list:
        if ds == today and datetime.now().hour * 100 + datetime.now().minute < 1500:
            continue                      # 今天的行交 append_day（收盘后）
        fresh = {}
        for kind in ("ZT", "ZB", "DT"):
            for x in (_em(kind, ds) or []):
                if x.get("c"):
                    fresh[str(x["c"])] = x
        if not fresh:
            continue
        for c, r in (days.get(ds) or {}).items():
            checked += 1
            s = fresh.get(c)
            if not s:
                continue
            tj = s.get("zttj") or {}
            new = {"n": s.get("n"), "hy": s.get("hybk"),
                   "lbc": int(s.get("lbc") or 1),
                   "days": int(tj.get("days") or s.get("lbc") or 1),
                   "ct": int(tj.get("ct") or s.get("lbc") or 1),
                   "fbt": s.get("fbt"), "lbt": s.get("lbt"),
                   "zbc": int(s.get("zbc") or 0),
                   "fund": float(s.get("fund") or 0),
                   "ltsz": float(s.get("ltsz") or 0), "hs": s.get("hs")}
            diff = {k: (r.get(k), v) for k, v in new.items() if r.get(k) != v}
            if diff:
                r.update(new)
                fixed += 1
                if verbose:
                    print(f"  {ds} {c} {r.get('n')} 修正 " +
                          ", ".join(f"{k}:{a}→{b}" for k, (a, b) in list(diff.items())[:4]),
                          flush=True)
        time.sleep(0.3)
    if fixed:
        tmp = PATH.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            for ds in days_sorted(days):
                for r in days[ds].values():
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
        tmp.replace(PATH)
        _LOAD["data"] = None
    st = {"ok": True, "checked": checked, "fixed": fixed, "days": len(ds_list)}
    if verbose:
        print(f"[ledger] 核对 {checked} 行，修正 {fixed} 行", flush=True)
    return st


# ---------------- 读取 ----------------
_LOAD = {"data": None, "ts": 0.0, "mtime": 0.0}


def load(ttl=300):
    """{day: {code: row}}，按文件 mtime 失效。"""
    try:
        mt = PATH.stat().st_mtime
    except Exception:
        return {}
    now = time.time()
    if _LOAD["data"] is not None and _LOAD["mtime"] == mt and now - _LOAD["ts"] < ttl:
        return _LOAD["data"]
    out = {}
    try:
        with PATH.open(encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    r = json.loads(ln)
                except Exception:
                    continue
                out.setdefault(r["d"], {})[r["c"]] = r
    except Exception:
        return {}
    _LOAD.update({"data": out, "ts": now, "mtime": mt})
    return out


def days_sorted(days=None):
    return sorted((days if days is not None else load()).keys())


def broken_on(days, ds, n=6, min_lbc=1):
    """ds 当日的「断板候选」：最近 n 个交易日内涨停过、但 ds 当日没有涨停也没跌停。

    返回 [{code,name,hy,lbc,d_last,td,row_last}]，td = 断板第几天（断板次日=1）。

    **不能只扫 ds 当天的台账行**：一只票断板那天可能有行（炸板），但断板后第二天
    通常既不是涨停也不是炸板 → ds 当天根本没有它的行。大业股份 10-26 炸板（有行），
    10-27 收 +1.80%（无行），按"扫当天行"的口径就永远找不到它。
    所以改成扫描窗口内所有涨停记录的并集，再用 ds 当天是否有涨停来排除。

    也不等价于「昨日涨停池 − 今日涨停池」：那只覆盖 T+1。有台账才能看见 T+2/T+3/T+4。
    """
    ds_list = days_sorted(days)
    if not ds_list:
        return []
    pos = ds_list.index(ds) if ds in ds_list else len(ds_list)
    win = [d for d in ds_list[:pos] if d < ds][-n:]
    if ds in ds_list:                     # 当日已有台账行，窗口含当日（用于排除）
        win = [d for d in ds_list[:pos + 1]][-n:]

    last_zt = {}
    for d in win:
        for c, r in (days.get(d) or {}).items():
            if r.get("is_zt"):
                last_zt[c] = (d, r)        # 后来的覆盖前面的 = 最近一次涨停
    today = days.get(ds) or {}

    out = []
    for c, (d0, r0) in last_zt.items():
        t = today.get(c)
        if t and (t.get("is_zt") or t.get("is_dt")):
            continue
        lbc = int(r0.get("lbc") or 1)
        if lbc < min_lbc:
            continue
        td = (pos - ds_list.index(d0)) if ds in ds_list else \
            len([d for d in ds_list if d > d0 and d <= ds])
        if td < 1 or td > n:
            continue
        out.append({"code": c, "name": (t or r0).get("n"), "hy": (t or r0).get("hy"),
                    "lbc": lbc, "d_last": d0, "td": td, "row_last": r0,
                    "row_today": t})
    out.sort(key=lambda x: (-x["lbc"], x["td"]))
    return out


def stats(days=None):
    days = days or load()
    ds = days_sorted(days)
    if not ds:
        return {"ok": False}
    last = ds[-1]
    t = days[last]
    return {
        "ok": True, "from": ds[0], "to": last, "days": len(ds),
        "rows": sum(len(v) for v in days.values()),
        "last": {"zt": sum(r["is_zt"] for r in t.values()),
                 "zb": sum(r["is_zb"] for r in t.values()),
                 "dt": sum(r["is_dt"] for r in t.values()),
                 "fb": sum(r["is_fb"] for r in t.values())},
        "broken": len(broken_on(days, last)),
    }


# ---------------- CLI ----------------
def main():
    import argparse
    ap = argparse.ArgumentParser(description="个股级涨停台账")
    ap.add_argument("--rebuild", type=int, default=0, help="回填 N 个交易日")
    ap.add_argument("--append", nargs="?", const="", default=None,
                    help="增量追加当日（可带 YYYYMMDD），日终跑一次，幂等")
    ap.add_argument("--audit", action="store_true", help="一致性核对：跨日名称/撞车/整行复制")
    ap.add_argument("--repair", nargs="?", const=0, type=int, default=None,
                    help="只重刷池子字段（名称/连板/封单等），不动K线；可带天数")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--check", default="", help="查某只票的台账（代码或名字片段）")
    ap.add_argument("--broken", default="", help="看某日断板候选（YYYYMMDD，默认最新）")
    a = ap.parse_args()

    if a.audit:
        iss = audit()
        if not iss:
            print("一致性核对：无异常")
        for x in iss:
            print(f"[{x['kind']}] {x['code']} 名称={x['name']} "
                  f"应为={x.get('expect')} 涉及{x['n']}行 {x['days']}")
        print(f"共 {len(iss)} 项")
        return
    if a.repair is not None:
        print(json.dumps(repair_meta(a.repair or 20), ensure_ascii=False))
        return
    if a.append is not None:
        st = append_day(_tq_load(), a.append or None)
        print(json.dumps(st, ensure_ascii=False))
        return
    if a.rebuild:
        tq = _tq_load()
        st = rebuild(tq, a.rebuild)
        print(json.dumps(st, ensure_ascii=False))
        return
    if a.check:
        days = load(ttl=0)
        n = 0
        for ds in days_sorted(days):
            for r in days[ds].values():
                if a.check in str(r.get("c")) or a.check in str(r.get("n")):
                    n += 1
                    print(f"{ds} {r['c']} {r['n']} lbc={r['lbc']} pct={r['pct']} "
                          f"zt={r['is_zt']} zb={r['is_zb']} amt={(r['amount'] or 0)/1e8:.1f}亿 "
                          f"ma5={r['ma5']} amt_ma5={(r['amt_ma5'] or 0)/1e8:.1f}亿")
        print(f"共 {n} 行")
        return
    if a.broken:
        days = load(ttl=0)
        ds = a.broken or (days_sorted(days) or ["?"])[-1]
        for x in broken_on(days, ds, n=6):
            r = x["row_last"]
            print(f"{x['code']} {x['name']}({x['hy']}) {x['lbc']}板 断板T+{x['td']} "
                  f"末日{ x['d_last']} amt={(r.get('amount') or 0)/1e8:.1f}亿")
        return
    print(json.dumps(stats(), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
