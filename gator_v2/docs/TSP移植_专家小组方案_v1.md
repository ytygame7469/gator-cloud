# TSP 移植评估 · 专家小组方案 v1

> 议题：把 tickflow-stock-panel（TSP）的优秀内容移植进 gator_v2。
> 前置：已通读 TSP 前后端源码（非 README），gator_v2 现状 = 13 页零构建原生 HTML/JS 共 5290 行 + 13 个 node 渲染测试（零回归基线）+ 单 Python 服务。
> 结论先行：**移植，但不重写。** 采用「零构建 + 两库三件套 + 分三阶段」路线。

---

## 一、TSP 里真正优秀的（源码级确认）

| # | 亮点 | TSP 实现 | 移植成本 |
|---|---|---|---|
| 1 | **全功能 K 线** | EChartsCandlestick.tsx（1333 行）：主图+副图（成交量/MACD/RSI/KDJ）动态拼 grid、axisPointer 全联动十字线、连板/买卖标记 markPoint、缩放超 60 根自动降级 markPoint、缩放位置记忆 | **低**——`buildOption()`+`SUB_CHARTS` 约 700 行是**纯 JS**，不碰 React，可直接抽成 .js |
| 2 | **分时图** | EChartsIntraday.tsx：241 槽位固定 x 轴、均价线（累计额/累计量）、涨跌停价带（prevClose×(1±rate) 四舍五入到分）、右轴涨跌幅% | **低**——`lib/intraday-chart.ts` 全文 63 行纯函数 + buildOption 可原样抽 |
| 3 | **多日分时** | EChartsMultiDayIntraday.tsx：每日独立 series+null 断点、日界 markLine、按当日涨跌配色 | 低 |
| 4 | **暗色主题** | `html.dark` class + CSS 变量 + 预渲染内联脚本防 FOUC + 图表用调色板对象（`applyOptions` 即时切换不重建） | **低**——CSS 变量方案与原生 JS 天然契合 |
| 5 | **反馈三件套** | EmptyState（无数据）/ ErrorState（加载失败，**语义与空态分开**，防错误伪装成空态）/ AlertToast（模块级单例队列、批量合并提示音、maxVisible 丢旧） | 低（各 20-100 行，模式与框架无关） |
| 6 | **列自定义** | ColumnConfig schema（visible/pinned/align）+ localStorage 持久化 + 保存为默认方案/恢复快照 | 中（拖拽部分需换原生 drag） |
| 7 | **网格布局数据模型** | dashboard/layout.ts：`{items:[{i,x,y,w,h}]}` 12 列格 + `normalizeLayout()`（越界钳制/未知组件剔除/URL 消毒）+ `compactLayout()`（碰撞只下沉不上浮） | **低**——两函数约 80 行纯 JS，是拖拽网格最有价值的部分；RGL 本身不搬 |
| 8 | **能力路由矩阵** | capabilities.py：7 能力各自独立路由、`usable = 生效源 ∈ candidates`、`capability_gate()` 统一门禁日志；normalizer 归一列名/单位 | 低（约 300 行纯 Python，直接可搬） |
| 9 | **交易所舍入** | `_math_half_up`：(x×10^n+0.5).floor()/10^n，规避 Python 银行家舍入坑 | **低**——3 行，任何项目都该抄 |
| 10 | **窄表+按需算列** | enriched 只存 14 列窄表，68 列指标运行时按依赖闭包计算；`ENRICHED_COLUMNS`「列名→中文说明」单一权威目录 | 中（思想可搬，Polars 不搬） |

**不搬的**：react-grid-layout / @dnd-kit（React 绑定）、Polars 流水线、策略引擎与回测（我们 m35/m34 的回测口径经过未来函数自检等血泪校准，不可被替代）、MCP server（等 AI 接口需求出现再按其「薄桥+网关鉴权」模式做）。

---

## 二、专家小组意见与分歧裁决

### 六人小组

**游资盘手（鳄鱼派方法论代表）**：盯盘场景 K 线的三件事——①龙头分时（主力攻击时段在分时上看得见，上午三层资金流分析已验证需求）；②连板高度标记（markPoint above 模式正好）；③复盘要能回看「信号日当时」的 K 线（我们 pick/m32 台账有历史信号，配上 K 线回看是闭环）。**支持 P1 全部。**

**前端工程**：最大的坑是「ECharts 从哪来」。盯盘机必须**本地化** `static/vendor/echarts.min.js`（~1MB），禁 CDN——盘中最怕一个外网抖动把整页拖死。lightweight-charts 建议不引（一库通吃，减依赖）。K 线测试按我们 node 模拟 DOM 惯例：`buildOption` 是纯函数，**直接测 option 输出结构**（这正是 TSP 设计给我们的红利）。坚持零构建——13 页 5290 行 + 3000 渲染断言是两个月攒下的资产，React 重写是 2-4 周工程且无对应收益。

**数据工程**：TSP 的能力路由矩阵是我们「能本地 TQ 拿的一律 TQ 优先」铁律的结构化版本。建议 P3 落地时把我们的多源（TQ 测试版/TQ 正式版/新浪/东财网页/掘金 gm）注册成 candidates，每能力独立路由 + `usable` 自证字段**露出界面**——这与 v5.5 交叉验证铁律（对账腿必须自证并露出）天然同构。`_math_half_up` 立刻进 `board.py`（我们到处在算涨跌停价，银行家舍入的坑迟早踩）。

**量化研究**：指标计算**留在后端**（我们已是此模式，TSP 也是）。前端零指标计算是纪律不是省事——前端算 MA 会产生「页面上的数」与「payload 里的数」两个真相源，违背证据表从 payload 取的铁律。窄表+运行时算列的思路值得 gator.db 借鉴，但不动现有 store.q()。

**风控/稳定**：三个风险要写进验收：①ECharts 本地化后断网可跑；②图表初始化失败必须走 ErrorState 而不是白屏（TSP 语义分离的红利）；③vendor 库锁定版本（echarts 5.5.x），升级要跑全量渲染测试。

**用户代表**：诉求是「K 线能看到 + 版面好看」。版面升级先做**统一页头 + 卡片化 + 暗色主题**（低风险高感知），可拖拽网格放 P2——先让大家觉得好看了、顺手了，再给自由度。

### 四大分歧与裁决

| 分歧 | 选项 | 裁决 | 理由 |
|---|---|---|---|
| 1. 前端路线 | A. React+Vite 重写 / B. 零构建+引库 | **B** | 资产保护 + 图表库本就无框架依赖；重写无收益 |
| 2. K 线主力库 | A. lightweight-charts / B. ECharts | **B（一库通吃）** | 副图灵活性/连板标记/分时/热力全支持；lightweight-charts 只有简版蜡烛 |
| 3. 移植范围 | A. 只视觉 / B. 连架构 / C. 全搬 | **分三阶段，C 不搬** | 回测/策略引擎口径是我们血泪校准的，不可替代；能力路由是唯一值得搬的架构件 |
| 4. 指标算在哪层 | A. 前端 / B. 后端 | **B** | 单一真相源铁律 |

---

## 三、分阶段落地清单

### P1 · 视觉层（本次就做，全部低风险）
- **P1a `/review` 个股 K 线**：ECharts 蜡烛+成交量副图+MA；数据用现成 TQ 日K；信号台账的历史买点画成 markPoint（买卖箭头）→ 复盘闭环
- **P1b `/mainline` 龙头分时小图**：`intraday-chart.ts` 纯函数直接抽；均价线+涨跌停带
- **P1c 全站三件套 + 主题**：EmptyState/ErrorState/AlertToast 原生化；`html.dark` CSS 变量双主题；`_math_half_up` 进 board.py
- 验收：vendor 本地化、断网可开、渲染测试新增 option 断言、13 页零回归

### P2 · 交互层（P1 稳定后）
- 列自定义 schema + localStorage（track/hero/daban 三页先行，原生 drag）
- 卡片网格 normalize/compact 算法 + 手写拖拽（daban/index 先行）
- PageHeader 统一页头全站铺开

### P3 · 架构层（独立排期）
- 能力路由矩阵：五源注册（TQ测试/正式/新浪/东财网页/掘金），`usable` 自证 + 界面健康徽标
- gator.db 窄表化评估（另立方案，不与本次混做）

### 不做
- React 化、Polars、策略/回测引擎替换、MCP（留模式参考）

---

## 四、失效边界（什么时候这个方案要推翻）

1. ECharts 本地文件加载后图表在盯盘机上出现 >100ms 级卡顿（低端核显）→ 降级 lightweight-charts 简版；
2. 渲染测试无法覆盖 buildOption 断言（node 环境 ECharts 初始化炸）→ 改测数据预处理层，视觉走人工截图基线；
3. P1a 信号 markPoint 数量过多导致图不可读（台账 >20 个信号/票）→ 只画最近 N 段持仓的信号。
