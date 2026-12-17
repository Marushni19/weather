#!/usr/bin/env python3
"""AI Weather and Travel Advisory Email Agent.

Install:  pip install requests
Run:      python app.py          (scheduled mode)
          python app.py --now    (send one report immediately, then exit)
"""
import json
import math
import os
import getpass
import smtplib
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from html import escape

try:
    import requests
except ImportError:
    sys.exit("Missing dependency. Run: pip install requests")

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
# CONFIGURATION  (environment variables override the defaults)
# =============================================================
LATITUDE = float(os.getenv("LATITUDE", "25.2985"))
LONGITUDE = float(os.getenv("LONGITUDE", "91.5823"))

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")

GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "")   # Gmail App Password
RECIPIENT_EMAIL = os.getenv("RECIPIENT_EMAIL", "")

SCHEDULE_TIME = os.getenv("SCHEDULE_TIME", "10:47")   # 24-hour HH:MM, local time
FORECAST_HOURS = 15       # hours ahead to analyse (1 to 24)
# =============================================================

GRACE_MINUTES = 60        # still send if the computer wakes up this late
# field: (minimum, maximum)
LIMITS = {
    "temperature_2m": (-90, 60), "apparent_temperature": (-100, 75),
    "relative_humidity_2m": (0, 100), "precipitation": (0, 500),
    "wind_speed_10m": (0, 450), "wind_gusts_10m": (0, 500),
    "weather_code": (0, 99), "precipitation_probability": (0, 100),
}
CURRENT_FIELDS = [k for k in LIMITS if k != "precipitation_probability"]


class AgentError(Exception):
    """A failure that must stop the current report."""


def log(section, message):
    print(f"[{datetime.now():%H:%M:%S}] {section:<10} {message}", flush=True)


def validate_config():
    problems = []
    for name in ("GROQ_API_KEY", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "RECIPIENT_EMAIL"):
        if not globals()[name].strip():
            problems.append(f"{name} is not set")
    if not 1 <= FORECAST_HOURS <= 24:
        problems.append("FORECAST_HOURS must be between 1 and 24")
    if problems:
        raise AgentError("Configuration:\n  - " + "\n  - ".join(problems))


def request_json(method, url, service, **kwargs):
    """HTTP request with retries for temporary failures."""
    for attempt in range(1, 4):
        try:
            response = requests.request(method, url, timeout=30, **kwargs)
            if response.status_code in (401, 403):
                raise AgentError(f"{service}: access denied. Check the API key and permissions.")
            if response.status_code == 429 or response.status_code >= 500:
                error = f"HTTP {response.status_code}"
            elif not response.ok:
                raise AgentError(f"{service}: HTTP {response.status_code}: {response.text[:300]}")
            else:
                return response.json()
        except (requests.RequestException, ValueError) as exc:
            error = type(exc).__name__
        if attempt < 3:
            log("RETRY", f"{service}: {error}. Attempt {attempt + 1} of 3")
            time.sleep(10 * attempt)
    raise AgentError(f"{service} unavailable after 3 attempts ({error}).")


def location_name():
    """Reverse geocode with OpenStreetMap. Cosmetic only, so failure is not fatal."""
    try:
        response = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"lat": LATITUDE, "lon": LONGITUDE, "format": "jsonv2",
                    "zoom": 16, "accept-language": "en"},
            headers={"User-Agent": f"weather-agent/1.0 ({GMAIL_ADDRESS})"},
            timeout=20,
        )
        response.raise_for_status()
        return response.json()["display_name"]
    except (requests.RequestException, ValueError, KeyError):
        log("LOCATION", "Place name unavailable; using coordinates.")
        return f"{LATITUDE:.5f}, {LONGITUDE:.5f}"


def check(record, fields, label):
    for field in fields:
        value = record.get(field)
        low, high = LIMITS[field]
        if not isinstance(value, (int, float)) or not low <= value <= high:
            raise AgentError(f"Weather data missing or invalid: {label} {field} = {value!r}")


def fetch_weather():
    data = request_json(
        "GET", "https://api.open-meteo.com/v1/forecast", "Open-Meteo",
        params={
            "latitude": LATITUDE, "longitude": LONGITUDE,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,wind_speed_10m,wind_gusts_10m,weather_code",
            "hourly": "temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,precipitation_probability,wind_speed_10m,wind_gusts_10m,weather_code",
            "forecast_hours": max(FORECAST_HOURS, 24), "timezone": "auto", "wind_speed_unit": "kmh",
        },
    )
    try:
        current, hourly = data["current"], data["hourly"]
        times = hourly["time"]
        offset = timezone(timedelta(seconds=data["utc_offset_seconds"]))
        observed = datetime.fromisoformat(current["time"]).replace(tzinfo=offset)

        def normalize(point, index=None):
            def value(field):
                return point[field] if index is None else point[field][index]
            return {
                "time": datetime.fromisoformat(point["time"] if index is None else times[index]).replace(tzinfo=offset).isoformat(),
                "temperature_2m": value("temperature_2m"),
                "apparent_temperature": value("apparent_temperature"),
                "relative_humidity_2m": value("relative_humidity_2m"),
                "precipitation": value("precipitation"),
                "wind_speed_10m": value("wind_speed_10m"),
                "wind_gusts_10m": value("wind_gusts_10m"),
                "weather_code": value("weather_code"),
                "precipitation_probability": value("precipitation_probability") if "precipitation_probability" in point else 0,
            }

        now = normalize(current)
        rows = [normalize(hourly, i) for i in range(min(FORECAST_HOURS, len(times)))]
        grid = (data["latitude"], data["longitude"])
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise AgentError(f"Open-Meteo returned incomplete data ({exc!r}).") from exc

    if abs(datetime.now(timezone.utc) - observed) > timedelta(hours=2):
        raise AgentError("Weather data is stale. Check this computer's clock.")
    check(now, CURRENT_FIELDS, "current")
    if len(rows) < FORECAST_HOURS:
        raise AgentError("Open-Meteo returned too few hourly forecast entries.")
    for row in rows:
        check(row, LIMITS, row["time"])
    return {"observed": observed, "current": now, "hours": rows, "grid": grid}


def risk_flags(weather):
    """Facts computed in Python, used to reject unsafe LLM answers."""
    points = [weather["current"], *weather["hours"]]
    codes = {int(p["weather_code"]) for p in points}
    return {
        "rain_likely": any(p.get("precipitation_probability", 0) >= 60 or p["precipitation"] >= 0.5
                           for p in points),
        "thunderstorm": any(code in {95, 96, 99} for code in codes),
        "strong_wind": any(p["wind_gusts_10m"] >= 50 for p in points),
        "heat": any(p["apparent_temperature"] >= 38 for p in points),
        "cold": any(p["apparent_temperature"] <= 10 for p in points),
    }


def describe(point):
    code = int(point.get("weather_code", -1))
    descriptions = {
        0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
        45: "Fog", 48: "Depositing rime fog", 51: "Light drizzle", 53: "Moderate drizzle",
        55: "Dense drizzle", 56: "Light freezing drizzle", 57: "Dense freezing drizzle",
        61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain", 66: "Light freezing rain",
        67: "Heavy freezing rain", 71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow",
        77: "Snow grains", 80: "Slight rain showers", 81: "Moderate rain showers",
        82: "Violent rain showers", 85: "Slight snow showers", 86: "Heavy snow showers",
        95: "Thunderstorm", 96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail",
    }
    return descriptions.get(code, "Unknown conditions")


def validate_advice(advice, flags):
    allowed = {"umbrella": {"Yes", "No"},
               "bike": {"Suitable", "Use caution", "Not advised"},
               "car": {"Preferred", "Optional", "Use caution"}}
    for key, choices in allowed.items():
        item = advice[key]
        if item["verdict"] not in choices or not isinstance(item["reason"], str):
            raise ValueError(f"invalid '{key}' entry")
    for key in ("evening_rain", "clothing", "summary"):
        if not isinstance(advice[key], str) or not advice[key].strip():
            raise ValueError(f"'{key}' is empty")
    tips = advice["precautions"]
    if not isinstance(tips, list) or not tips or not all(isinstance(t, str) for t in tips):
        raise ValueError("'precautions' must be a list of strings")
    text = " ".join([advice["summary"], advice["clothing"], advice["evening_rain"], *tips,
                     *(advice[k]["reason"] for k in allowed)])
    if any(ch.isdigit() for ch in text):
        raise ValueError("text must not contain numbers")
    if flags["rain_likely"] and advice["umbrella"]["verdict"] != "Yes":
        raise ValueError("rain is likely, so umbrella must be Yes")
    if flags["thunderstorm"] and advice["bike"]["verdict"] != "Not advised":
        raise ValueError("thunderstorm forecast, so bike must be Not advised")


def analyse(weather):
    flags = risk_flags(weather)
    facts = {
        "current": {**weather["current"], "condition": describe(weather["current"])},
        "hourly_forecast": [{**h, "condition": describe(h)} for h in weather["hours"]],
        "computed_risks": flags,
        "units": "Celsius, km/h, mm, percent; times are local to the location",
    }
    system = (
        "You are a travel weather advisor. Use ONLY the supplied data. Never invent "
        "conditions, traffic, flooding or official warnings. Be brief and direct. "
        "Write NO digits in any text; numbers are shown separately. Evening means "
        "17:00 to 21:00; if the data does not cover it, say so. Return only JSON: "
        '{"summary": str, "umbrella": {"verdict": "Yes|No", "reason": str}, '
        '"bike": {"verdict": "Suitable|Use caution|Not advised", "reason": str}, '
        '"car": {"verdict": "Preferred|Optional|Use caution", "reason": str}, '
        '"evening_rain": str, "clothing": str, "precautions": [str]}'
    )
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": json.dumps(facts)}]
    error = None
    for attempt in range(3):
        reply = request_json(
            "POST", "https://api.groq.com/openai/v1/chat/completions", "Groq",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            json={"model": GROQ_MODEL, "messages": messages, "temperature": 0.2,
                  "max_completion_tokens": 3000, "reasoning_effort": "low",
                  "response_format": {"type": "json_object"}},
        )
        try:
            advice = json.loads(reply["choices"][0]["message"]["content"])
            validate_advice(advice, flags)
            return advice
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            error = exc
            log("LLM", f"Rejected response: {exc}")
            messages[0]["content"] = f"{system} Your last answer was rejected: {exc}."
    raise AgentError(f"Groq did not return a valid analysis: {error}")


def table(title, rows, header=False):
    cell = "border:1px solid #d9dde1;padding:6px 10px;text-align:left;vertical-align:top;"
    body = ""
    for n, row in enumerate(rows):
        tag = "th" if header and n == 0 else "td"
        style = cell + ("background:#f3f4f5;" if tag == "th" else "")
        body += "<tr>" + "".join(f'<{tag} style="{style}">{escape(str(v))}</{tag}>' for v in row) + "</tr>"
    return (f'<h3 style="font-size:15px;margin:20px 0 8px">{escape(title)}</h3>'
            f'<table style="border-collapse:collapse;width:100%">{body}</table>')


def build_email(place, weather, advice):
    now, seen = weather["current"], weather["observed"]
    lat, lon = weather["grid"]
    sections = [
        ("Location and date", [("Location", place),
                               ("Coordinates", f"{LATITUDE}, {LONGITUDE}"),
                               ("Forecast grid point", f"{lat:.4f}, {lon:.4f}"),
                               ("Data time (local)", f"{seen:%d %B %Y, %H:%M}")], False),
        ("Current weather", [("Condition", describe(now)),
                             ("Temperature", f"{now['temperature_2m']} °C"),
                             ("Feels like", f"{now['apparent_temperature']} °C"),
                             ("Humidity", f"{now['relative_humidity_2m']}%"),
                             ("Rain probability (this hour)",
                              f"{weather['hours'][0]['precipitation_probability']}%"),
                             ("Precipitation", f"{now['precipitation']} mm"),
                             ("Wind / gusts",
                              f"{now['wind_speed_10m']} / {now['wind_gusts_10m']} km/h")], False),
        (f"Next {len(weather['hours'])} hours",
         [("Time", "Condition", "Temp °C", "Rain %", "Rain mm", "Wind km/h")]
         + [(datetime.fromisoformat(h["time"]).strftime("%H:%M"), describe(h), h["temperature_2m"], h["precipitation_probability"],
             h["precipitation"], h["wind_speed_10m"]) for h in weather["hours"]], True),
        ("Travel recommendations",
         [("Question", "Advice", "Reason")]
         + [(label, advice[k]["verdict"], advice[k]["reason"]) for label, k in
            (("Carry an umbrella", "umbrella"), ("Travel by bike", "bike"), ("Travel by car", "car"))],
         True),
        ("Practical suggestions", [("Summary", advice["summary"]),
                                   ("Evening rain", advice["evening_rain"]),
                                   ("What to wear", advice["clothing"])]
         + [("Precaution", tip) for tip in advice["precautions"]], False),
    ]
    message = EmailMessage()
    message["Subject"] = f"Weather and travel advisory, {seen:%d %b %Y}"
    message["From"] = GMAIL_ADDRESS
    message["To"] = RECIPIENT_EMAIL
    footer = "Weather data: OpenWeather. Place name: OpenStreetMap contributors."
    message.set_content("\n\n".join(
        title + "\n" + "\n".join(" | ".join(map(str, r)) for r in rows)
        for title, rows, _ in sections) + "\n\n" + footer)
    message.add_alternative(
        '<html><body style="font-family:Arial,sans-serif;font-size:14px;color:#33383d;max-width:680px">'
        + "".join(table(*s) for s in sections)
        + f'<p style="font-size:12px;color:#6b7178">{footer}</p></body></html>', subtype="html")
    return message


def send_email(message):
    for attempt in range(1, 4):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30,
                                  context=ssl.create_default_context()) as smtp:
                smtp.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD.replace(" ", ""))
                smtp.send_message(message)
            return
        except smtplib.SMTPAuthenticationError as exc:
            raise AgentError("Gmail rejected the login. Use a 16-character App Password.") from exc
        except smtplib.SMTPRecipientsRefused as exc:
            raise AgentError(f"Gmail refused the recipient: {RECIPIENT_EMAIL}") from exc
        except (smtplib.SMTPException, OSError) as exc:
            if attempt == 3:
                raise AgentError(f"Email delivery failed: {exc}") from exc
            log("EMAIL", f"Delivery problem, retrying: {exc}")
            time.sleep(15 * attempt)


def run_report(place, send=True):
    try:
        log("WEATHER", "Retrieving data...")
        weather = fetch_weather()
        now = weather["current"]
        log("WEATHER", f"{describe(now)}, {now['temperature_2m']} °C (feels {now['apparent_temperature']}), "
                       f"humidity {now['relative_humidity_2m']}%, wind {now['wind_speed_10m']} km/h")
        log("LLM", f"Analysing with {GROQ_MODEL}...")
        advice = analyse(weather)
        log("ADVICE", advice["summary"])
        for key in ("umbrella", "bike", "car"):
            log("ADVICE", f"{key.title()}: {advice[key]['verdict']}. {advice[key]['reason']}")
        if send:
            log("EMAIL", "Generating report...")
            message = build_email(place, weather, advice)
            send_email(message)
            log("EMAIL", f"Accepted by Gmail for delivery to {RECIPIENT_EMAIL}")
        else:
            log("PREVIEW", "Analysis complete; no email was sent.")
            print(json.dumps(advice, indent=2, ensure_ascii=False))
        return True
    except AgentError as exc:
        log("ERROR", str(exc))
    except Exception as exc:  # keep the scheduler alive
        log("ERROR", f"Unexpected {type(exc).__name__}: {exc}")
    log("ERROR", "No report was sent.")
    return False


def next_run_after(moment, clock):
    target = moment.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
    return target if target > moment else target + timedelta(days=1)


def save_settings():
    settings = {
        "RECIPIENT_EMAIL": RECIPIENT_EMAIL,
        "SCHEDULE_TIME": SCHEDULE_TIME,
        "GROQ_MODEL": GROQ_MODEL,
    }
    with open(".weather_agent_settings.json", "w", encoding="utf-8") as settings_file:
        json.dump(settings, settings_file, indent=2)


def load_settings():
    global RECIPIENT_EMAIL, SCHEDULE_TIME, GROQ_MODEL
    try:
        with open(".weather_agent_settings.json", encoding="utf-8") as settings_file:
            settings = json.load(settings_file)
        RECIPIENT_EMAIL = settings.get("RECIPIENT_EMAIL", RECIPIENT_EMAIL)
        SCHEDULE_TIME = settings.get("SCHEDULE_TIME", SCHEDULE_TIME)
        GROQ_MODEL = settings.get("GROQ_MODEL", GROQ_MODEL)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        log("CONFIG", f"Could not read saved settings: {exc}")


def test_gmail_login():
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20,
                              context=ssl.create_default_context()) as smtp:
            smtp.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD.replace(" ", ""))
        print("Gmail login succeeded.")
    except (smtplib.SMTPException, OSError) as exc:
        print(f"Gmail login failed: {exc}")


def check_groq_models():
    try:
        result = request_json("GET", "https://api.groq.com/openai/v1/models", "Groq",
                              headers={"Authorization": f"Bearer {GROQ_API_KEY}"})
        models = [item.get("id", "") for item in result.get("data", [])]
        print("Groq models:")
        for model in models:
            print(f"  {model}{'  <-- configured' if model == GROQ_MODEL else ''}")
        if GROQ_MODEL not in models:
            print(f"Configured model {GROQ_MODEL!r} was not listed.")
    except AgentError as exc:
        print(f"Groq model check failed: {exc}")


def main():
    print("AI Weather and Travel Advisory Agent\n" + "-" * 36)
    global SCHEDULE_TIME, RECIPIENT_EMAIL
    load_settings()
    if "--now" not in sys.argv and "--preview" not in sys.argv:
        print("\nWEATHER AGENT\nOpen-Meteo -> Groq AI -> Gmail")
        print("1  Send weather report now\n2  Preview report (no e-mail)\n3  Start scheduler\n4  Check Groq models\n5  Test Gmail login\n6  Change schedule\n7  Edit recipients\n8  Show settings\n9  Exit")
        try:
            choice = input("Select an option: ").strip()
        except EOFError:
            print("Run `python app.py` in an interactive terminal and enter a menu number.")
            return 1
        if choice == "9":
            return 0
        if choice == "6":
            entered_time = input(f"Enter daily trigger time HH:MM (current {SCHEDULE_TIME}): ").strip()
            try:
                datetime.strptime(entered_time, "%H:%M")
            except ValueError:
                print("Invalid time. Use 24-hour HH:MM, for example 07:30.")
                return 1
            SCHEDULE_TIME = entered_time
            save_settings()
            print(f"Trigger schedule set to {SCHEDULE_TIME} for this run.")
            return 0
        if choice == "4":
            check_groq_models()
            return main()
        if choice == "5":
            test_gmail_login()
            return main()
        if choice == "7":
            new_recipient = input(f"Recipient email (current {RECIPIENT_EMAIL}): ").strip()
            if "@" not in new_recipient:
                print("Enter a valid email address.")
                return 1
            os.environ["RECIPIENT_EMAIL"] = new_recipient
            RECIPIENT_EMAIL = new_recipient
            save_settings()
            print(f"Recipient set to {new_recipient} for this run.")
            return main()
        if choice == "8":
            print(f"Location: Mawsynram, Meghalaya ({LATITUDE}, {LONGITUDE})\nModel: {GROQ_MODEL}\nSchedule: {SCHEDULE_TIME}\nFrom: {GMAIL_ADDRESS}\nTo: {RECIPIENT_EMAIL}")
            return main()
        if choice not in {"1", "2", "3"}:
            print("Choose an option from 1 to 9.")
            return 1
        if choice == "1":
            sys.argv.append("--now")
        elif choice == "2":
            sys.argv.append("--preview")
    try:
        if not GROQ_API_KEY:
            os.environ["GROQ_API_KEY"] = getpass.getpass("Enter Groq API key (input hidden): ").strip()
            globals()["GROQ_API_KEY"] = os.environ["GROQ_API_KEY"]
        if not GMAIL_APP_PASSWORD:
            os.environ["GMAIL_APP_PASSWORD"] = getpass.getpass("Enter Gmail App Password (input hidden): ").strip()
            globals()["GMAIL_APP_PASSWORD"] = os.environ["GMAIL_APP_PASSWORD"]
    except EOFError:
        log("ERROR", "Credentials must be entered in an interactive terminal.")
        return 1
    try:
        try:
            clock = datetime.strptime(SCHEDULE_TIME, "%H:%M")
        except ValueError:
            raise AgentError(f"SCHEDULE_TIME must be HH:MM, got {SCHEDULE_TIME!r}")
    except AgentError as exc:
        log("ERROR", str(exc))
        return 1

    place = "Mawsynram, Meghalaya"
    try:
        for name, value, limit in (("LATITUDE", LATITUDE, 90), ("LONGITUDE", LONGITUDE, 180)):
            if not math.isfinite(value) or abs(value) > limit:
                raise AgentError(f"{name} is outside its valid range.")
        validate_config()
    except AgentError as exc:
        log("ERROR", str(exc))
        return 1
    log("LOCATION", f"{place} ({LATITUDE}, {LONGITUDE})")
    if "--now" in sys.argv:
        return 0 if run_report(place) else 1

    if "--preview" in sys.argv:
        return 0 if run_report(place, send=False) else 1

    target = next_run_after(datetime.now(), clock)
    log("SCHEDULE", f"Next run: {target:%A %d %B %Y, %H:%M}. Press Ctrl+C to stop.")
    while True:
        now = datetime.now()
        if now >= target:
            if now - target <= timedelta(minutes=GRACE_MINUTES):
                run_report(place)
            else:
                log("SCHEDULE", "Scheduled time was missed by too long; skipping.")
            target = next_run_after(datetime.now(), clock)
            log("SCHEDULE", f"Next run: {target:%A %d %B %Y, %H:%M}")
        time.sleep(20)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nStopped.")