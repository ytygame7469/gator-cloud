# -*- coding: utf-8 -*-
"""编排层：拉数 → 算指标 → 评分 → 渲染 → 存档，一条直线跑完。"""
from datetime import datetime

from . import config, indicators, sentiment

from .feeds import ItemHub

from .models import Metrics, Report, Snapshot

from .report import render_markdown

from .storage import save_report


def is_trading_day(d) -> bool:
    """周末/节假日不跑；日历误判的兜底在 pipeline 里（疑似非交易日检测）。"""
    if d.weekday() >= 5:
        return False
    return d not in config.HOLIDAYS


def run(date_str: str, out_dir: str = "archive", force: bool = False) -> Report:
    """复盘指定日期（YYYY-MM-DD）。返回 Report 对象（已落盘）。"""
    from datetime import date as _date
    d = _date.fromisoformat(date_str)
    if not force and not is_trading_day(d):
        raise SystemExit(f"{date_str} 非交易日（周末/节假日）。确认补跑请加 --force")

    compact = date_str.replace("-", "")
    hub = ItemHub(compact)
    raw = hub.collect()

    snapshot = Snapshot(
        date=date_str,
        fetched_at=datetime.now().isoformat(timespec="seconds"),
        indices=raw["indices"] or [],
        breadth=raw["breadth"],
        limit_ups=raw["limit_ups"] or [],
        prev_limit_ups=raw["prev_pool"] or [],
        sectors=raw["sectors"] or [],
        klines=raw["klines"] or {},
        sources=raw["sources"] or {},
        degraded=raw["degraded"] or [],
    )
    # 疑似非交易日兜底：指数全平且成交额≈0
    if snapshot.indices and all(i.pct == 0 and i.amount_yi == 0 for i in snapshot.indices):
        snapshot.suspicious_non_trading = True
        snapshot.degraded.append("疑似非交易日数据（指数全平且成交额≈0），请人工确认")

    m = Metrics(date=date_str)

    # ---- 指数共振 / 风格 / MA20 ----
    res = indicators.index_resonance(snapshot.indices)
    st = indicators.style_verdict(snapshot.indices)
    m.resonance, m.resonance_detail = res["verdict"], res["detail"]
    m.style = st["verdict"]
    for sym in ("sh000300", "sz399006"):
        kl = snapshot.klines.get(sym)
        pos = indicators.ma_position(kl)
        m.ma20_pos[sym] = (f"{pos['pos']}，乖离{pos['dist_pct']:+.2f}%，"
                           f"MA20斜率{pos['ma_slope_pct']:+.3f}%") if pos else "K线数据不足"

    if snapshot.breadth:
        m.breadth_ratio = snapshot.breadth.ratio

    lad = indicators.ladder_stats(snapshot.limit_ups)
    m.max_boards = lad["max_boards"]
    m.ladder = {str(k): v for k, v in lad["ladder"].items()}
    m.first_board_ratio = lad["first_ratio"]
    m.zhaban_ratio = lad["zhaban_ratio"]

    conc = indicators.industry_concentration(snapshot.limit_ups)
    m.top_industries = conc["top"]
    m.industry_concentration = conc["ratio"]

    prev_avg = indicators.prev_pool_avg(snapshot.prev_limit_ups)
    m.prev_pool_avg_pct = prev_avg

    # ---- 评分卡 / 评级 / 预案 / 信号表 ----
    sc = sentiment.score_card(snapshot.breadth, lad, prev_avg, res, snapshot.indices)
    m.sentiment_score = sc["total"]
    m.score_items = sc["items"]
    m.rating, m.position_cap, m.action = sentiment.rating_of(sc["total"])
    m.plan = sentiment.if_then_plan(sc["total"], snapshot.breadth, lad,
                                    prev_avg, res, st)
    m.signals = sentiment.build_signals(
        snapshot.breadth, lad, prev_avg, res,
        snapshot.breadth.amount_yi if snapshot.breadth else 0.0, st)
    m.degraded = snapshot.degraded

    report = Report(date=date_str,
                    generated_at=datetime.now().isoformat(timespec="seconds"),
                    snapshot=snapshot, metrics=m)
    report.markdown = render_markdown(snapshot, m)
    save_report(report, out_dir)
    return report
