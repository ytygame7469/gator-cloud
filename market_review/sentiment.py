# -*- coding: utf-8 -*-
"""情绪评分卡 + 评级映射 + IF-THEN 预案生成。
原则：输出条件式预案，不输出方向预测（预案≠预测），每条预案挂次日可验证触发点。"""
from typing import Dict, List, Optional

from . import config
from .models import Breadth, IndexQuote, ScoreItem, SignalRow


def score_card(breadth: Optional[Breadth], lad: Dict,
               prev_pool_avg: Optional[float], resonance: Dict,
               indices: List[IndexQuote]) -> Dict:
    """8维度评分，满分100。数据缺失的维度按0分计并在 note 里说明。"""
    items: List[ScoreItem] = []

    def add(name: str, got: float, note: str):
        mx = config.SCORE_CARD[name]["max"]
        items.append(ScoreItem(name=name, got=round(got, 1), max=mx, note=note))

    # 1) 涨停规模 15
    c = config.SCORE_CARD["涨停规模"]
    if breadth and breadth.limit_up:
        if breadth.limit_up >= c["full"]:
            add("涨停规模", c["max"], f"涨停{breadth.limit_up}家（≥{c['full']}进攻线）")
        elif breadth.limit_up >= c["half"]:
            add("涨停规模", c["max"] * 0.5, f"涨停{breadth.limit_up}家（{c['half']}-{c['full']-1}震荡区）")
        elif breadth.limit_up >= c["zero"]:
            add("涨停规模", c["max"] * 0.2, f"涨停{breadth.limit_up}家（偏冷）")
        else:
            add("涨停规模", 0, f"涨停{breadth.limit_up}家（<{c['zero']}冰点）")
    else:
        add("涨停规模", 0, "涨停数据缺失，按0分")

    # 2) 连板梯队 10
    c = config.SCORE_CARD["连板梯队"]
    mb = lad.get("max_boards", 0)
    high = sum(n for b, n in lad.get("ladder", {}).items() if b >= 3)
    if mb >= c["full_boards"] and high >= c["full_count"]:
        add("连板梯队", c["max"], f"最高{mb}板，3板以上{high}家（梯队完整）")
    elif mb >= c["half_boards"]:
        add("连板梯队", c["max"] * 0.5, f"最高{mb}板，3板以上{high}家")
    else:
        add("连板梯队", 0, f"最高{mb}板（高度不足）")

    # 3) 封板质量 10（炸板率反向）
    c = config.SCORE_CARD["封板质量"]
    zr = lad.get("zhaban_ratio")
    if zr is None:
        add("封板质量", 0, "炸板数据缺失，按0分")
    elif zr < c["full_zhaban"]:
        add("封板质量", c["max"], f"炸板率{zr:.0f}%（<{c['full_zhaban']:.0f}%健康）")
    elif zr < c["zero_zhaban"]:
        add("封板质量", c["max"] * 0.4, f"炸板率{zr:.0f}%（警戒）")
    else:
        add("封板质量", 0, f"炸板率{zr:.0f}%（>{c['zero_zhaban']:.0f}%退潮）")

    # 4) 接力溢价 10
    c = config.SCORE_CARD["接力溢价"]
    if prev_pool_avg is None:
        add("接力溢价", 0, "昨日涨停池数据缺失，按0分")
    elif prev_pool_avg > c["full_pct"]:
        add("接力溢价", c["max"], f"打板收益率{prev_pool_avg:+.2f}%（接力强）")
    elif prev_pool_avg > c["zero_pct"]:
        add("接力溢价", c["max"] * 0.5, f"打板收益率{prev_pool_avg:+.2f}%")
    else:
        add("接力溢价", 0, f"打板收益率{prev_pool_avg:+.2f}%（接力亏损）")

    # 5) 市场宽度 15
    c = config.SCORE_CARD["市场宽度"]
    if breadth:
        ratio = breadth.ratio if breadth.ratio is not None else 999.0
        if ratio >= c["full_ratio"]:
            add("市场宽度", c["max"],
                f"涨跌比{ratio:.2f}:1，5%+涨{breadth.up5}家（普涨）")
        elif ratio >= 1.0:
            add("市场宽度", c["max"] * 0.5, f"涨跌比{ratio:.2f}:1（分化）")
        else:
            add("市场宽度", 0, f"涨跌比{ratio:.2f}:1（普跌）")
    else:
        add("市场宽度", 0, "宽度数据缺失，按0分")

    # 6) 指数与权重 15
    by_code = {i.code: i for i in indices}
    big, small = by_code.get("sh000300"), by_code.get("sh000852")
    c = config.SCORE_CARD["指数与权重"]
    if big and small:
        if big.pct > 0 and small.pct > 0:
            add("指数与权重", c["max"], f"300 {big.pct:+.2f}% / 1000 {small.pct:+.2f}%（双多）")
        elif big.pct < 0 and small.pct < 0:
            add("指数与权重", 0, f"300 {big.pct:+.2f}% / 1000 {small.pct:+.2f}%（双空）")
        else:
            add("指数与权重", c["max"] * 0.5, f"300 {big.pct:+.2f}% / 1000 {small.pct:+.2f}%（分歧）")
    else:
        add("指数与权重", 0, "指数快照缺失，按0分")

    # 7) 量能环境 15
    c = config.SCORE_CARD["量能环境"]
    lo, hi = c["comfort"]
    amount = breadth.amount_yi if breadth else None
    if not amount:
        add("量能环境", 0, "成交额数据缺失，按0分")
    elif lo <= amount <= hi:
        add("量能环境", c["max"], f"全A成交{amount/1e4:.2f}万亿（舒适区）")
    elif amount < c["low"]:
        add("量能环境", 0, f"全A成交{amount/1e4:.2f}万亿（<{c['low']/1e4:.1f}万亿地量）")
    elif amount > c["crowd"]:
        add("量能环境", c["max"] * 0.3,
            f"全A成交{amount/1e4:.2f}万亿（>{c['crowd']/1e4:.0f}万亿拥挤）")
    else:
        add("量能环境", c["max"] * 0.6, f"全A成交{amount/1e4:.2f}万亿")

    # 8) 亏钱效应 10
    c = config.SCORE_CARD["亏钱效应"]
    if breadth:
        if breadth.limit_down <= c["full_limitdown"]:
            add("亏钱效应", c["max"], f"跌停{breadth.limit_down}家（可控）")
        elif breadth.limit_down <= c["zero_limitdown"]:
            add("亏钱效应", c["max"] * 0.4, f"跌停{breadth.limit_down}家（扩散）")
        else:
            add("亏钱效应", 0, f"跌停{breadth.limit_down}家（>{c['zero_limitdown']}扩散严重）")
    else:
        add("亏钱效应", 0, "跌停数据缺失，按0分")

    total = sum(i.got for i in items)
    return {"total": total, "items": items}


def rating_of(total: float):
    for floor, level, cap, action in config.RATINGS:
        if total >= floor:
            return level, cap, action
    return "防守", "0-1成", "只记录不动手"


def build_signals(breadth: Optional[Breadth], lad: Dict,
                  prev_avg: Optional[float], resonance: Dict,
                  amount_yi: float, style: Dict) -> List[SignalRow]:
    """鳄鱼派信号表：原版6信号 + 流派5信号，逐项 读数|阈值|达标"""
    rows = []
    lu = breadth.limit_up if breadth else None
    rows.append(SignalRow("涨停家数（原版）",
                          f"{lu}家" if lu is not None else "缺失",
                          "牛市>80 / 震荡>60",
                          None if lu is None else lu >= 60,
                          "短线资金总量温度"))
    rows.append(SignalRow("创新高家数（原版）", "不可得", "300/2000双轨",
                          None, "免费源无稳定数据，以涨跌比近似替代"))
    rows.append(SignalRow("基差（原版）", "不可得", "贴水收窄=改善",
                          None, "需股指期货数据，TQ盘后SC字段可试"))
    ratio = breadth.ratio if breadth else None
    rows.append(SignalRow("主动买盘（原版）",
                          f"近似{ratio:.2f}:1" if ratio is not None else "缺失",
                          ">+2%买方积极", None, "逐笔数据不可得，以涨跌比近似"))
    rows.append(SignalRow("涨跌趋势比（原版）",
                          f"{breadth.up}:{breadth.down}" if breadth else "缺失",
                          ">1:5普涨",
                          None if not breadth else (breadth.up / breadth.down > 0.2),
                          "以当日涨跌家数近似（MA20口径需全A历史K线）"))
    rows.append(SignalRow("成交额（原版）",
                          f"{amount_yi/1e4:.2f}万亿" if amount_yi else "缺失",
                          "1.8万亿温热 / >3万亿拥挤", None, "全A个股成交额累加口径"))
    rows.append(SignalRow("指数共振（流派）", resonance.get("verdict", "无数据"),
                          "同涨且max>2%", None if resonance.get("verdict") == "无数据"
                          else resonance.get("verdict") == "多头共振",
                          resonance.get("detail", "")))
    rows.append(SignalRow("权重涨跌比（流派）",
                          f"{ratio:.2f}:1" if ratio is not None else "缺失",
                          "≥3:1达标",
                          None if ratio is None else ratio >= 3.0,
                          "以全市场涨跌比近似（300成分口径需成分股清单）"))
    rows.append(SignalRow("赚钱效应（流派）",
                          f"涨{breadth.up}/跌{breadth.down}" if breadth else "缺失",
                          "涨跌比3:1",
                          None if not breadth else (breadth.ratio or 0) >= 3,
                          "同权重涨跌比"))
    rows.append(SignalRow("打板收益率（流派）",
                          f"{prev_avg:+.2f}%" if prev_avg is not None else "缺失",
                          ">+2%接力强",
                          None if prev_avg is None else prev_avg > 2,
                          "接力资金赚不赚钱"))
    rows.append(SignalRow("证券助攻（流派）",
                          "见板块榜" if True else "缺失",
                          "涨幅≥2%或板块涨停", None,
                          "TQ板块榜已接入，看券商板块表现"))
    return rows


def if_then_plan(total: float, breadth: Optional[Breadth],
                 lad: Dict, prev_avg: Optional[float],
                 resonance: Dict, style: Dict) -> List[str]:
    """条件式预案：IF 条件 THEN 动作。附次日可验证触发点。"""
    plans: List[str] = []
    lu = breadth.limit_up if breadth else 0
    ld = breadth.limit_down if breadth else 0
    zr = lad.get("zhaban_ratio")
    mb = lad.get("max_boards", 0)

    # 能不能出手
    if total >= 60 and lu >= 60 and (zr is None or zr < 35):
        plans.append("IF 情绪分≥60 且 涨停≥60 且 炸板率<35% → G0环境门通过，可出手试错")
    if lu < 40 or mb <= 2:
        plans.append("IF 涨停<40 或 最高板≤2 → 冰点模式：只记录不动手，等亏钱效应收窄")
    if zr is not None and zr > 45:
        plans.append(f"IF 炸板率{zr:.0f}%>45% → 禁接力，只处理持仓不新开仓")
    if prev_avg is not None and prev_avg < -1:
        plans.append(f"IF 打板收益率{prev_avg:+.2f}%<−1% → 连板生态破裂，涨停数尚可也是假温度")
    if resonance.get("verdict") == "空头共振" and ld > 20:
        plans.append("IF 指数空头共振 且 跌停>20 → 拥挤派发警报，总仓位降一档")

    # 做什么方向
    sv = style.get("verdict", "无数据")
    if sv == "机构市":
        plans.append("IF 机构市（300强于1000）→ 选股池偏大市值赛道，跟随权重共振")
    elif sv == "游资市":
        plans.append("IF 游资市（1000强于300）→ 选股池偏小市值题材，打板/半路可参与")

    # 什么节奏
    if prev_avg is not None and prev_avg > 2:
        plans.append("IF 打板收益率>+2% → 进攻节奏，主线龙头可参与")
    elif prev_avg is not None and 0 <= prev_avg <= 2:
        plans.append("IF 打板收益率0~+2% → 低吸节奏，只在回踩5日线时下手")
    elif prev_avg is not None:
        plans.append("IF 打板收益率<0 → 收缩节奏，只卖不买")

    # 次日观察清单（可验证触发点）
    triggers = [
        "开盘30分钟涨停≥15家（资金进攻意愿）",
        "昨日涨停池竞价平均溢价>1%（接力情绪）",
        f"指数{resonance.get('verdict', '')}是否延续（开盘半小时定调）",
    ]
    plans.append("【次日观察清单】" + "；".join(triggers))
    return plans
