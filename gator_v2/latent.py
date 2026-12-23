# -*- coding: utf-8 -*-
"""潜伏主线：把人工研究的分级清单，变成可实时验证的状态机。

定位：**只做状态描述与跟进提示，不给买卖建议**。研究结论（哪些票、属于几线、
什么催化、什么条件下失效）由人写进 latent_themes.json，本模块负责回答一个问题：
「这条主线现在走到哪一步了，跟我研究时设想的一样吗？」

三条硬约束：
1. 纯计算，不联网 —— 取数在 server.latent_loop，便于单测喂合成数据；
2. 阶段判定基于**可观测的盘面事实**（涨停数/分级涨幅/放量家数/板块涨幅），
   不用「消息面强弱」之类无法量化输入，避免自我循环论证；
3. 每个判定都要给出「为什么」和「下一步看什么」，否则用户无法判断系统是不是瞎猜。
"""
from __future__ import annotations


def limit_pct(code: str, name: str) -> float:
    """该票的涨跌停幅度（%）。北交所 30 / 创业科创 20 / ST 5 / 主板 10。"""
    c, n = str(code or ""), str(name or "")
    if c.startswith(("83", "87", "88", "92", "43", "40")):
        return 30.0
    if "ST" in n.upper():
        return 5.0
    if c.startswith(("30", "68")):
        return 20.0
    return 10.0


def is_limit_up(row: dict) -> bool:
    """按板块限幅判涨停（不用固定 9.9%，否则创业板 10% 会被当成涨停）。"""
    pct = row.get("pct")
    if pct is None:
        return False
    return float(pct) >= limit_pct(row.get("code"), row.get("name")) - 0.15


def is_limit_down(row: dict) -> bool:
    pct = row.get("pct")
    if pct is None:
        return False
    return float(pct) <= -(limit_pct(row.get("code"), row.get("name")) - 0.15)


def tier_stat(rows: list) -> dict:
    """一级（一个梯队）的实时统计。

    rows: [{code,name,pct,vr,amt_yi,price,gap,high_pct,low_pct,open_pct,...}]
    """
    rows = [r for r in (rows or []) if r.get("pct") is not None]
    n = len(rows)
    if not n:
        return {"n": 0, "up": 0, "down": 0, "flat": 0, "avg": None,
                "limit_up": 0, "limit_down": 0, "vol_up": 0, "zhaban": 0,
                "strongest": None, "weakest": None, "rows": []}
    pcts = [float(r["pct"]) for r in rows]
    lu = [r for r in rows if is_limit_up(r)]
    ld = [r for r in rows if is_limit_down(r)]
    # 炸板：最高摸到涨停幅附近（high_pct ≥ 限幅-0.3）但现价没封住
    zb = [r for r in rows
          if r.get("high_pct") is not None
          and float(r["high_pct"]) >= limit_pct(r.get("code"), r.get("name")) - 0.3
          and not is_limit_up(r)]
    vol_up = [r for r in rows if (r.get("vr") or 0) >= 1.5]
    srt = sorted(rows, key=lambda r: -float(r["pct"]))
    return {
        "n": n,
        "up": sum(1 for p in pcts if p > 0),
        "down": sum(1 for p in pcts if p < 0),
        "flat": sum(1 for p in pcts if p == 0),
        "avg": round(sum(pcts) / n, 2),
        "limit_up": len(lu),
        "limit_down": len(ld),
        "vol_up": len(vol_up),
        "zhaban": len(zb),
        "strongest": {"code": srt[0].get("code"), "name": srt[0].get("name"),
                      "pct": round(float(srt[0]["pct"]), 2)},
        "weakest": {"code": srt[-1].get("code"), "name": srt[-1].get("name"),
                    "pct": round(float(srt[-1]["pct"]), 2)},
        "rows": srt,
    }


def _tier(stats: dict, lv: int) -> dict:
    return stats.get(lv) or {"n": 0, "avg": None, "limit_up": 0, "vol_up": 0,
                             "zhaban": 0, "up": 0, "down": 0}


def theme_state(stats: dict, sectors: dict = None, leader: str = None,
                rows_by_code: dict = None, hm: int = None) -> dict:
    """主线阶段判定：潜伏 / 启动 / 发酵 / 退潮 / 回踩。

    判定顺序刻意是「退潮门 → 发酵门 → 启动门 → 潜伏」，理由：
    亏钱/破位一旦出现，优先级高于任何多头信号——先确认没坏，再说好不好。
    这也和 m30 的跌停门、m28 的环境否决同一套哲学：**先过否决项**。

    hm：当前分钟数（小时*60+分）。开盘前 30 分钟不判「回踩」——盘初量能本来就没出来，
    「缩量」是常态不是特征，此时判回踩会把「还没开盘交易」误读成「缩量整理」。
    """
    t1, t2, t3 = _tier(stats, 1), _tier(stats, 2), _tier(stats, 3)
    secs = sectors or {}
    sec_vals = [v for v in secs.values() if isinstance(v, (int, float))]
    sec_avg = round(sum(sec_vals) / len(sec_vals), 2) if sec_vals else None
    sec_best = max(secs.items(), key=lambda kv: kv[1]) if sec_vals else None

    # 龙头（人工指定）的实时状态：封板 / 炸板 / 回落
    lead_row = (rows_by_code or {}).get(leader) if leader else None
    lead_state = None
    if lead_row and lead_row.get("pct") is not None:
        if is_limit_up(lead_row):
            lead_state = "封板"
        elif (lead_row.get("high_pct") or 0) >= limit_pct(lead_row.get("code"),
                                                          lead_row.get("name")) - 0.3:
            lead_state = "炸板"
        elif float(lead_row["pct"]) < 0:
            lead_state = "翻绿"
        else:
            lead_state = "红盘未封"

    lu1, lu_all = t1.get("limit_up") or 0, sum((_tier(stats, i).get("limit_up") or 0)
                                              for i in (1, 2, 3))
    avg1 = t1.get("avg")
    avg3 = t3.get("avg")
    zb_all = sum((_tier(stats, i).get("zhaban") or 0) for i in (1, 2, 3))

    # ① 退潮门：龙头翻绿/炸板 + 一线转弱，或三线集体杀跌
    if lead_state in ("翻绿", "炸板") and avg1 is not None and avg1 <= -1.5:
        return {"phase": "退潮", "level": "down",
                "why": f"龙头{lead_state}、一线均涨{avg1:+.2f}%，主线失去承接",
                "watch": ["一线是否有个股逆势回封", "三线是否补跌（补跌=资金彻底撤离）"]}
    if avg1 is not None and avg1 <= -3:
        return {"phase": "退潮", "level": "down",
                "why": f"一线均涨{avg1:+.2f}%，主线整体破位",
                "watch": ["跌停是否扩散到二线", "缩量下跌（可再观察）还是放量下跌（确认撤离）"]}
    if (t1.get("limit_down") or 0) >= 1:
        return {"phase": "退潮", "level": "down",
                "why": "一线出现跌停，题材逻辑被证伪或资金踩踏",
                "watch": ["是否有个股逆势拉回", "板块成交额是否萎缩"]}

    # ② 发酵门：优先级仅次于退潮
    if lu1 >= 2 or (lu_all >= 5 and (sec_avg is None or sec_avg >= 1)):
        return {"phase": "发酵", "level": "up",
                "why": (f"一线{lu1}家涨停、全级{lu_all}家涨停"
                        + (f"，关联板块均涨{sec_avg:+.2f}%" if sec_avg is not None else "")),
                "watch": ["炸板率（当前 %d 家炸板）是否走高" % zb_all,
                          "二线是否跟上（不跟=只有龙头在走，扩散失败）",
                          "是否出现 3 连板以上高度票（有高度才有接力）"]}
    if sec_avg is not None and sec_avg >= 3 and lu_all >= 3:
        return {"phase": "发酵", "level": "up",
                "why": f"关联板块均涨{sec_avg:+.2f}%、全级{lu_all}家涨停，板块级联",
                "watch": ["板块涨幅排名是否进前 10", "涨停梯队是否成型（1-2-3 板）"]}

    # ③ 启动门
    # 放量条件从 9:45 起才采信：开盘前 15 分钟量比是按进度外推的，天然虚高
    # （实测 9:32 万集科技量比 16.27、一线 4/4 全"放量"），拿它当启动依据会天天误判。
    _vol_ok = (hm is None or hm >= 585)
    if lu1 >= 1 or (avg1 is not None and avg1 >= 2 and (t1.get("vol_up") or 0) >= 1
                    and _vol_ok):
        return {"phase": "启动", "level": "warm",
                "why": (f"一线{lu1}家涨停" if lu1 else
                        f"一线均涨{avg1:+.2f}% 且 {t1.get('vol_up')} 家放量"),
                "watch": ["次日一线能否溢价（接力意愿）", "二线启动信号=平台股（千方/深城交）连续放量",
                          "板块成交额是否放大（题材需要量能确认）"]}

    # ④ 回踩：曾启动、现在缩量整理（一线微跌但没破位）。开盘 30 分钟内不判。
    if (hm is None or hm >= 600) and avg1 is not None and -1.5 < avg1 <= 0.5 \
            and (t1.get("vol_up") or 0) == 0:
        return {"phase": "回踩", "level": "dim",
                "why": f"一线均涨{avg1:+.2f}%，无放量（{zb_all} 家炸板），缩量整理",
                "watch": ["是否回踩不破前一日低点（5 日线战法口径）",
                          "有无新的招标/政策消息重新点火"]}

    # ⑤ 潜伏：没有明确信号，继续等
    why = "一线无涨停、无放量，主线尚未启动"
    if sec_best:
        why += f"（关联板块最强 {sec_best[0]} {sec_best[1]:+.2f}%）"
    return {"phase": "潜伏", "level": "dim", "why": why,
            "watch": ["催化落地节奏：强标是否正式发文 / 招标是否开标",
                      "一线龙头是否出现放量首板（第一确认信号）"]}


def common_sectors(rel_map: dict, min_ratio: float = 0.4) -> list:
    """板块关联：哪些板块被这批标的共同占据。

    rel_map: {code: {"hy": 行业, "gn": [概念...]}}
    min_ratio: 至少多少比例的标的同时属于该板块才算「共同板块」。
    为什么按比例而不按次数：3 只票全在「车联网」里比 30 只票里 5 只在「深圳本地」
    更有意义，比例能区分「核心归属」和「泛概念沾边」。
    """
    if not rel_map:
        return []
    codes = [c for c in rel_map if rel_map[c]]
    n = len(codes)
    if not n:
        return []
    cnt = {}
    for c in codes:
        r = rel_map[c] or {}
        tags = set()
        hy = r.get("hy")
        if hy:
            tags.add(str(hy))
        for g in (r.get("gn") or []):
            if g:
                tags.add(str(g))
        for t in tags:
            cnt[t] = cnt.get(t, 0) + 1
    out = [{"sector": k, "n": v, "ratio": round(v / n, 2)}
           for k, v in cnt.items() if v / n >= min_ratio]
    out.sort(key=lambda x: (-x["n"], x["sector"]))
    return out[:8]


def watch_points(stats: dict, state: dict, sectors: dict = None) -> list:
    """把「现在该看什么」拼成给盘中的可执行清单（只描述观察点，不是操作建议）。"""
    t1 = _tier(stats, 1)
    out = list(state.get("watch") or [])
    if (t1.get("zhaban") or 0) >= 1:
        out.append(f"一线 {t1['zhaban']} 家炸板 —— 摸板未封是分歧的直接读数")
    if (t2 := _tier(stats, 2)).get("avg") is not None and t1.get("avg") is not None:
        if t1["avg"] - t2["avg"] >= 3:
            out.append("一线明显强于二线，扩散尚未发生（只有核心在走）")
        elif t2["avg"] - t1["avg"] >= 2:
            out.append("二线强于一线，资金在向扩散环节轮动")
    t3 = _tier(stats, 3)
    if t3.get("avg") is not None and t3["avg"] <= -2:
        out.append("三线普跌 —— 外围资金已退，主线高度依赖核心票")
    return out[:6]
