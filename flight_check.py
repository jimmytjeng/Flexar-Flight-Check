from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import os
import re
from icalendar import Calendar
import requests

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID", "YOUR_CHAT_ID")
ICS_URL = os.getenv("ICS_URL", "YOUR_SECRET_ICAL_URL")

RATES_PER_MIN = {
    "saver": 0.50,
    "weekday": 0.60,
    "weekend": 0.80,
}

DEFAULT_RENTAL_MINUTES = 35
FREE_MINUTES = 5
PLATFORM_FEE = 0.99
EXTRA_SURCHARGES = 0.99
LEAD_MINUTES_BEFORE_EVENT = 75

MIN_MINUTES_BEFORE = 15
MAX_MINUTES_BEFORE = 180  # Triggers roughly between 15 and 180 minutes before event
FORCE_SEND = os.getenv("FORCE_SEND", "false").lower() == "true"

STATE_DIR = Path(".cache_state")
SENT_FILE = STATE_DIR / "sent_flights.txt"
OVERRIDE_FILE = STATE_DIR / "flight_overrides.json"


def has_already_sent(flight_key: str) -> bool:
    if not SENT_FILE.exists():
        return False
    sent_entries = {
        line.strip()
        for line in SENT_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    return flight_key in sent_entries


def record_sent(flight_key: str) -> None:
    SENT_FILE.parent.mkdir(parents=True, exist_ok=True)
    existing = []
    if SENT_FILE.exists():
        existing = [
            line.strip()
            for line in SENT_FILE.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    if flight_key not in existing:
        existing.append(flight_key)
    # Keep only the most recent 50 flight keys so the state file stays tiny
    SENT_FILE.write_text("\n".join(existing[-50:]) + "\n", encoding="utf-8")


def load_override_state() -> dict:
    if not OVERRIDE_FILE.exists():
        return {"last_update_id": 0, "overrides": {}}
    try:
        data = json.loads(OVERRIDE_FILE.read_text(encoding="utf-8"))
        return {
            "last_update_id": int(data.get("last_update_id", 0)),
            "overrides": dict(data.get("overrides", {})),
        }
    except (json.JSONDecodeError, ValueError, TypeError):
        return {"last_update_id": 0, "overrides": {}}


def save_override_state(state: dict) -> None:
    OVERRIDE_FILE.parent.mkdir(parents=True, exist_ok=True)
    # Keep at most the 30 most recent flight overrides
    overrides = dict(list(state["overrides"].items())[-30:])
    payload = {
        "last_update_id": state["last_update_id"],
        "overrides": overrides,
    }
    OVERRIDE_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def process_telegram_commands(
    bot_token: str,
    chat_id: str,
    flight_key: str,
) -> tuple[bool, int | None]:
    state = load_override_state()
    force_now = False

    if bot_token != "YOUR_BOT_TOKEN":
        url = f"https://api.telegram.org/bot{bot_token}/getUpdates"
        params = {"offset": state["last_update_id"] + 1, "timeout": 2}
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        data = resp.json()

        for update in data.get("result", []):
            upd_id = update.get("update_id")
            if isinstance(upd_id, int):
                state["last_update_id"] = max(state["last_update_id"], upd_id)

            message = update.get("message") or update.get("edited_message") or {}
            msg_chat_id = str((message.get("chat") or {}).get("id", ""))
            if msg_chat_id != str(chat_id):
                continue

            text = (message.get("text") or "").strip().lower()
            # Matches /next, /nextflight, /next 90, /pickup 90, or /cmd@botname 90
            match = re.match(r"^/(next(?:flight)?|pickup)(?:@\w+)?(?:\s+(\d+))?$", text)
            if not match:
                continue

            cmd, mins_str = match.group(1), match.group(2)
            if mins_str is not None:
                mins_val = int(mins_str)
                if 10 <= mins_val <= 240:
                    state["overrides"][flight_key] = mins_val
                    print(f"Saved pickup lead override for {flight_key}: {mins_val}m")
                else:
                    print(f"Ignored out-of-range pickup minutes ({mins_val}); use 10-240.")

            if cmd.startswith("next"):
                force_now = True

        save_override_state(state)

    override_mins = state["overrides"].get(flight_key)
    return force_now, int(override_mins) if override_mins is not None else None


def get_next_sin_flight(ics_url: str) -> tuple[datetime, str] | None:
    resp = requests.get(ics_url, timeout=15)
    resp.raise_for_status()

    cal = Calendar.from_ical(resp.content)
    now_utc = datetime.now(timezone.utc)
    flights = []

    for component in cal.walk("VEVENT"):
        summary = str(component.get("SUMMARY", "")).strip()
        dtstart = component.get("DTSTART")
        if not dtstart:
            continue

        start_val = dtstart.dt
        if not isinstance(start_val, datetime):
            continue

        start_dt = start_val if start_val.tzinfo else start_val.replace(tzinfo=timezone.utc)
        if start_dt < now_utc:
            continue

        if re.search(r"\bSIN-[A-Z]{3}\b", summary):
            # Convert to local system timezone (ensure runner TZ is set to Asia/Singapore)
            local_naive = start_dt.astimezone().replace(tzinfo=None)
            flights.append((local_naive, summary))

    flights.sort(key=lambda item: item[0])
    return flights[0] if flights else None


def get_flexar_tier(start_dt: datetime) -> str:
    weekday = start_dt.weekday()  # 0=Mon .. 4=Fri, 5=Sat, 6=Sun
    hour = start_dt.hour

    if 0 <= hour <= 5:
        return "saver"
    if 6 <= hour <= 8:
        return "weekday" if weekday <= 4 else "saver"
    if hour == 9:
        return "saver"
    if 10 <= hour <= 16:
        return "saver" if weekday <= 4 else "weekend"
    return "weekday" if weekday <= 3 else "weekend"


def estimate_trip(event_dt: datetime, lead_minutes: int = LEAD_MINUTES_BEFORE_EVENT) -> dict:
    pickup_dt = event_dt - timedelta(minutes=lead_minutes)
    tier = get_flexar_tier(pickup_dt)
    billed_minutes = max(0, DEFAULT_RENTAL_MINUTES - FREE_MINUTES)
    rate = RATES_PER_MIN[tier]
    total = round((billed_minutes * rate) + PLATFORM_FEE + EXTRA_SURCHARGES, 2)

    return {
        "pickup_dt": pickup_dt,
        "lead_minutes": lead_minutes,
        "tier": tier,
        "rate_per_min": rate,
        "total": total,
    }


def send_telegram(text: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    resp = requests.post(
        url,
        json={"chat_id": CHAT_ID, "text": text},
        timeout=10,
    )
    resp.raise_for_status()


if __name__ == "__main__":
    next_flight = get_next_sin_flight(ICS_URL)

    if not next_flight:
        print("No upcoming SIN-departing flights found.")
    else:
        flight_dt, summary = next_flight
        flight_key = f"{flight_dt.isoformat()}|{summary}"
        now_local = datetime.now()
        minutes_until = (flight_dt - now_local).total_seconds() / 60.0

        force_now, override_mins = process_telegram_commands(
            BOT_TOKEN,
            CHAT_ID,
            flight_key,
        )
    active_lead = override_mins if override_mins is not None else LEAD_MINUTES_BEFORE_EVENT

    if override_mins is not None:
                window_low = max(10.0, active_lead - 60.0)
                window_high = active_lead + 90.0
    else:
                window_low = float(MIN_MINUTES_BEFORE)
                window_high = float(MAX_MINUTES_BEFORE)
   

in_window = window_low <= minutes_until <= window_high

        already_sent = has_already_sent(flight_key)

        est = estimate_trip(flight_dt, lead_minutes=active_lead)
        lead_note = f"{active_lead}m before (custom)" if override_mins is not None else f"{active_lead}m before"

        msg = (
            f"Next Flight: {summary}\n"
            f"Scheduled: {flight_dt.strftime('%a %d %b %H:%M')} "
            f"(in ~{int(round(minutes_until))}m)\n"
            f"Est. Flexar Pickup: {est['pickup_dt'].strftime('%a %d %b %H:%M')} ({lead_note})\n"
            f"Rate Tier: {est['tier'].title()} (S${est['rate_per_min']:.2f}/min)\n"
            f"Est. Fare ({DEFAULT_RENTAL_MINUTES} min): S${est['total']:.2f}"
        )

        print(msg)

        if FORCE_SEND or force_now or (in_window and not already_sent):
            send_telegram(msg)
            if in_window and not already_sent:
                record_sent(flight_key)
                print("Telegram alert sent and recorded in sent_flights.txt.")
            else:
                print("Telegram alert sent via manual/command trigger (cache state unchanged).")
        elif in_window and already_sent:
            print("Already sent alert for this flight; skipped duplicate Telegram alert.")
        else:
            print(
                f"Outside target window [{window_low:.0f}m, {window_high:.0f}m] "
                f"(currently {minutes_until:.1f}m); skipped sending Telegram alert."
            )
