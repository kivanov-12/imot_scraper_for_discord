# Local Listing & Price-Drop Sniper

Automated real estate listing radar and watchlist price-drop tracker powered by **Python**, **SQLite**, **Discord Webhooks**, and **GitHub Actions** (zero servers required).

## Features

- **Discovery Radar (`config/searches.toml`)**: Polls saved searches and alerts Discord `#new-listings` whenever a fresh listing matches your price, area, and keyword filters.
- **Watchlist Price-Drop Sniper (`config/watchlist.toml`)**: Tracks hand-picked property URLs with your personal notes and optional `target_price`. Alerts `#watchlist-alerts` on price drops, target-price hits, price increases, removals/sales (debounced across 2 misses), and relistings.
- **Full Price History (`data/sniper.db`)**: SQLite tracks every price point over time so alerts show `old → new`, percentage drop, cumulative drop since first seen, and days tracked.
- **Pluggable Portal Adapters (`src/listing_sniper/scrapers/`)**: Includes a ready-to-use `json_ld` adapter (works on portals exposing schema.org JSON-LD or OpenGraph tags) plus `example_portal.py` as a template for custom CSS-selector / `__NEXT_DATA__` scrapers.
- **Health Monitoring**: Sends scraper failures or `0 listings` warnings to `#bot-health` so you know immediately if a website changed its HTML.

## Quick Start

### 1. Run the Offline Demo & Tests

```bash
# Run unit tests
PYTHONPATH=src python -m unittest discover -s tests -v

# Run the offline 3-step demo (Discovery -> Repeat -> Target-Price Drop)
PYTHONPATH=src python -m listing_sniper --demo --dry-run
```

*(On Windows PowerShell: `$env:PYTHONPATH="src"; python3.14 -m listing_sniper --demo --dry-run`)*

### 2. Configure Discord Webhooks

1. Create channels in your private Discord server: `#new-listings`, `#watchlist-alerts`, and `#bot-health`.
2. For each channel, open **Edit Channel → Integrations → Webhooks → New Webhook** and copy the URL.
3. For local runs, copy `.env.example` to `.env` and paste your webhook URLs.
4. For GitHub Actions, add them under **Repo Settings → Secrets and variables → Actions**:
   - `DISCORD_WEBHOOK_DISCOVERY`
   - `DISCORD_WEBHOOK_WATCHLIST`
   - `DISCORD_WEBHOOK_HEALTH`

### 3. Add Your Real Estate Portal & Configs

1. If your target portal includes JSON-LD (`<script type="application/ld+json">`), use `adapter = "json_ld"` directly in `config/searches.toml` and `config/watchlist.toml`.
2. Otherwise, copy `src/listing_sniper/scrapers/example_portal.py` to `src/listing_sniper/scrapers/<your_portal>.py`, customize the selectors (or `__NEXT_DATA__` JSON parser), and register it in `src/listing_sniper/scrapers/__init__.py`.
3. Run your first **seed** pass so existing listings are saved without flooding Discord:

```bash
python -m listing_sniper --seed
```

4. Push to GitHub! You can trigger manual runs (including `--seed` or `--dry-run`) anytime from **Actions → Listing Sniper → Run workflow**.

### Adding a Property to Your Watchlist by Replying in Discord

You don't need to edit `config/watchlist.toml` manually—just **reply to any bot alert in Discord**:

| Reply Text | Action |
|---|---|
| `watch` (or `follow`, `track`, `+`, `yes`) | Adds the listing to `config/watchlist.toml` |
| `watch 185000` or `watch 185k` | Adds the listing with a target price of €185,000 |
| `watch 185k great balcony near metro` | Adds target price + personal note |
| `watch sunny living room` | Adds personal note (no target price) |
| `unwatch` (or `unfollow`, `remove`, `-`) | Removes the listing from your watchlist |

On the next run (every 30 minutes in GitHub Actions, or locally with `python -m listing_sniper --mode sync`), the bot adds a `✅` reaction, replies to confirm, and commits the updated `config/watchlist.toml` automatically.

#### One-Time Setup for Reply-to-Watch (2 minutes, zero hosting)
1. Go to [Discord Developer Portal](https://discord.com/developers/applications) → **New Application** → **Bot**.
2. Enable **Message Content Intent** under **Privileged Gateway Intents** and click **Reset Token** to copy `DISCORD_BOT_TOKEN`.
3. Under **OAuth2 → URL Generator**, select scope `bot` and permissions **View Channels**, **Read Message History**, **Send Messages**, and **Add Reactions**, then invite the bot to your server.
4. In Discord, enable **Developer Mode** (Settings → Advanced), right-click your alerts channel → **Copy Channel ID** (`DISCORD_CHANNEL_ID`).
5. Add `DISCORD_BOT_TOKEN` and `DISCORD_CHANNEL_ID` to your GitHub repo **Actions secrets** (and `.env` for local runs).
