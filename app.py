#!/usr/bin/env python3
"""Daily Weather & News Email Assistant.

Fetches Coimbatore weather (Open-Meteo), top 2 international and top 2 Indian
news headlines (RSS feeds, or optional NEWS_API_KEY), builds a mobile-friendly
HTML digest, and sends it to the configured Gmail address via Gmail SMTP.

Usage:
    python app.py              Send today's digest (skips if already sent today)
    python app.py --dry-run    Fetch data and preview output without sending email
    python app.py --force      Send even if today's digest was already sent
"""
import argparse
import json
import math
import os
import re
import smtplib
import ssl
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from html import escape, unescape
from urllib.parse import urlparse, urlunparse

try:
    import requests
except ImportError:
    sys.exit("Missing dependency. Run: pip install -r requirements.txt")


def _load_dotenv(path=".env"):
    """Load key=value pairs from a local .env file without overriding environment variables."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
    if not os.path.isfile(env_path):
        return
    with open(env_path, encoding="utf-8") as env_file:
        for raw_line in env_file:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, value)


_load_dotenv()

# =============================================================
# CONFIGURATION (environment variables override defaults)
# =============================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IST = timezone(timedelta(hours=5, minutes=30))

PLACE_NAME = os.getenv("PLACE_NAME", "Coimbatore, Tamil Nadu, India")
LATITUDE = float(os.getenv("LATITUDE", "11.0168"))
LONGITUDE = float(os.getenv("LONGITUDE", "76.9558"))

GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "").strip()
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "").strip()

# Optional keys (Open-Meteo and RSS feeds work without API keys)
NEWS_API_KEY = os.getenv("NEWS_API_KEY", "").strip()
WEATHER_API_KEY = os.getenv("WEATHER_API_KEY", "").strip()

FORECAST_HOURS = 15
MAX_NEWS_AGE_HOURS = 48
NEWS_PER_CATEGORY = 2
STATE_FILE = os.path.join(BASE_DIR, ".sent_state.json")

REQUEST_HEADERS = {
    "User-Agent": "DailyWeatherNewsAssistant/1.0 (https://github.com/Marushni19/weather)"
}

INTERNATIONAL_FEEDS = [
    ("BBC News", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("NPR", "https://feeds.npr.org/1004/rss.xml"),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
]

INDIAN_FEEDS = [
    ("The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
    ("Times of India", "https://timesofindia.indiatimes.com/rssfeeds/-2128936835.cms"),
    ("The Indian Express", "https://indianexpress.com/section/india/feed/"),
]

LIMITS = {
    "temperature_2m": (-90, 60),
    "apparent_temperature": (-100, 75),
    "relative_humidity_2m": (0, 100),
    "precipitation": (0, 500),
    "wind_speed_10m": (0, 450),
    "wind_gusts_10m": (0, 500),
    "weather_code": (0, 99),
    "precipitation_probability": (0, 100),
}
CURRENT_FIELDS = [k for k in LIMITS if k != "precipitation_probability"]

WEATHER_DESCRIPTIONS = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snow",
    73: "Moderate snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}
RAIN_WEATHER_CODES = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99}


class AgentError(Exception):
    """A failure that prevents generating or delivering the daily report."""


def log(section, message):
    timestamp = datetime.now(IST).strftime("%H:%M:%S IST")
    print(f"[{timestamp}] {section:<10} {message}", flush=True)


def validate_config(require_email=True):
    problems = []
    if not math.isfinite(LATITUDE) or abs(LATITUDE) > 90:
        problems.append("LATITUDE must be between -90 and 90")
    if not math.isfinite(LONGITUDE) or abs(LONGITUDE) > 180:
        problems.append("LONGITUDE must be between -180 and 180")
    if require_email:
        if not GMAIL_ADDRESS or "@" not in GMAIL_ADDRESS:
            problems.append("GMAIL_ADDRESS is missing or invalid")
        if not GMAIL_APP_PASSWORD:
            problems.append("GMAIL_APP_PASSWORD is not set")
    if problems:
        raise AgentError("Configuration error:\n  - " + "\n  - ".join(problems))


def request_with_retries(method, url, service, **kwargs):
    """Execute an HTTP request with retry handling for transient network/server errors."""
    kwargs.setdefault("timeout", 20)
    headers = {**REQUEST_HEADERS, **kwargs.pop("headers", {})}
    error = "unknown error"
    for attempt in range(1, 4):
        try:
            response = requests.request(method, url, headers=headers, **kwargs)
            if response.status_code in (401, 403):
                raise AgentError(f"{service}: access denied (HTTP {response.status_code}).")
            if response.status_code == 429 or response.status_code >= 500:
                error = f"HTTP {response.status_code}"
            elif not response.ok:
                raise AgentError(f"{service}: HTTP {response.status_code}: {response.text[:200]}")
            else:
                return response
        except (requests.RequestException, ValueError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        if attempt < 3:
            log("RETRY", f"{service}: {error}. Retrying ({attempt + 1}/3)...")
            time.sleep(5 * attempt)
    raise AgentError(f"{service} unavailable after 3 attempts ({error}).")


def request_json(method, url, service, **kwargs):
    """Execute an HTTP request and parse JSON response."""
    response = request_with_retries(method, url, service, **kwargs)
    try:
        return response.json()
    except ValueError as exc:
        raise AgentError(f"{service} returned invalid JSON.") from exc


def describe(point):
    code = int(point.get("weather_code", -1))
    return WEATHER_DESCRIPTIONS.get(code, "Unknown conditions")


def check(record, fields, label):
    for field in fields:
        value = record.get(field)
        low, high = LIMITS[field]
        if not isinstance(value, (int, float)) or not low <= value <= high:
            raise AgentError(f"Weather data missing or invalid: {label} {field} = {value!r}")


def fetch_weather():
    """Fetch current, hourly, and daily weather data from Open-Meteo for Coimbatore."""
    data = request_json(
        "GET",
        "https://api.open-meteo.com/v1/forecast",
        "Open-Meteo",
        params={
            "latitude": LATITUDE,
            "longitude": LONGITUDE,
            "current": (
                "temperature_2m,apparent_temperature,relative_humidity_2m,"
                "precipitation,wind_speed_10m,wind_gusts_10m,weather_code"
            ),
            "hourly": (
                "temperature_2m,apparent_temperature,relative_humidity_2m,"
                "precipitation,precipitation_probability,wind_speed_10m,"
                "wind_gusts_10m,weather_code"
            ),
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum,weather_code",
            "forecast_days": 2,
            "timezone": "Asia/Kolkata",
            "wind_speed_unit": "kmh",
        },
    )
    try:
        current, hourly, daily = data["current"], data["hourly"], data["daily"]
        times = hourly["time"]
        offset = timezone(timedelta(seconds=data["utc_offset_seconds"]))
        observed = datetime.fromisoformat(current["time"]).replace(tzinfo=offset)

        def normalize(point, index=None):
            def value(field):
                return point[field] if index is None else point[field][index]

            dt = datetime.fromisoformat(point["time"] if index is None else times[index]).replace(tzinfo=offset)
            return {
                "time": dt.isoformat(),
                "dt": dt,
                "temperature_2m": value("temperature_2m"),
                "apparent_temperature": value("apparent_temperature"),
                "relative_humidity_2m": value("relative_humidity_2m"),
                "precipitation": value("precipitation"),
                "wind_speed_10m": value("wind_speed_10m"),
                "wind_gusts_10m": value("wind_gusts_10m"),
                "weather_code": value("weather_code"),
                "precipitation_probability": (
                    value("precipitation_probability") if "precipitation_probability" in point else 0
                ),
            }

        now = normalize(current)
        all_hours = [normalize(hourly, i) for i in range(len(times))]
        upcoming_hours = [h for h in all_hours if h["dt"] >= observed.replace(minute=0, second=0, microsecond=0)]
        upcoming_hours = upcoming_hours[:FORECAST_HOURS] or all_hours[:FORECAST_HOURS]

        today_summary = {
            "date": daily["time"][0],
            "temp_max": daily["temperature_2m_max"][0],
            "temp_min": daily["temperature_2m_min"][0],
            "rain_prob_max": daily["precipitation_probability_max"][0] or 0,
            "precip_sum": daily["precipitation_sum"][0] or 0.0,
            "weather_code": daily["weather_code"][0],
        }
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise AgentError(f"Open-Meteo returned incomplete data ({exc!r}).") from exc

    check(now, CURRENT_FIELDS, "current")
    if not upcoming_hours:
        raise AgentError("Open-Meteo returned no hourly forecast entries.")
    for row in upcoming_hours:
        check(row, LIMITS, row["time"])

    # Compute evening forecast (17:00 to 21:00 local time for today, or tomorrow if past 21:00)
    target_evening_date = observed.date() if observed.hour <= 21 else (observed + timedelta(days=1)).date()
    evening_label = (
        "This evening (17:00–21:00 IST)"
        if target_evening_date == observed.date()
        else "Tomorrow evening (17:00–21:00 IST)"
    )
    evening_hours = [
        h for h in all_hours
        if h["dt"].date() == target_evening_date and 17 <= h["dt"].hour <= 21
    ]
    if evening_hours:
        evening_rain_prob = max(h["precipitation_probability"] for h in evening_hours)
        evening_precip = round(sum(h["precipitation"] for h in evening_hours), 1)
        evening_temp_min = min(h["temperature_2m"] for h in evening_hours)
        evening_temp_max = max(h["temperature_2m"] for h in evening_hours)
        peak_hour = max(evening_hours, key=lambda h: (h["precipitation_probability"], h["weather_code"]))
        evening_summary = {
            "label": evening_label,
            "condition": describe(peak_hour),
            "temp_min": evening_temp_min,
            "temp_max": evening_temp_max,
            "rain_prob": int(round(evening_rain_prob)),
            "precip_mm": evening_precip,
            "has_rain_code": any(int(h["weather_code"]) in RAIN_WEATHER_CODES for h in evening_hours),
        }
    else:
        evening_summary = {
            "label": evening_label,
            "condition": describe(now),
            "temp_min": today_summary["temp_min"],
            "temp_max": today_summary["temp_max"],
            "rain_prob": int(round(today_summary["rain_prob_max"])),
            "precip_mm": round(today_summary["precip_sum"], 1),
            "has_rain_code": int(today_summary["weather_code"]) in RAIN_WEATHER_CODES,
        }

    return {
        "observed": observed,
        "current": now,
        "current_rain_prob": int(round(upcoming_hours[0]["precipitation_probability"])),
        "today": today_summary,
        "hours": upcoming_hours,
        "evening": evening_summary,
    }


def build_weather_recommendations(weather):
    """Generate YES/NO recommendations with short, data-backed explanations."""
    now = weather["current"]
    today = weather["today"]
    evening = weather["evening"]
    upcoming = weather["hours"]

    max_upcoming_prob = max(h["precipitation_probability"] for h in upcoming)
    max_upcoming_precip = max(h["precipitation"] for h in upcoming)
    upcoming_rain_code = any(int(h["weather_code"]) in RAIN_WEATHER_CODES for h in upcoming)

    umbrella_yes = max_upcoming_prob >= 40 or max_upcoming_precip >= 0.2 or upcoming_rain_code
    if umbrella_yes:
        rainy_hours = [h for h in upcoming if h["precipitation_probability"] >= 40 or h["precipitation"] >= 0.2]
        peak = max(rainy_hours or upcoming, key=lambda h: (h["precipitation_probability"], h["precipitation"]))
        umbrella_reason = (
            f"Rain chance peaks at {int(round(peak['precipitation_probability']))}% "
            f"({describe(peak).lower()}) around {peak['dt']:%I:%M %p}."
        )
    else:
        umbrella_reason = (
            f"Low rain probability (max {int(round(max_upcoming_prob))}%) "
            f"with mostly {describe(now).lower()} conditions ahead."
        )

    evening_rain_yes = (
        evening["rain_prob"] >= 40
        or evening["precip_mm"] >= 0.2
        or evening["has_rain_code"]
    )
    if evening_rain_yes:
        evening_reason = (
            f"{evening['label']} shows {evening['rain_prob']}% rain probability "
            f"({evening['precip_mm']} mm expected, {evening['condition'].lower()})."
        )
    else:
        evening_reason = (
            f"{evening['label']} looks dry ({evening['rain_prob']}% rain chance, "
            f"{evening['condition'].lower()})."
        )

    water_yes = (
        today["temp_max"] >= 28.0
        or now["temperature_2m"] >= 28.0
        or now["apparent_temperature"] >= 29.0
        or now["relative_humidity_2m"] <= 35
    )
    if water_yes:
        water_reason = (
            f"Temperatures reach {today['temp_max']:.1f}°C today "
            f"(currently {now['temperature_2m']:.1f}°C, feels like {now['apparent_temperature']:.1f}°C); stay hydrated."
        )
    else:
        water_reason = (
            f"Temperatures stay mild today (high {today['temp_max']:.1f}°C, "
            f"low {today['temp_min']:.1f}°C) with lower heat stress."
        )

    return [
        {
            "question": "Should I carry an umbrella?",
            "answer": "YES" if umbrella_yes else "NO",
            "reason": umbrella_reason,
        },
        {
            "question": "Will it rain this evening?",
            "answer": "YES" if evening_rain_yes else "NO",
            "reason": evening_reason,
        },
        {
            "question": "Should I carry a water bottle?",
            "answer": "YES" if water_yes else "NO",
            "reason": water_reason,
        },
    ]


def clean_text(raw_html):
    """Strip HTML tags/scripts and normalize whitespace from RSS descriptions."""
    if not raw_html:
        return ""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def shorten_summary(text, max_len=220):
    if not text:
        return "Summary not provided by source. Open the article link for full details."
    if len(text) <= max_len:
        return text
    clipped = text[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{clipped}..."


def normalize_url(url):
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return ""
        return urlunparse((parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/"), "", "", ""))
    except ValueError:
        return ""


def title_tokens(title):
    words = re.findall(r"[a-z0-9]+", title.lower())
    stop = {"the", "a", "an", "in", "on", "at", "to", "for", "of", "and", "or", "with", "as", "by", "from"}
    return {w for w in words if w not in stop and len(w) > 1}


def is_duplicate_article(candidate, existing_articles):
    cand_url = normalize_url(candidate["url"])
    cand_title_norm = re.sub(r"\W+", " ", candidate["title"].lower()).strip()
    cand_tokens = title_tokens(candidate["title"])

    for item in existing_articles:
        if cand_url and cand_url == normalize_url(item["url"]):
            return True
        existing_title_norm = re.sub(r"\W+", " ", item["title"].lower()).strip()
        if cand_title_norm == existing_title_norm:
            return True
        existing_tokens = title_tokens(item["title"])
        if cand_tokens and existing_tokens:
            overlap = len(cand_tokens & existing_tokens) / min(len(cand_tokens), len(existing_tokens))
            if overlap >= 0.75:
                return True
    return False


def parse_pub_date(raw_date):
    if not raw_date:
        return None
    raw_date = raw_date.strip()
    try:
        dt = parsedate_to_datetime(raw_date)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST)
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST)
    except ValueError:
        return None


def _child_text(element, tag_names):
    for child in element:
        local = child.tag.split("}", 1)[-1]
        if local in tag_names and child.text and child.text.strip():
            return child.text.strip()
    return ""


def fetch_rss_articles(source_name, feed_url):
    """Fetch and parse recent articles from an RSS or Atom feed."""
    response = request_with_retries("GET", feed_url, f"RSS ({source_name})")
    try:
        root = ET.fromstring(response.content)
    except ET.ParseError as exc:
        raise AgentError(f"RSS ({source_name}) returned invalid XML.") from exc

    now_ist = datetime.now(IST)
    cutoff = now_ist - timedelta(hours=MAX_NEWS_AGE_HOURS)
    articles = []

    entries = root.findall(".//item")
    if not entries:
        entries = [el for el in root.iter() if el.tag.split("}", 1)[-1] == "entry"]

    for entry in entries:
        title = clean_text(_child_text(entry, {"title"}))
        link = _child_text(entry, {"link"})
        if not link:
            for child in entry:
                if child.tag.split("}", 1)[-1] == "link" and child.attrib.get("href"):
                    link = child.attrib["href"].strip()
                    break

        if not title or not normalize_url(link):
            continue

        raw_date = _child_text(entry, {"pubDate", "published", "updated", "date"})
        pub_dt = parse_pub_date(raw_date)
        if pub_dt is not None and pub_dt < cutoff:
            continue

        raw_desc = _child_text(entry, {"description", "summary", "content"})
        summary = shorten_summary(clean_text(raw_desc))
        published_str = pub_dt.strftime("%d %b %Y, %I:%M %p IST") if pub_dt else "Recent"

        articles.append({
            "title": title,
            "summary": summary,
            "source": source_name,
            "published": published_str,
            "published_dt": pub_dt or now_ist,
            "url": link,
        })

    return articles


def fetch_gnews_articles(topic_or_country):
    """Optional GNews API lookup when NEWS_API_KEY is explicitly configured."""
    params = {"apikey": NEWS_API_KEY, "lang": "en", "max": 5}
    if topic_or_country == "india":
        params["country"] = "in"
    else:
        params["category"] = "world"

    data = request_json("GET", "https://gnews.io/api/v4/top-headlines", "GNews", params=params)
    cutoff = datetime.now(IST) - timedelta(hours=MAX_NEWS_AGE_HOURS)
    articles = []
    for item in data.get("articles", []):
        title = clean_text(item.get("title", ""))
        url = (item.get("url") or "").strip()
        if not title or not normalize_url(url):
            continue
        pub_dt = parse_pub_date(item.get("publishedAt", ""))
        if pub_dt is not None and pub_dt < cutoff:
            continue
        source = clean_text((item.get("source") or {}).get("name", "")) or "GNews"
        summary = shorten_summary(clean_text(item.get("description") or item.get("content") or ""))
        articles.append({
            "title": title,
            "summary": summary,
            "source": source,
            "published": pub_dt.strftime("%d %b %Y, %I:%M %p IST") if pub_dt else "Recent",
            "published_dt": pub_dt or datetime.now(IST),
            "url": url,
        })
    return articles


def collect_category_news(category_label, feeds, gnews_key, seen_across_categories):
    """Collect top unique recent articles for a category with multi-source fallback."""
    selected = []

    if NEWS_API_KEY:
        try:
            for article in fetch_gnews_articles(gnews_key):
                if not is_duplicate_article(article, seen_across_categories + selected):
                    selected.append(article)
                    if len(selected) >= NEWS_PER_CATEGORY:
                        return selected
        except AgentError as exc:
            log("NEWS", f"Optional GNews lookup failed for {category_label}: {exc}. Falling back to RSS.")

    for source_name, feed_url in feeds:
        try:
            candidates = fetch_rss_articles(source_name, feed_url)
            for article in candidates:
                if not is_duplicate_article(article, seen_across_categories + selected):
                    selected.append(article)
                    if len(selected) >= NEWS_PER_CATEGORY:
                        return selected
        except AgentError as exc:
            log("NEWS", f"{category_label} feed warning ({source_name}): {exc}")

    return selected


def fetch_news():
    """Retrieve top 2 international and top 2 Indian news headlines without duplicates."""
    international = collect_category_news("International", INTERNATIONAL_FEEDS, "world", [])
    indian = collect_category_news("India", INDIAN_FEEDS, "india", international)

    if not international and not indian:
        raise AgentError("Unable to retrieve any news articles from configured feeds.")
    return {"international": international, "india": indian}


def render_news_cards(articles):
    if not articles:
        return (
            '<p style="margin:8px 0;color:#64748b;font-size:14px;">'
            "No recent articles were available at this time.</p>"
        )
    cards = []
    for idx, item in enumerate(articles, start=1):
        cards.append(
            f'<div style="border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;'
            f'margin-bottom:12px;background:#ffffff;">'
            f'<div style="font-size:12px;color:#475569;margin-bottom:6px;">'
            f'<span style="display:inline-block;background:#eff6ff;color:#1d4ed8;font-weight:600;'
            f'padding:2px 8px;border-radius:999px;margin-right:8px;">#{idx} {escape(item["source"])}</span>'
            f'<span>{escape(item["published"])}</span>'
            f'</div>'
            f'<div style="font-size:16px;font-weight:700;line-height:1.35;margin-bottom:6px;">'
            f'<a href="{escape(item["url"])}" style="color:#0f172a;text-decoration:none;">'
            f'{escape(item["title"])}</a>'
            f'</div>'
            f'<p style="margin:0 0 8px 0;font-size:14px;line-height:1.5;color:#334155;">'
            f'{escape(item["summary"])}</p>'
            f'<a href="{escape(item["url"])}" style="font-size:13px;font-weight:600;color:#2563eb;'
            f'text-decoration:none;">Read full article &rarr;</a>'
            f'</div>'
        )
    return "".join(cards)


def build_email(weather, recommendations, news):
    """Build combined plain-text + mobile-friendly HTML email."""
    now = weather["current"]
    today = weather["today"]
    evening = weather["evening"]
    observed = weather["observed"]

    subject = f"Daily Weather & News Brief — {observed:%d %b %Y} ({PLACE_NAME.split(',')[0]})"

    # Plain-text fallback
    lines = [
        f"DAILY WEATHER & NEWS BRIEF — {observed:%A, %d %B %Y}",
        f"Location: {PLACE_NAME} ({LATITUDE:.4f}, {LONGITUDE:.4f})",
        "",
        "A. WEATHER REPORT",
        f"- Condition: {describe(now)}",
        f"- Current Temperature: {now['temperature_2m']:.1f}°C (Feels like {now['apparent_temperature']:.1f}°C)",
        f"- Max / Min Temperature: {today['temp_max']:.1f}°C / {today['temp_min']:.1f}°C",
        f"- Rain Probability: {weather['current_rain_prob']}% now | {int(round(today['rain_prob_max']))}% daily max",
        f"- Humidity: {now['relative_humidity_2m']}%",
        f"- Wind Speed: {now['wind_speed_10m']} km/h",
        (
            f"- {evening['label']}: {evening['condition']}, "
            f"{evening['temp_min']:.1f}°C–{evening['temp_max']:.1f}°C, "
            f"{evening['rain_prob']}% rain chance ({evening['precip_mm']} mm)"
        ),
        "",
        "B. WEATHER RECOMMENDATIONS",
    ]
    for rec in recommendations:
        lines.append(f"- {rec['question']} {rec['answer']} — {rec['reason']}")

    for heading, items in (("C. TOP 2 INTERNATIONAL NEWS", news["international"]),
                           ("D. TOP 2 INDIAN NEWS", news["india"])):
        lines.extend(["", heading])
        if not items:
            lines.append("- No recent articles available.")
        for idx, item in enumerate(items, start=1):
            lines.append(f"{idx}. {item['title']} ({item['source']} | {item['published']})")
            lines.append(f"   {item['summary']}")
            lines.append(f"   Link: {item['url']}")

    lines.extend(["", "Weather data: Open-Meteo | Sent automatically via Daily Weather & News Assistant."])

    # HTML body
    weather_rows = [
        ("Condition", describe(now)),
        ("Current Temperature", f"{now['temperature_2m']:.1f}°C (Feels like {now['apparent_temperature']:.1f}°C)"),
        ("Max / Min Temperature", f"{today['temp_max']:.1f}°C / {today['temp_min']:.1f}°C"),
        ("Rain Probability", f"{weather['current_rain_prob']}% current hour · {int(round(today['rain_prob_max']))}% today max"),
        ("Humidity", f"{now['relative_humidity_2m']}%"),
        ("Wind Speed", f"{now['wind_speed_10m']} km/h (gusts {now['wind_gusts_10m']} km/h)"),
        (
            evening["label"],
            f"{evening['condition']} · {evening['temp_min']:.1f}°C–{evening['temp_max']:.1f}°C · "
            f"{evening['rain_prob']}% rain chance ({evening['precip_mm']} mm)",
        ),
    ]
    weather_table_rows = "".join(
        f'<tr>'
        f'<td style="padding:9px 12px;border-bottom:1px solid #e2e8f0;color:#475569;font-size:13px;'
        f'font-weight:600;width:42%;vertical-align:top;">{escape(label)}</td>'
        f'<td style="padding:9px 12px;border-bottom:1px solid #e2e8f0;color:#0f172a;font-size:14px;'
        f'vertical-align:top;">{escape(val)}</td>'
        f'</tr>'
        for label, val in weather_rows
    )

    rec_cards = []
    for rec in recommendations:
        is_yes = rec["answer"] == "YES"
        badge_bg = "#fef3c7" if is_yes else "#dcfce7"
        badge_fg = "#92400e" if is_yes else "#166534"
        rec_cards.append(
            f'<div style="border:1px solid #e2e8f0;border-radius:10px;padding:12px 14px;'
            f'margin-bottom:10px;background:#ffffff;">'
            f'<div style="margin-bottom:4px;">'
            f'<span style="display:inline-block;background:{badge_bg};color:{badge_fg};'
            f'font-weight:700;font-size:12px;padding:2px 10px;border-radius:999px;margin-right:8px;">'
            f'{rec["answer"]}</span>'
            f'<span style="font-size:14px;font-weight:700;color:#0f172a;">{escape(rec["question"])}</span>'
            f'</div>'
            f'<div style="font-size:13px;color:#334155;line-height:1.45;">{escape(rec["reason"])}</div>'
            f'</div>'
        )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{escape(subject)}</title>
</head>
<body style="margin:0;padding:0;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
  <div style="max-width:640px;margin:0 auto;padding:16px 12px;">
    <div style="background:linear-gradient(135deg,#0f172a,#1e3a8a);color:#ffffff;border-radius:14px;padding:20px 22px;margin-bottom:16px;">
      <div style="font-size:12px;letter-spacing:0.06em;text-transform:uppercase;color:#93c5fd;font-weight:700;">
        Daily Weather &amp; News Brief
      </div>
      <h1 style="margin:6px 0 4px 0;font-size:22px;line-height:1.25;">{escape(PLACE_NAME)}</h1>
      <div style="font-size:13px;color:#cbd5e1;">
        {escape(observed.strftime("%A, %d %B %Y · Updated %I:%M %p IST"))}
      </div>
    </div>

    <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:14px;padding:18px;margin-bottom:16px;">
      <h2 style="margin:0 0 12px 0;font-size:16px;color:#0f172a;">A. Weather Report</h2>
      <table style="width:100%;border-collapse:collapse;background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;">
        {weather_table_rows}
      </table>
    </div>

    <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:14px;padding:18px;margin-bottom:16px;">
      <h2 style="margin:0 0 12px 0;font-size:16px;color:#0f172a;">B. Weather Recommendations</h2>
      {"".join(rec_cards)}
    </div>

    <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:14px;padding:18px;margin-bottom:16px;">
      <h2 style="margin:0 0 12px 0;font-size:16px;color:#0f172a;">C. Top 2 International News</h2>
      {render_news_cards(news["international"])}
    </div>

    <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:14px;padding:18px;margin-bottom:16px;">
      <h2 style="margin:0 0 12px 0;font-size:16px;color:#0f172a;">D. Top 2 Indian News</h2>
      {render_news_cards(news["india"])}
    </div>

    <div style="text-align:center;font-size:12px;color:#64748b;padding:8px 4px;">
      Weather data by Open-Meteo &middot; Automated Daily Weather &amp; News Assistant
    </div>
  </div>
</body>
</html>"""

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = GMAIL_ADDRESS
    message["To"] = GMAIL_ADDRESS
    message.set_content("\n".join(lines))
    message.add_alternative(html, subtype="html")
    return message, html


def already_sent_today():
    """Return True if a report has already been sent for today's IST date."""
    today_ist = datetime.now(IST).strftime("%Y-%m-%d")
    if not os.path.isfile(STATE_FILE):
        return False
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        return state.get("last_sent_date") == today_ist
    except (OSError, ValueError):
        return False


def mark_sent_today(subject):
    """Persist today's IST date after confirmed SMTP acceptance to prevent duplicates."""
    today_ist = datetime.now(IST).strftime("%Y-%m-%d")
    payload = {
        "last_sent_date": today_ist,
        "sent_at": datetime.now(IST).isoformat(),
        "subject": subject,
    }
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)


def send_email(message):
    """Send email via Gmail SMTP SSL; never retry after message acceptance."""
    for attempt in range(1, 4):
        try:
            with smtplib.SMTP_SSL(
                "smtp.gmail.com",
                465,
                timeout=30,
                context=ssl.create_default_context(),
            ) as smtp:
                smtp.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD.replace(" ", ""))
                smtp.send_message(message)
            return
        except smtplib.SMTPAuthenticationError as exc:
            raise AgentError("Gmail rejected login. Verify GMAIL_ADDRESS and 16-character App Password.") from exc
        except smtplib.SMTPRecipientsRefused as exc:
            raise AgentError(f"Gmail refused recipient address: {GMAIL_ADDRESS}") from exc
        except (smtplib.SMTPException, OSError) as exc:
            if attempt == 3:
                raise AgentError(f"Email delivery failed after 3 attempts: {exc}") from exc
            log("EMAIL", f"SMTP transient error ({exc}); retrying ({attempt + 1}/3)...")
            time.sleep(10 * attempt)


def parse_args():
    parser = argparse.ArgumentParser(description="Automated Daily Weather & News Email Assistant")
    parser.add_argument("--dry-run", action="store_true", help="Fetch weather/news and build email without sending")
    parser.add_argument("--force", action="store_true", help="Send email even if today's report was already sent")
    parser.add_argument("--save-preview", metavar="PATH", help="Optional path to save the generated HTML email")
    return parser.parse_args()


def main():
    args = parse_args()
    log("START", f"Daily Weather & News Assistant ({PLACE_NAME})")

    try:
        validate_config(require_email=not args.dry_run)

        if not args.dry_run and not args.force and already_sent_today():
            today_ist = datetime.now(IST).strftime("%Y-%m-%d")
            log("SKIP", f"Digest for {today_ist} already sent. Use --force to send again.")
            return 0

        log("WEATHER", f"Fetching Open-Meteo forecast for {LATITUDE}, {LONGITUDE}...")
        weather = fetch_weather()
        now = weather["current"]
        log(
            "WEATHER",
            f"{describe(now)}, {now['temperature_2m']:.1f}°C "
            f"(min {weather['today']['temp_min']:.1f}°C / max {weather['today']['temp_max']:.1f}°C), "
            f"humidity {now['relative_humidity_2m']}%, wind {now['wind_speed_10m']} km/h",
        )

        recommendations = build_weather_recommendations(weather)
        for rec in recommendations:
            log("ADVICE", f"{rec['question']} -> {rec['answer']} ({rec['reason']})")

        log("NEWS", "Retrieving top 2 international and top 2 Indian news headlines...")
        news = fetch_news()
        log(
            "NEWS",
            f"Fetched {len(news['international'])} international and {len(news['india'])} Indian stories.",
        )

        message, html = build_email(weather, recommendations, news)
        if args.save_preview:
            with open(args.save_preview, "w", encoding="utf-8") as preview_file:
                preview_file.write(html)
            log("PREVIEW", f"Saved HTML preview to {args.save_preview}")

        if args.dry_run:
            log("DRY-RUN", f"Email generated cleanly: {message['Subject']} (not sent)")
            return 0

        log("EMAIL", f"Sending report to {GMAIL_ADDRESS}...")
        send_email(message)
        mark_sent_today(message["Subject"])
        log("SUCCESS", f"Daily digest delivered to {GMAIL_ADDRESS}")
        return 0
    except AgentError as exc:
        log("ERROR", str(exc))
        return 1
    except Exception as exc:
        log("ERROR", f"Unexpected {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
