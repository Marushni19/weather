# Daily Weather & News Email Assistant

An automated Python assistant that fetches daily weather for **Coimbatore, Tamil Nadu, India** (via Open-Meteo), retrieves the **top 2 international news stories** and **top 2 Indian news stories** (via curated RSS feeds, with optional `NEWS_API_KEY` support), formats a clean mobile-friendly HTML email, and delivers it to your Gmail inbox every day at **7:00 AM IST** via **GitHub Actions**.

## Features

- **Weather Report (Open-Meteo API, no API key required)**
  - Current temperature and feels-like temperature
  - Weather condition description
  - Daily maximum and minimum temperature
  - Current and daily maximum rain probability
  - Relative humidity and wind speed
  - Evening forecast (`17:00–21:00 IST`)
- **Practical Weather Recommendations (`YES` / `NO` + explanation)**
  - Should I carry an umbrella?
  - Will it rain this evening?
  - Should I carry a water bottle?
- **Daily News Digest (No API key required)**
  - Top 2 International headlines (BBC News, NPR, Al Jazeera fallback chain)
  - Top 2 Indian headlines (The Hindu, Times of India, The Indian Express fallback chain)
  - Includes headline, short summary, source name, IST publication timestamp, and original article URL
  - Deduplicates similar/repeated stories and filters out articles older than 48 hours
  - Optional `NEWS_API_KEY` (GNews) support with automatic RSS fallback
- **Email & Reliability**
  - Sends one HTML + plain-text email via Gmail SMTP (`smtp.gmail.com:465`) where sender and recipient are the same configured Gmail address
  - Retry logic for transient HTTP/SMTP errors
  - Duplicate email delivery guard using `.sent_state.json` (persisted across GitHub Actions runs via `actions/cache`)

## Project Structure

```text
.
├── .github/
│   └── workflows/
│       └── daily.yml   # Scheduled GitHub Actions workflow (7:00 AM IST)
├── .env.example                     # Environment variable template for local runs
├── .gitignore                       # Excludes .env, state files, previews, and caches
├── app.py                           # Main Python application
├── README.md                        # Setup and usage documentation
└── requirements.txt                 # Python dependencies (requests)
```

## GitHub Actions Schedule

The workflow [daily.yml](.github/workflows/daily.yml) runs automatically every day at **7:00 AM IST**:

- IST is `UTC+5:30`
- `07:00 IST - 05:30 = 01:30 UTC`
- Cron expression: `30 1 * * *`

It also supports manual runs via `workflow_dispatch` with optional `dry_run` and `force_send` inputs.

## GitHub Secrets Setup

In your GitHub repository, open **Settings → Secrets and variables → Actions → New repository secret** and configure:

| Secret Name | Required | Description |
| --- | --- | --- |
| `GMAIL_ADDRESS` | Yes | Your Gmail address (used as both sender and recipient) |
| `GMAIL_APP_PASSWORD` | Yes | 16-character Google App Password (with 2-Step Verification enabled) |
| `NEWS_API_KEY` | Optional | GNews API key if you prefer API-backed news before RSS fallback |
| `WEATHER_API_KEY` | Optional | Not required (Open-Meteo is free and keyless) |

## Local Setup & Testing

1. **Install dependencies**

   ```bash
   pip install -r requirements.txt
   ```

2. **Create `.env` from `.env.example`**

   ```bash
   cp .env.example .env
   ```

   Set `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` in `.env`.

3. **Run a dry-run preview (no email sent)**

   ```bash
   python app.py --dry-run --save-preview preview_email.html
   ```

   Open `preview_email.html` in a browser to inspect the rendered mobile-friendly HTML email.

4. **Send an actual email locally**

   ```bash
   python app.py
   ```

   If today's email was already sent and you want to resend for testing, pass `--force`:

   ```bash
   python app.py --force
   ```
