![Steam Supply Bot · Python 3.11+ · FastAPI · SQLite](docs/assets/banner.svg)

# Steam Supply Bot

[简体中文](README.md) · English · [Changelog](CHANGELOG.md) · [Test workflow](.github/workflows/tests.yml) · [MIT License](LICENSE)

Compare Steam item prices across markets and explore how fees, holding periods and allocation limits change the outcome. Start with a synthetic backtest, then explore paper positions and settled results in the local dashboard. **The offline example needs no account, API keys or browser extension.**

![Paper trading dashboard with virtual capital, a cumulative profit chart and two open positions](docs/assets/paper.webp)

*This screenshot uses fictional positions and settlements. The chart includes settled results only. Open positions show unrealized gains and losses separately.*

## Quick start

### Windows dashboard

Install Python 3.11–3.13. Extract the project, then double-click `启动.cmd` to install dependencies and open the [local dashboard](http://127.0.0.1:8800/). The first run needs internet access. Double-click `停止.cmd` to stop the service.

The interface is in Chinese. To try it with generated data, follow these labels.

1. Select **概览 → 初始化** to create the database and capital pools.
2. Select **采集 → 生成合成行情** to generate prices. Skip account setup.
3. Open **回测**, match the lookback to the generated date range, then select **开始回测**.
4. Compare the full sample with the route breakdown. Enable the `MIN_ROI` sweep to see how many observations survive each threshold.

The default is `DRY_RUN`. The dashboard may contact Steam in the background. For an offline run after setup, use the commands below.

### Run the example in PowerShell

Open PowerShell in a clean copy of the project. Change the Python version on the first line if you use 3.11 or 3.12. The final four lines run locally without the web service.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:DRY_RUN = "true"
.\.venv\Scripts\python.exe -m app.cli init
.\.venv\Scripts\python.exe -m app.cli collect --mode sync --days 45 --step 60 --targets 8 --seed 11
.\.venv\Scripts\python.exe -m app.cli backtest --days 45 --step-hours 6 --sweep --save
```

Here `sync` **generates synthetic prices**. The example creates 45 days of hourly observations for eight items, evaluates them at six-hour intervals and saves the report to `data/backtest.json`. Use a separate copy if you already have market data.

## Read the report

The generator uses the current time and Python’s process-specific hash values. Results can vary even with the same seed.

In the screenshot, 208 signals evaluated across two routes produced 416 observations. Of those, 230 passed the thresholds. **The win rate was 59.62% across all observations and 100% in the filtered group.** The filter uses settlement prices that become known later. The filtered rate cannot predict the outcome of a new trade.

![Backtest on synthetic data with filtered results on the left, all observations on the right and a route breakdown below](docs/assets/backtest.webp)

| Question | Where to look | How to read it |
|---|---|---|
| Which route contributed to the result? | `summary.by_route` | A goes from a third-party market to Steam. B goes in reverse. The model estimates external prices. |
| How much data passed the filter? | `summary.all.pass_rate` | Read this alongside the total sample size. |
| What changes at a higher ROI threshold? | `sweep` | Compare the remaining count, average ROI and aggregate profit. |
| How concentrated is the allocation? | 选品 | Check the cash reserve and limits per item and category. |

## Configuration and privacy

SQLite is the default. Copy [the configuration template](.env.example) to `.env` for local overrides. See [the example account file](accounts.example.json) for the expected format. The offline example works with defaults.

- **Local data** — Configuration, `accounts.json` and the system keyring may contain private information. Deleting the project leaves system keyring entries intact. Databases and reports live under `data/`, and logs under `logs/`.
- **Network access** — Keep the dashboard on localhost. It may contact Steam and sync account data. Configured venue integrations and notifications can contact external services.
- **Optional extension** — It can read sign-in information. Review its [permissions](extension/manifest.json) before installing. Host access includes Steam, localhost, UUYP and Youpin.
- **Bug reports** — Include your Python version, reproduction steps and a redacted error message. Remove identifiers, balances and order numbers from screenshots. Keep cookies, tokens, HAR captures, raw logs and databases private.

## Limitations

This project is for research and simulation. Actual fills depend on liquidity, fees and trading restrictions. The examples do not provide investment advice or guarantee returns. Third-party purchases remain a placeholder. Use online features only with authorization and in accordance with platform rules. Live execution may place real orders and cause financial loss.

## Development

```powershell
.\.venv\Scripts\python.exe -m pytest
```

[GitHub Actions](.github/workflows/tests.yml) runs tests on Windows with Python 3.11 and 3.13 for pushes, pull requests and manual runs. Tests use temporary databases and a separate service name for test credentials.

| Source | Purpose |
|---|---|
| [collect](app/collect) · [db](app/db) | Data generation, collection and partitioned storage |
| [strategy](app/strategy) · [finance](app/finance) | Market regimes, backtesting, fees and allocation |
| [risk](app/risk) · [exec](app/exec) | Risk checks and order states |
| [api](app/api) · [web](app/web) | FastAPI dashboard, background tasks and paper trading |

[Tests](tests) · [Release notes](CHANGELOG.md) · [Chinese operating guide](docs/启动与账号绑定.md)
