# A股个股数据（stock-predictor）

为 Agent 提供 A 股个股的**完整原始数据**：日K与技术指标、筹码类指标与筹码分布、盘中实时走势、
主力资金流、涨停池情绪、大盘环境、两融余额、北向资金、解禁信息与个股新闻。

> **本插件不做预测。** 它只负责抓数据、算客观指标（MA/MACD/RSI/BOLL/ATR/量比/换手、
> CYC/CYS/CYF/CYR/CYD/CYDD/CYMR/CYQK/CYQKR），不输出方向、不输出涨跌幅区间、不输出置信度。
> 所有分析结论由 Agent（大模型）基于这些数据自行给出。

> ⚠️ 股市有风险，入市需谨慎，据此操作盈亏自负。

## 特性

- **纯数据层**：`plugin/api.py` 只做数据获取与指标计算，零判断逻辑，结论完全由 Agent 生成
- **一次拿全**：`get_snapshot` 一次返回九大数据块（行情/指标/筹码/盘中/资金/大盘/情绪/新闻/两融/解禁）
- **筹码类指标（CY\* 家族）**：CYC 成本均线（5/13/34/∞）、CYS13 短线盈亏、CYR 市场强弱、
  CYF 市场能量、CYD/CYDD 承接、CYMR 筹码承接率、CYQK/CYQKR 博弈K线与趋势，以及东财源筹码分布 CYQ
- **盘中/非盘中分离**：交易时段自动补充实时走势（现价/VWAP/日内位置/盘中量比/30分钟动量/振幅），
  非交易时段直接跳过网络请求；返回 `session_state` 让 Agent 判断分析口径
- **数据可信度透明**：`data_quality` 逐项标注每个数据源 `ok` / `none` / `error`，Agent 需如实告知缺失
- **多源降级**：东财主源 + 新浪/腾讯备用源，接口限流自动降级；内置缓存与重试
- **侧边栏数据面板**：K线图、盘中快照、技术指标、筹码分布、资金流、新闻可视化，一键"让 Agent 分析"

## 安装

```bash
jarvis --install-plugin <repo 或本地路径>
```

依赖：`akshare`（数据源）、`pandas`、`numpy`。

## 使用

对话中直接说：

```
分析一下 600519
600519 明天怎么看
000858 的资金面怎么样
出一份自选股日报
```

或在侧边栏「A股数据」面板输入代码，点「🤖 让 Agent 分析这只股票」。

## 工具

| 工具 | 说明 |
|------|------|
| `stock_predict` | 完整数据快照：九大数据块结构化输出，供 Agent 做多维度分析 |
| `stock_analyze` | 单维度数据（tech/fund/sentiment/market/news，tech 含筹码类指标与筹码分布） |
| `stock_quote` | 轻量行情：价格/涨跌幅/均线位置/RSI |
| `stock_daily_report` | 批量数据摘要：关注列表一次拉取（不调 LLM，零成本） |

## 筹码类指标（CY\* 家族）

基于成本均线与获利盘（筹码分布）计算，随 `stock_predict` / `stock_analyze(tech)` / 侧边栏返回：

| 指标 | 含义 | 口径 |
|---|---|---|
| CYC5/13/34/∞ | 成本均线（量加权均价） | CYC(N)=近N日成交额之和/近N日成交量之和（东财源成交量按"手"已×100 转"股"） |
| CYS13 | 短线盈亏 | (收盘价-CYC13)/CYC13×100%，股价对成本均线的乖离 |
| CYR | 市场强弱 | CYC13 当日较昨日涨幅%，成本抬升快则强 |
| CYF | 市场能量（0-100 人气） | 获利盘比例与换手率加权平滑近似（**近似口径**） |
| CYD | 承接因子 | 获利盘比例/每股成交量 |
| CYDD | 动态承接 | 获利盘比例/换手率×100 |
| CYMR | 筹码承接率 | (今获利盘-昨获利盘)/(今换手-昨换手)×100 |
| CYQK | 博弈K线长度 | 获利盘比例差分×100（开盘获利盘用昨收近似） |
| CYQKR | 博弈趋势 | CYQK 的 5 日均值 |
| 获利盘比例 | 当前价下方筹码占比 | 来自东财筹码分布 CYQ（0~1，展示时×100） |

> ⚠️ 指南针/同花顺的 CYF/CYD/CYDD/CYMR/CYQK 精确公式未公开，本插件采用公开可复现的近似口径，
> 数值用于相对比较而非绝对判断。CYC/CYS/CYR 与筹码分布 CYQ 为公开公式/接口，口径可靠。
> 筹码分布本身无官方公开查询接口，行情软件筹码图=日K+换手率本地推演；本插件直接使用东财
> `stock_cyq_em` 返回的获利比例/成本区间/集中度。

## 三把锁（three_locks）

参考指南针软件「三把锁」多维共振思路，用公开可复现的客观指标做**规则化复刻**（非官方算法），
随 `stock_predict` / `stock_analyze(tech)` / 侧边栏返回 `three_locks` 块（趋势/资金/活跃度/筹码四锁）：

| 锁 | 开（locked） | 关（unlocked） | 中性（neutral） | 数据缺失（unknown） |
|---|---|---|---|---|
| 趋势锁 | 收盘站上 MA20 且 MA5>MA20>MA60（多头排列） | 收盘跌破 MA20 且 MA5<MA20<MA60（空头排列） | 均线缠绕，不构成多/空排列 | 均线数据缺失 |
| 资金锁 | 近 3 日主力净流入合计>0 且最近一日>0 | 近 3 日合计<0 且最近一日<0 | 合计与最近一日方向不一致 | 未取资金流时 |
| 活跃度锁 | 量比>1.2 且 换手相对 5 日均换手放大>1.2 倍 | 量比<0.8 或 换手相对萎缩<0.8 倍 | 量比落在 0.8~1.2 之间 | 量比数据缺失 |
| 筹码锁 | 获利盘比例>0.5 且 CYQK≥0（获利盘占优不流失） | 获利盘比例<0.3 且 CYQK≤0 | 获利盘处于 0.3~0.5 之间 | 无筹码数据时 |

- `resonance`：`all_locked`（四锁全亮）/ `all_unlocked`（四锁全灭）/ `partial`（部分共振）/ `insufficient`（数据不足）
- `locked_count`：已知为开锁的锁数（0~4）；`quality`：ok / partial / insufficient
- **`neutral` 与 `unknown` 的区别**：`neutral` 表示数据齐全但指标处于中间地带、不构成开或关；`unknown` 仅表示数据缺失。`neutral` 不影响 `quality`（仍可为 ok），`unknown` 才会拉低 `quality`。
- `overheat`：趋势锁开但 RSI14>80 或 乖离率(close-MA20)/MA20>15% 时为 true（提示买点过热风险，不改变锁状态）
- `fund_strength`：近 3 日主力净流入 / 近 3 日成交额占比（%），衡量资金锁力度而非仅方向
- 活跃度锁采用**相对换手口径**（换手/5日均换手），避免绝对换手阈值对大盘股系统性失灵。
- 资金流数据仅在 `sections` 含 `fund_flow` 时可用；缺失时资金锁置 unknown，不臆断。

> ⚠️ 指南针「三把锁」为付费私有指标，官方未公开源码；本块按公开资料（叩富网/360问答等）的
> "趋势+资金+活跃度"共振逻辑复刻并补充筹码维度与过热否决，存在**滞后性、震荡市假信号**等局限，
> 仅供参考，**不构成买卖指令**。

## 缠论（chan）

按缠论公开定义做**规则化复刻**（非官方算法），基于日K（≥20 根）纯内存计算，
随 `stock_predict` / `stock_analyze(tech)` / 侧边栏返回 `chan` 块：

| 字段 | 含义 |
|---|---|
| `fractals` | 顶/底分型列表（中间高点最高且低点最高 → 顶分型；反之底分型，严格不等） |
| `bi` | 笔列表：同类型分型合并取极端，相邻笔最小间隔 ≥4 根K线，顶底交替 |
| `segments` | 线段：同向笔连续 ≥3 笔构成 |
| `centers` | 中枢：连续 3 笔重叠区间 `[max(low), min(high)]`，`zd < zg` 有效，向后延伸合并；含 `zd`/`zg`/`bi_count` |
| `divergence` | 背驰：最后两笔同向笔创新高/新低且 MACD 柱面积比 < 0.8 → `type` 为 `top`/`bottom`，附 `ratio`/`prev_area`/`curr_area` |
| `trend` | 最后一笔方向：`up` / `down` |
| `quality` | `ok`（笔 ≥3）/ `partial`（笔 <3）/ `insufficient`（日K 不足 20 根或无法识别结构） |

- 常量：`_CHAN_MIN_BARS=20`、`_CHAN_BI_MIN_GAP=4`、`_CHAN_DIVERGENCE_RATIO=0.8`、`_CHAN_MAX_POINTS=30`。
- `data_quality["chan"]` 同步标注该块状态；数据不足时 `chan` 为 null 或 `quality=insufficient`，不臆造结构。

> ⚠️ 缠论本身是主观性较强的技术分析体系，本块为**规则化近似复刻**（分型/笔/中枢的严格定义、
> 线段划分、背驰判定均做了简化），存在滞后与误判，仅供参考，**不构成买卖指令**。

## 买入/卖出评级（rating）

把插件已有的三类评分（advice_signals / three_locks / chan）**聚合**为一个 0~100 的买入评分与对称的卖出评分，
随 `stock_predict` / `stock_analyze(tech)` / 侧边栏返回 `rating` 块：

- **advice 分量**（权重 0.45）：`advice_signals.direction_score`（-100~100）线性归一到 0~100；
  `signal_quality == "insufficient"` 时不参与。
- **locks 分量**（权重 0.30）：`(locked_count − unlocked_count) / 4` 映射到 0~100 再归一到 0~100；
  四锁全 unknown 时不参与。
- **chan 分量**（权重 0.25）：缠论结构折算 0~100（基准 0 分，归一后 = 50）：
  趋势方向 `up +15 / down −15`；收盘价在最近中枢上方 `+10` / 下方 `−10` / 中枢内 `0`；
  底背驰 `+10` / 顶背驰 `−10`；最后线段方向 `up +10 / down −10`；原始分裁剪到 −50~+50 后 `+50` 归一。
  `chan.quality == "insufficient"` 或无笔时不参与。
- 三分量按权重加权后**按可用权重重新归一**得 `buy_score`；`sell_score = 100 − buy_score`。
- 档位阈值：`≥70 strong_buy` / `≥55 buy` / `≥45 neutral` / `≥30 sell` / `<30 strong_sell`。
- `overheat=true`（三把锁判定趋势过热）时 `buy_rating` **降一档**（分数不变）。
- `divergence_veto`：仅**记录背驰方向**（`top` / `bottom` / `null`），**不再影响评级档位**。
  背驰只通过 chan 分量计一次分（底背驰 `+10` / 顶背驰 `−10`），避免同一信号被重复放大。
- `rating_quality`：三来源都可用 `ok`，缺任一 `partial`，都不可用 `insufficient`（此时分数为 null）。
- 返回字段：`buy_score` / `sell_score` / `buy_rating` / `sell_rating` / `overheat` / `divergence_veto` /
  `components{advice,locks,chan}` / `rating_quality`。

> ⚠️ 评级是**信号聚合的参考值**，不是投资建议，也不是买卖指令；`neutral` 表示多空信号相当，
> 不等于"观望建议"。`data_quality["rating"]` 同步标注该块状态。

## 侧边栏数据面板

`frontend/sidebar_view.js` 提供可视化面板：

- 搜索 + 自选股（localStorage 持久化，显示涨跌色）
- 盘中快照卡片（仅交易时段显示）：现价 / VWAP / 日内位置 / 盘中量比 / 30分钟动量 / 振幅
- 技术指标：MA5/10/20/60（带价格上下方配色）、MACD、RSI14、BOLL、ATR14、量比、换手
- 筹码类指标：CYC5/13/34/∞、CYS13、CYF、CYR、获利盘比例、CYD、CYDD、CYMR、CYQK、CYQKR
- 筹码分布 CYQ 卡片：获利比例、平均成本、90%/70%成本区间与集中度、近10日获利比例
- 日K线 SVG 自绘（蜡烛 + MA5/MA20 + 成交量）
- 三把锁卡片（趋势/资金/活跃度/筹码四锁 + 共振强弱 + 过热提示）
- 买入/卖出评级卡片（买入/卖出评分与档位、过热降档提示）
- 缠论结构卡片（笔/线段/中枢数量、趋势方向、背驰、最近中枢区间）
- 主力资金近 10 日、市场情绪（涨停家数/最高连板/行业分布）、大盘环境、相关新闻
- 数据可用性指示（✅ / ❌）
- 「🤖 让 Agent 分析这只股票」：把结构化数据摘要发给当前 Agent，结论在对话中给出

## 定时盘后复盘

在 Jarvis 中创建定时任务（如每交易日 17:30）：

- 动作：创建 Agent 或调用 `stock_daily_report` 工具
- 关注列表：通过 `symbols` 参数指定，或修改 `tools/stock_daily_report.py` 的 `DEFAULT_SYMBOLS`

## 目录结构

```
stock-predictor/
├── config.yaml            # 插件声明
├── README.md
├── rules/                 # Agent 分析框架说明（不含判断逻辑）
├── tools/                 # Agent 工具（4个）
├── frontend/              # 侧边栏数据面板
└── plugin/api.py          # 私有功能：数据接入 + 指标计算（纯数据层）
```

## 数据源

| 数据 | 主源 | 降级 |
|---|---|---|
| 日K线 | 东财 `stock_zh_a_hist` | 新浪 `stock_zh_a_daily` |
| 筹码分布 CYQ | 东财 `stock_cyq_em` | — |
| 盘中分时 | 新浪 `stock_zh_a_minute(period=1)` | 腾讯 `stock_zh_a_tick_tx_js` |
| 主力资金 | `stock_individual_fund_flow` | — |
| 大盘指数 | `stock_zh_index_daily` | — |
| 涨停池 | `stock_zt_pool_em` | — |
| 个股新闻 | `stock_news_em` | — |
| 北向资金 | `stock_hsgt_fund_flow_summary_em` | — |
| 两融余额 | `macro_china_market_margin_sh` | — |
| 限售解禁 | `stock_restricted_release_detail_em` | — |

**已知限制**：东财实时接口（`stock_zh_a_spot_em` / `stock_bid_ask_em`）当前不可用（限流/接口失效），
故盘中走势走新浪分时；同花顺全市场资金流 `stock_fund_flow_individual` 单次 60s+，不作为降级源。

## 开发

- 本地安装后即可在 `~/.jarvis/plugins/stock-predictor/` 修改，改完需重启 Jarvis 或重载插件生效。
- 缓存 TTL、重试次数等常量在 `plugin/api.py` 顶部常量区，可调。
- 分析口径（Agent 该怎么看这些数据）写在 `rules/stock_predict_rule.md`。

## 变更历史

- **v0.2.8**：买入/卖出评级纳入缠论分量（advice 45% + three_locks 30% + chan 25%），
  新增 `components.chan` 与 `divergence_veto` 字段（后者仅记录背驰方向，不影响评级档位）。
  背驰只在 chan 分量里计一次分（底背驰 +10 / 顶背驰 −10），不再额外降档（避免同一信号重复放大）。
- **v0.2.7**：新增「缠论（chan）」结构计算（分型/笔/线段/中枢/背驰，规则化复刻）与
  「买入/卖出评级（rating）」信号聚合（advice 60% + three_locks 40%，5 档阈值，过热降档），
  覆盖数据层（`get_snapshot` 的 `chan`/`rating` 与 `data_quality` 对应键）、Agent 工具输出、
  侧边栏卡片与 buildPrompt 文本、文档与测试。
- **v0.2.6**：新增筹码类指标 CY\* 家族（CYC5/13/34/∞、CYS13、CYR、CYF、CYD、CYDD、CYMR、CYQK、CYQKR）
  与东财源筹码分布 CYQ（获利比例/成本区间/集中度），覆盖数据层、Agent 工具、侧边栏面板与文档；
  修复东财源成交量单位（手→股）保证 CYC 数值正确。
- **v0.2.0**（破坏性变更）：移除全部规则打分引擎（五维权重、方向判定、涨跌幅区间、置信度、LLM 双轨研判），
  `api.py` 退化为纯数据层；工具改为输出结构化原始数据；侧边栏从"预测结果展示"改为"数据面板 + 让 Agent 分析"。
- v0.1.4：盘中实时预测（盘中维度、区间按剩余时间折算）
- v0.1.3：修复侧边栏无法滚动
- v0.1.2：修复侧边栏空白（模板引用模块顶层函数）
- v0.1.1：新增前端侧边栏界面
- v0.1.0：首个版本
