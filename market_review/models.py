# -*- coding: utf-8 -*-
"""数据模型：Snapshot（采集层）→ Metrics（计算层）→ Report（产物）。
每个数据项都可能缺失（None/空列表），缺失不等于错误，
degraded 列表记录缺了什么、为什么，一路带到报告里给人看。"""
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional


@dataclass
class IndexQuote:
    code: str
    name: str
    price: float
    pct: float            # 涨跌幅 %
    amount_yi: float      # 成交额（亿）
    ts: str


@dataclass
class Breadth:
    total: int = 0        # 有效统计家数（剔除新股）
    up: int = 0
    down: int = 0
    flat: int = 0
    limit_up: int = 0
    limit_down: int = 0
    up5: int = 0          # 涨幅>5%
    down5: int = 0        # 跌幅>5%
    amount_yi: float = 0.0  # 全A成交额（亿，个股累加口径）

    @property
    def ratio(self) -> Optional[float]:
        """涨跌家数比（跌为0时约定返回None，避免除零）"""
        if self.down == 0:
            return None
        return self.up / self.down


@dataclass
class LimitUpItem:
    code: str
    name: str
    pct: float
    boards: int           # 连板数
    industry: str = ""
    first_seal_time: str = ""   # 首次封板时间
    zhaban_times: int = 0       # 炸板次数
    seal_funds_yi: float = 0.0  # 封板资金（亿）


@dataclass
class PrevLimitUpItem:
    """昨日涨停池（用于打板收益率）"""
    code: str
    name: str
    today_pct: float
    boards_yesterday: int = 0


@dataclass
class SectorItem:
    name: str
    pct: float
    net_inflow_yi: float = 0.0   # 主力净流入（亿）


@dataclass
class KlinePoint:
    day: str
    close: float


@dataclass
class Snapshot:
    date: str
    fetched_at: str
    indices: List[IndexQuote] = field(default_factory=list)
    breadth: Optional[Breadth] = None
    limit_ups: List[LimitUpItem] = field(default_factory=list)
    prev_limit_ups: List[PrevLimitUpItem] = field(default_factory=list)
    sectors: List[SectorItem] = field(default_factory=list)
    klines: Dict[str, List[KlinePoint]] = field(default_factory=dict)
    sources: Dict[str, str] = field(default_factory=dict)
    degraded: List[str] = field(default_factory=list)
    suspicious_non_trading: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ScoreItem:
    name: str
    got: float
    max: float
    note: str


@dataclass
class SignalRow:
    name: str
    value: str
    threshold: str
    passed: Optional[bool]   # None = 数据缺失无法判定
    note: str = ""


@dataclass
class Metrics:
    date: str
    resonance: str = "无数据"
    resonance_detail: str = ""
    style: str = "无数据"
    ma20_pos: Dict[str, str] = field(default_factory=dict)
    breadth_ratio: Optional[float] = None
    max_boards: int = 0
    ladder: Dict[str, int] = field(default_factory=dict)
    first_board_ratio: Optional[float] = None
    zhaban_ratio: Optional[float] = None
    prev_pool_avg_pct: Optional[float] = None
    top_industries: List[str] = field(default_factory=list)
    industry_concentration: Optional[float] = None
    sentiment_score: float = 0.0
    score_items: List[ScoreItem] = field(default_factory=list)
    rating: str = ""
    position_cap: str = ""
    action: str = ""
    signals: List[SignalRow] = field(default_factory=list)
    plan: List[str] = field(default_factory=list)
    degraded: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Report:
    date: str
    generated_at: str
    snapshot: Snapshot
    metrics: Metrics
    markdown: str = ""
    version: int = 1
