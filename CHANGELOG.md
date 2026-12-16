# 更新日志 / Changelog

## 1.0.0 · 待发布 / Unreleased

### 功能 / Features

- 行情分析支持合成数据、滚动分位数、波动率和订单簿指标。
  Analyze synthetic prices, rolling percentiles, volatility and order book metrics.
- 回测报告按路线及市场状态分组，可比较不同收益率门槛下的样本数。
  Group backtests by route and market regime, then compare sample sizes across ROI thresholds.
- 本地控制台展示模拟持仓、资金占用、累计盈亏和回撤。
  Inspect paper positions, allocated capital, cumulative profit and drawdown in the local dashboard.

### 发布准备 / Distribution

- 提供中英文快速入门、合成数据截图和隐私说明。
  Added bilingual quick starts, synthetic screenshots and data handling notes.
- 排除真实配置、虚拟环境、数据库和日志，保留配置模板。
  Excluded local settings, environments, databases and logs while retaining example files.
- 新增 Windows 测试工作流，覆盖 Python 3.11 和 3.13。
  Added a Windows test workflow for Python 3.11 and 3.13.

### 修复 / Fixes

- 补充 FastAPI 表单依赖 `python-multipart`，修复新环境加载控制台时报错的问题。
  Added the missing `python-multipart` dependency so the dashboard can load after a clean install.

[中文说明](README.md) · [English](README.en.md)
