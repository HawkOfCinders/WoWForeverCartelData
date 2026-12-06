# Cartel price collector

Collects the hourly Blizzard auction snapshot of WoW Forever for the [Cartel](https://github.com) viewer, so the price history has points while the owner's
computer is off. A scheduled GitHub Action (`.github/workflows/collect.yml`) runs `collect.py` every half hour and commits a small file when Blizzard has
published a new snapshot.

- `data/<region>-<house>/<time>.json.gz`: one snapshot (price, cheapest listing, units and listings per item; the important items only unless `all_items` is set).
- `index.json`: the list of snapshots the viewer can download. `state.json`: what the last fetch returned (so an unchanged snapshot is skipped).
- `config.json`: region, ruleset and auction houses.
- The Blizzard client ID and secret are repository secrets (`BLIZZARD_CLIENT_ID`, `BLIZZARD_CLIENT_SECRET`); they are never written to a file.
- Files older than 45 days are removed from the working tree (they stay in git's history).

This is market data only: item numbers and prices, no characters, accounts or sellers.
