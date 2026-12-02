# Fuel HUD

Crude oil, fuel and U.S. dollar prices with a 2-week forecast, as an installable phone app.

- `index.html`, `manifest.webmanifest`, `sw.js`, icons: the app (works offline with the last prices).
- `prices.json`: price history + forecast. Rewritten every hour by the GitHub Action.
- `update_prices.py` + `.github/workflows/update-prices.yml`: hourly updater (Yahoo Finance quotes for WTI, Brent, RBOB, ULSD, Dollar Index; AAA national averages for pump gas and diesel).

The forecast is a statistical trend with an ~80% range. It is not financial advice.
