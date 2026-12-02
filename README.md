# Fuel HUD

Gas, diesel, crude oil, home energy, metals, Bitcoin, interest rates, inflation and stock prices with a 2-week forecast, as an installable phone app.

- `index.html`, `manifest.webmanifest`, `sw.js`, icons: the app (works offline with the last prices; background price alerts on Android).
- `prices.json`: price history + forecast. `states.json`: AAA state averages (regular + diesel) + forecast. Both rewritten every hour by the GitHub Action.
- `update_prices.py` + `.github/workflows/update-prices.yml`: hourly updater.

Data: Yahoo Finance, AAA, FRED (Federal Reserve Bank of St. Louis), Federal Reserve Bank of New York, Freddie Mac, EIA, BLS. The forecast is a statistical trend with an ~80% range. It is not financial advice.
