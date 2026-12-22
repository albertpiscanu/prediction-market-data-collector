# Prediction Market Data Collector

A Python command-line tool that collects the **price history of every outcome in a prediction-market event** through the Polymarket REST APIs, and turns it into a clean time-series table ready for analysis.

I built it to research how prices in multi-outcome markets move over time. I used it to collect hourly prices for more than 100 markets across weekly events.

## What it does

A Polymarket event, such as *"How many times will X happen this week?"*, is split into one market per outcome range (`<20`, `20-39`, …, `500+`). Each market's price is the probability the market assigns to that outcome.

For each event, the tool:

1. **Fetches the event and its markets** from the Gamma API.
2. **Extracts a short label** for each outcome from the market question (`"Will ... post 240-259 tweets ...?"` → `240-259`).
3. **Downloads the price history** of each outcome from the Data API (`/v2/prices-history`, following all result pages), from the market's start until 4 hours after its end, and resamples it to the chosen interval (hourly by default).
4. **Builds one table**: a row per timestamp, a column per outcome, sorted from the lowest range to the highest.
5. **Checks data quality**: the outcome prices are probabilities, so each row should sum to about 1. A `price_sum` column is added, and the tool warns if the median drifts far from 1.
6. **Saves** the result as Excel or CSV, one file per event.

## Example output

Hourly prices for one weekly event (193 rows × 26 outcomes, a few columns shown):

| time | 0-19 | 160-179 | 180-199 | 200-219 | 220-239 | 500+ | price_sum |
|:--|--:|--:|--:|--:|--:|--:|--:|
| 2026-10-10 05:00 | 0.005 | 0.130 | 0.165 | 0.185 | 0.190 | 0.115 | 1.838 |
| 2026-10-10 06:00 | 0.005 | 0.095 | 0.150 | 0.175 | 0.190 | 0.008 | 1.214 |
| 2026-10-10 07:00 | 0.005 | 0.090 | 0.145 | 0.160 | 0.180 | 0.010 | 1.190 |

The `price_sum` column shows why the check matters: right after the event opens, thin trading leaves prices summing well above 1. Over the whole week the median sum was 1.04, which passes the check.

## Usage

```bash
pip install -r requirements.txt

# one event
python collector.py elon-musk-of-tweets-october-13-october-20-2026

# several events at once, as CSV, every 30 minutes
python collector.py <slug-1> <slug-2> <slug-3> --format csv --fidelity 30
```

The slug is the last part of the event's URL on polymarket.com. Files are saved in `output/` by default (`--output-dir` changes it).

| Option | Default | Meaning |
|---|---|---|
| `--fidelity` | `60` | Minutes between data points |
| `--format` | `xlsx` | `xlsx` or `csv` |
| `--output-dir` | `output` | Folder for the result files |

## Technical notes

- **Reliability:** HTTP requests use timeouts and automatic retries with backoff on rate limits (429) and server errors (5xx). If one event fails, the error is logged and the others still run.
- **Older markets:** Polymarket keeps fine-grained price history only for a limited time. When it is gone, the tool falls back to the 3-hour series, which is kept permanently, and logs it.
- **API changes:** the tool originally used the CLOB `/prices-history` endpoint. When that started returning `410 Gone`, I moved it to the newer Data API.
- **Time zones:** all timestamps are converted to UTC.
- **Outcomes with no trades** are skipped and logged, so one empty market doesn't break the table.

## Tools

Python · requests · pandas · REST APIs · JSON · regular expressions · time-series data

## Next steps

- Store prices in PostgreSQL instead of files, so many events can be queried together.
- Run the collector on a schedule to build the history automatically.
- Serve the data through a small API (FastAPI) with tests and Docker.
