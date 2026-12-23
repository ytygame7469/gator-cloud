# 鳄鱼派纯云端版（gator-cloud）

与本地通达信版（gator-v2-private，TQ 主源）并行：本仓零 TQ 依赖，
行情走东方财富 push2/push2ex 实时源，资讯与 AI 判断走 DA infosource.json。

## 启动
```bash
python3 -m gator_cloud.server --port 8645
```
页面：`/` 盘面（六指数/涨跌家数沪深北三市含ST/涨跌停池/DA判断）、
`/auction` 竞价留痕（工作日 09:15–09:25 自动抓帧）、`/position` 持仓跟踪、
`/pick` 机会池、`/account` 模拟账户（A/B/C 三账户，纪律硬拦截）。

## 红线
- 持仓明细只走私有配置（`GATOR_PRIVATE_POS` 或 `~/.gator_private/`），不入仓、不回显股数成本。
- 密钥只走环境变量/私有配置，仓库只留 `watch_config.example.json` 模板。
- 模拟账户不接真实下单；决策只在 7 时点，午休/盘后禁成交，C 仓封顶 50%，A 非增仓日禁开仓。
- 每条数据带 source/as_of/scope；盘前现价缺失时以昨收标注 `preopen_last_close`，不冒充实时价。

## 与本地版差异
东财源无 TQ 的 3 秒全场 TICK 与五档深度，竞价真假单深度判断降级为量价留痕；
其余四块（竞价留痕/持仓跟踪/机会池/模拟账户）功能保留。
