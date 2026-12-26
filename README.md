# PakX PSX Financial & Macro Data Repository

Automated zero-cost (`$0`) institutional financial, macro, derivatives, and corporate intelligence data pipeline for the **PakX** Android application.

## Automated Workflows (4 Consolidated Pipelines)

| Workflow | Schedule (UTC / PKT) | Outputs Updated |
|---|---|---|
| [`daily_market_pipeline.yml`](.github/workflows/daily_market_pipeline.yml) | Mon–Thu `11:15 UTC` (4:15 PM PKT), Fri `12:15 UTC` (5:15 PM PKT), Mon–Fri `15:30 UTC` (8:30 PM PKT); Weekly Broker Consensus Fri evening | `data/psx_daily_prices.json`, `yields.json`, `data/sbp_macro_timeseries.json`, `data/global_markets.json`, `data/sukuk_and_debt.json`, `data/macro_calendar.json`, `data/insider_and_shareholding.json`, `data/financial_news_wire.json`, `data/fipi_lipi.json`, `data/psx_filings_parsed.json`, `data/psx_dfc_mts.json`, `data/pipeline_health.json`, `data/corporate_structure.json`, `data/consensus_estimates.json` |
| [`fundamentals_sync.yml`](.github/workflows/fundamentals_sync.yml) | Daily `01:00 UTC` (incremental backfill) + 1st of month `03:00 UTC` (full sweep) | `PSX_All_Fundamentals.json`, `PSX_All_Fundamentals.db.gz`, `data/index_constituents_history.json` |
| [`monthly_institutional_holdings.yml`](.github/workflows/monthly_institutional_holdings.yml) | 10th & 16th of month `06:00 UTC` (11:00 AM PKT) | `data/fund_holdings.json`, `data/mufap_holdings_and_form34.json` |
| [`quarterly_deep_ai_extractors.yml`](.github/workflows/quarterly_deep_ai_extractors.yml) | Daily `08:15 UTC` (investments batch) + Manual `workflow_dispatch` (`investments`, `revenue`, `corporate_graph`) | `output/psx_investments_portfolio.json`, `output/psx_revenue_breakdowns.json`, `output/psx_corporate_graph.json` |

## Directory Structure

```text
scripts/
├── fundamentals/   # PSX_All_Fundamentals.json full/incremental scrapers & SQLite .db.gz builder
├── macro/          # SBP yields, sector drivers, World Bank/PBS enrichment, 15Y SBP timeseries
├── market/         # Daily OHLCV prices, intelligence/news/debt/calendar, FIPI/LIPI, PDF filings, DFC/MTS
├── institutional/  # AMC FMR & Form-34 holdings, corporate structure, broker consensus & target prices
├── extractors/     # Gemini annual-report extractors (investments, revenue breakdown, corporate graph)
└── ops/            # Mode-aware & market-date-aware pipeline health watchdog
```
