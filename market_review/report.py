# -*- coding: utf-8 -*-
"""报告渲染：七节结构化复盘报告（Markdown）。"""
from .models import Report, Snapshot, Metrics


def _pct(v) -> str:
    if v is None:
        return "—"
    return f"{v:+.2f}%"


def render_markdown(snapshot: Snapshot, metrics: Metrics) -> str:
    s, m = snapshot, metrics
    buf: list = []

    def ap(x: str = ""):
        buf.append(x)

    ap(f"# 鳄鱼派流 · 盘后复盘（{s.date}）")
    ap("")

    # ---------- 0. 结论卡 ----------
    ap("## 0. 结论卡")
    ap("")
    ap("| 情绪分 | 环境评级 | 仓位上限 | 风格 | 指数共振 | 最高板 |")
    ap("|---|---|---|---|---|---|")
    ap(f"| **{m.sentiment_score:.0f}/100** | {m.rating} | {m.position_cap} "
       f"| {m.style} | {m.resonance} | {m.max_boards}板 |")
    ap("")
    ap(f"**一句话**：{m.action}。{m.resonance_detail}")
    ap("")

    # ---------- 1. 市场温度 ----------
    ap("## 1. 市场温度")
    ap("")
    b = s.breadth
    if b:
        ap("| 指标 | 读数 |")
        ap("|---|---|")
        ap(f"| 全A成交额 | {b.amount_yi/1e4:.2f}万亿 |")
        ap(f"| 涨跌家数 | 涨{b.up} / 跌{b.down} / 平{b.flat}（共{b.total}只） |")
        ap(f"| 涨跌比 | {f'{b.ratio:.2f}:1' if b.ratio is not None else '跌0（N/A）'} |")
        ap(f"| 涨停 / 跌停 | {b.limit_up} / {b.limit_down} |")
        ap(f"| 涨跌5%+ | {b.up5} / {b.down5} |")
    else:
        ap("> ⚠️ 数据缺失：全市场宽度（新浪接口失败）")
    ap("")

    # ---------- 2. 指数与风格 ----------
    ap("## 2. 指数与风格")
    ap("")
    if s.indices:
        ap("| 指数 | 收盘 | 涨跌幅 | 成交额(亿) |")
        ap("|---|---|---|---|")
        for i in s.indices:
            ap(f"| {i.name} | {i.price:,.2f} | {_pct(i.pct)} | {i.amount_yi:,.0f} |")
        ap("")
        ap(f"- 指数共振：**{m.resonance}**（{m.resonance_detail}）")
        ap(f"- 风格判定：{m.style}")
        for sym, pos in m.ma20_pos.items():
            name = next((i.name for i in s.indices if i.code == sym), sym)
            ap(f"- {name} MA20位置：{pos}")
    else:
        ap("> ⚠️ 数据缺失：指数快照")
    ap("")

    # ---------- 3. 市场宽度 ----------
    ap("## 3. 市场宽度（鳄鱼派环境层）")
    ap("")
    if b:
        ratio_txt = f"{b.ratio:.2f}:1" if b.ratio is not None else "跌家数为0"
        verdict = ("普涨（赚钱效应好）" if b.ratio and b.ratio >= 3 else
                   "分化" if b.ratio and b.ratio >= 1 else "普跌（亏钱效应扩散）")
        ap(f"- 涨跌比 **{ratio_txt}** → {verdict}")
        ap(f"- 5%+上涨 {b.up5} 家 / 5%+下跌 {b.down5} 家")
        if b.ratio and b.ratio < 0.2:
            ap(f"- ⚠️ 涨跌比 {b.ratio:.2f}:1 低于 1:5，环境极寒，只记录不抄底，"
               "等比值修复回1:2以上再观察")
    else:
        ap("> ⚠️ 数据缺失：市场宽度")
    ap("")

    # ---------- 4. 板块结构 ----------
    ap("## 4. 板块结构")
    ap("")
    if m.top_industries:
        ap(f"- 涨停行业集中度 TOP3：{'、'.join(m.top_industries)}"
           + (f"（占比 {m.industry_concentration*100:.0f}%）"
              if m.industry_concentration is not None else ""))
        if m.industry_concentration is not None:
            if m.industry_concentration >= 0.5:
                ap("- 集中度>50%：主线聚焦，接力容错高")
            elif m.industry_concentration < 0.25:
                ap("- 集中度<25%：各自为战，接力容错低，快轮动特征")
    else:
        ap("- 涨停池行业数据缺失")
    if s.sectors:
        ap("")
        ap("行业板块涨跌幅榜（通达信TQ板块指数，前10 / 后5）：")
        ap("")
        ap("| 板块 | 涨跌幅 |")
        ap("|---|---|")
        for sec in s.sectors[:10]:
            ap(f"| {sec.name} | {_pct(sec.pct)} |")
        if len(s.sectors) > 15:
            ap("| … | … |")
            for sec in s.sectors[-5:]:
                ap(f"| {sec.name} | {_pct(sec.pct)} |")
    else:
        ap("")
        ap("> ⚠️ 数据缺失：行业板块涨跌幅榜")
    ap("")

    # ---------- 5. 涨停与连板梯队 ----------
    ap("## 5. 涨停与连板梯队")
    ap("")
    if s.limit_ups:
        ladder = m.ladder
        ap("| 连板数 | 家数 |")
        ap("|---|---|")
        for bnum in sorted(ladder, key=int):
            ap(f"| {bnum}板 | {ladder[bnum]} |")
        ap("")
        ap(f"- 涨停总数 **{len(s.limit_ups)}** 家，最高板 **{m.max_boards}**")
        if m.first_board_ratio is not None:
            ap(f"- 首板占比 {m.first_board_ratio*100:.0f}%"
               + ("（>85%：无接力，高度触天花板）" if m.first_board_ratio > 0.85 else ""))
        if m.zhaban_ratio is not None:
            ap(f"- 炸板率 {m.zhaban_ratio:.0f}%（近似口径：涨停池中炸板次数>0的家数占比）")
        if m.prev_pool_avg_pct is not None:
            ap(f"- **打板收益率 {_pct(m.prev_pool_avg_pct)}**"
               f"（昨日涨停池{len(s.prev_limit_ups)}只今日平均表现）")
        ap("")
        ap("涨停池明细（前12只）：")
        ap("")
        ap("| 代码 | 名称 | 涨幅 | 连板 | 行业 | 首次封板 |")
        ap("|---|---|---|---|---|---|")
        for z in s.limit_ups[:12]:
            ap(f"| {z.code} | {z.name} | {_pct(z.pct)} | {z.boards} | {z.industry} "
               f"| {z.first_seal_time} |")
    else:
        ap("> ⚠️ 数据缺失：涨停池（akshare接口失败）")
    ap("")

    # ---------- 6. 鳄鱼派信号表 ----------
    ap("## 6. 鳄鱼派信号表")
    ap("")
    ap("| 信号 | 读数 | 阈值 | 达标 | 备注 |")
    ap("|---|---|---|---|---|")
    for sig in m.signals:
        mark = "—" if sig.passed is None else ("✅" if sig.passed else "❌")
        ap(f"| {sig.name} | {sig.value} | {sig.threshold} | {mark} | {sig.note} |")
    ap("")

    # ---------- 7. 结论与预案 ----------
    ap("## 7. 结论与预案")
    ap("")
    ap("### 评分卡明细")
    ap("")
    ap("| 维度 | 得分 | 满分 | 说明 |")
    ap("|---|---|---|---|")
    for it in m.score_items:
        ap(f"| {it.name} | {it.got} | {it.max} | {it.note} |")
    ap(f"| **合计** | **{m.sentiment_score:.0f}** | 100 | {m.rating}·仓位上限{m.position_cap} |")
    ap("")
    ap("### IF-THEN 预案（条件式，非预测）")
    ap("")
    for p in m.plan:
        ap(f"- {p}")
    ap("")

    # ---------- 数据源与降级说明 ----------
    if s.sources or s.degraded:
        ap("### 数据源（本机）")
        ap("")
        for k, v in s.sources.items():
            ap(f"- {k}: {v}")
        for d in s.degraded:
            ap(f"- ⚠️ {d}")
        ap("")

    return "\n".join(buf)
