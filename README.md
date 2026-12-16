![Steam Supply Bot · Python 3.11+ · FastAPI · SQLite](docs/assets/banner.svg)

# Steam Supply Bot

简体中文 · [English](README.en.md) · [更新日志](CHANGELOG.md) · [自动测试](.github/workflows/tests.yml) · [MIT 许可证](LICENSE)

在本地比较 Steam 饰品的跨市场价差，观察手续费、持有时间和资金上限怎样影响结果。可以先用合成行情跑一次回测，再到控制台查看模拟持仓和已结算盈亏。**离线示例无需账号、API 密钥或浏览器扩展。**

![模拟交易控制台，展示虚拟本金、已结算盈亏曲线及两笔未结算持仓](docs/assets/paper.webp)

*模拟交易页使用虚构的持仓和结算记录演示界面。曲线只统计已结算盈亏，下方的浮动盈亏单独列示。*

## 快速开始

### Windows 控制台

安装 Python 3.11–3.13，解压项目后双击 `启动.cmd`。首次启动会联网安装依赖，随后打开 [本地控制台](http://127.0.0.1:8800/)。使用完毕后双击 `停止.cmd`。

1. 在「概览」点击「初始化」，建立本地数据库和资金池。
2. 打开「采集」，选择「生成合成行情」。这一步可以跳过账号绑定。
3. 在「回测」中把天数设为与生成数据相同的区间，点击「开始回测」。
4. 先看全体交易的笔数和胜率，再比较分路线结果。想看不同门槛会留下多少样本，可勾选 `MIN_ROI` 敏感性扫描。

默认开启 `DRY_RUN`。网页服务可能在后台连接 Steam。只想离线试用时，请用下面的命令。

### 在 PowerShell 中运行示例

在干净的项目目录打开 PowerShell。前两行创建环境并安装依赖，已有可用环境时可跳过。后四行在本机运行，不需要启动网页服务。

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:DRY_RUN = "true"
.\.venv\Scripts\python.exe -m app.cli init
.\.venv\Scripts\python.exe -m app.cli collect --mode sync --days 45 --step 60 --targets 8 --seed 11
.\.venv\Scripts\python.exe -m app.cli backtest --days 45 --step-hours 6 --sweep --save
```

这里的 `sync` 表示**生成合成行情**。程序为 8 个标的生成 45 天的小时数据，再按 6 小时间隔回测，结果保存到 `data/backtest.json`。已有本地行情时，用独立副本运行，避免混入其他样本。若使用 Python 3.11 或 3.12，请替换首行的版本号。

## 怎样读这份报告

生成器使用当前时间和 Python 进程的哈希值。即使指定同一个种子，每次运行的数字也可能不同。

截图中有 208 个信号，每个信号分别计算两条路线，共得到 416 条记录。其中 230 条达标。**全体胜率为 59.62%，达标组为 100%。** 两个数字的分母不同，筛选过程还用到了结算时的价格，因此达标组胜率不能用来预测下一次交易。

![合成行情回测截图，左侧显示达标交易，右侧显示全部样本，下方按路线分组](docs/assets/backtest.webp)

| 想了解的问题 | 查看位置 | 读数提示 |
|---|---|---|
| 哪条路线贡献了盈亏？ | `summary.by_route` | A 从第三方到 Steam，B 方向相反。模型估算了第三方价格。 |
| 筛选后保留了多少记录？ | `summary.all.pass_rate` | 与全体笔数一起看，避免只比较筛选后的胜率。 |
| 提高收益门槛有什么影响？ | `sweep` | 逐行对比达标笔数、平均 ROI 和总盈亏。 |
| 资金是否过于集中？ | 选品页 | 同时检查现金预留、单品和品类上限。 |

## 配置与隐私

默认数据库是 SQLite。按需复制 [环境配置模板](.env.example) 为 `.env`，账号文件格式见 [账号模板](accounts.example.json)。离线示例可直接使用默认值。

| 数据 | 位置和注意事项 |
|---|---|
| 配置与账号 | `.env`、`accounts.json` 和系统凭据管理器可能含敏感信息。删除项目目录不会清除系统凭据。 |
| 行情与报告 | `data/` 存放数据库和计算结果，`logs/` 记录运行信息。分享截图前遮挡账号、余额和订单号。 |
| 网络访问 | 控制台可发起 Steam 连接和同步请求。平台接口与通知功能可能访问配置的第三方服务。请将控制台保留在本机。 |
| 浏览器扩展 | 可选组件，有权读取登录信息。安装前请阅读[扩展权限说明](docs/浏览器扩展.md)。 |

提交 Issue 时可提供 Python 版本、复现步骤和脱敏报错。请勿上传 Cookie、令牌、HAR 抓包、原始日志或数据库。

## 使用边界

项目用于研究和模拟。模型用假设价格估算成交结果，实际成交还受流动性、费率和交易限制影响。示例不构成投资建议或收益承诺。第三方买入接口仍是占位实现。使用在线功能前，请确认自己有相应权限并遵守相关平台规则。开启真实执行可能产生实际订单和损失。

## 开发与测试

```powershell
.\.venv\Scripts\python.exe -m pytest
```

[GitHub Actions 工作流](.github/workflows/tests.yml) 在推送和拉取请求时分别用 Windows 上的 Python 3.11、3.13 运行测试，也支持手动触发。测试使用临时数据库和单独的测试凭据服务名。

| 模块 | 职责 |
|---|---|
| [collect](app/collect) · [db](app/db) | 行情生成、采集与分区存储 |
| [strategy](app/strategy) · [finance](app/finance) | 市场状态、回测、费用与资金分配 |
| [risk](app/risk) · [exec](app/exec) | 风险检查与订单状态 |
| [api](app/api) · [web](app/web) | FastAPI 控制台、后台任务与模拟交易 |

<details>
<summary>技术参考 · 数据分区、指标、费用与选品参数</summary>

### 数据与指标

默认 SQLite 库位于 `data/steam.db`。日分区表使用 `price_tick_YYYYMMDD` 命名，查询按时间范围拼接相应分区。PostgreSQL 使用范围分区。订单簿图中的数量是累计值，计算各档深度时先对相邻档位做差。

| 指标 | 含义 |
|---|---|
| `pct_rank` | 价格在滚动窗口中的分位 |
| `z_score` | 价格偏离均值的标准差倍数 |
| `order_book_imbalance` | 前五档买量占买卖总量的比例 |
| `volatility` | 根据对数收益计算的波动率 |

### 成本口径

下面用简化公式说明各项成本。两条路线的手续费、最低收费和金额舍入以 [fees.py](app/finance/fees.py) 与 [pricing.py](app/finance/pricing.py) 为准。

```
fee_sell   = P_sell * (STEAM_BASE_FEE + PUBLISHER_FEE)
fee_buy    = P_buy  * BUY_FEE
slippage   = P_buy  * SLIPPAGE_BPS / 10000
interest   = P_buy  * DAILY_RATE * HOLD_DAYS        # 默认 0.0005 * 8 天
risk_res   = P_buy  * RISK_RESERVE_BPS / 10000
net_profit = P_sell - P_buy - fee_sell - fee_buy - slippage - interest - risk_res
roi        = net_profit / P_buy
annualized = (1 + roi) ** (365 / HOLD_DAYS) - 1
```

### 预算分配

[选品算法](app/finance/knapsack.py) 使用有界背包模型。以下为配置模板的默认值，实际结果受本地配置影响。

| 参数 | 默认值 | 作用 |
|---|---:|---|
| `CASH_BUFFER_PCT` | 20% | 预留现金 |
| `MAX_SINGLE_ITEM_PCT` | 15% | 单个标的的资金上限 |
| `MAX_CATEGORY_PCT` | 40% | 单一品类的资金上限 |
| `MAX_POSITIONS` | 40 | 持仓数量上限 |

例如，初始资金为 5,000 时，预留 1,000，单个标的最多使用 750。单价超过 750 的标的即使满足价格条件，也会被资金上限排除。

</details>

[Windows 使用指南](docs/启动与账号绑定.md) · [测试用例](tests) · [版本记录](CHANGELOG.md)
