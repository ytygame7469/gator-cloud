# 鳄鱼派纯云端版（gator-cloud）

与本地通达信版（gator-v2-private，TQ 主源）并行：本仓零 TQ 依赖，
行情走东方财富 push2/push2ex 实时源，资讯与 AI 判断走 DA infosource.json。

## 启动
```bash
python3 -m gator_cloud.server --port 8645
```
页面：`/` 盘面（六指数/涨跌家数沪深北三市含ST/涨跌停池/DA判断）、
`/snapshot` 实时快照页（读 `gator_snapshot.json`，每 60 秒自动重拉；显示快照
generated_at 与年龄，超过 6 分钟红色警告「快照已过期」，分段错误只影响对应卡片）、
`/auction` 竞价留痕（工作日 09:15–09:25 自动抓帧）、`/position` 持仓跟踪、
`/pick` 机会池、`/account` 模拟账户（A/B/C 三账户，纪律硬拦截）。

## 涨跌家数容错
- 东财 push2 clist 分页逐页重试 + 指数退避 + 降频（2 并发）；只认完整结果。
- 成功结果原子写入 `gator_cloud/data/breadth_cache.json`（`gator_cloud/data/` 已进 `.gitignore`）。
- 东财断连 → 新浪 `hs_a` 全市场翻页兜底（完整性闸门：翻到自然末页且家数达到预期）。
- 双源均断 → 返回上一份好数据，标注 `stale=true` 并保留原始 `as_of`；页面明示
  「家数数据截至 HH:MM，源断连用缓存」，不空白、不拿旧数冒充实时、不编数。

## 关注票（只读私有配置）
- 来源：环境变量 `GATOR_PRIVATE_WATCH` 指向的 JSON，或 `~/.gator_private/watchlist.json`
  （JSON 数组或 `{"watchlist":[...]}`）；未配置时返回空并标注 `no_private_config`。
- 公开仓/公开页面不写死示例代码，不出现真实持仓、股数、成本。

## 红线
- 持仓明细只走私有配置（`GATOR_PRIVATE_POS` 或 `~/.gator_private/`），不入仓、不回显股数成本。
- 密钥只走环境变量/私有配置，仓库只留 `watch_config.example.json` 模板。
- 模拟账户不接真实下单；决策只在 7 时点，午休/盘后禁成交，C 仓封顶 50%，A 非增仓日禁开仓。
- 每条数据带 source/as_of/scope；盘前现价缺失时以昨收标注 `preopen_last_close`，不冒充实时价。

## 与本地版差异
东财源无 TQ 的 3 秒全场 TICK 与五档深度，竞价真假单深度判断降级为量价留痕；
其余四块（竞价留痕/持仓跟踪/机会池/模拟账户）功能保留。
