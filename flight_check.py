from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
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

# Outbound (SIN-XXX) defaults & window
LEAD_MINUTES_BEFORE_DEP = 75
DEP_MIN_MINUTES_BEFORE = 15
DEP_MAX_MINUTES_BEFORE = 180  # 15m to 3h before departure

# Inbound (XXX-SIN) defaults & window
BUFFER_MINUTES_AFTER_ARR = 30  # Est. pickup 30m after landing
ARR_MIN_MINUTES_BEFORE = -30   # Up to 30m AFTER landing
ARR_MAX_MINUTES_BEFORE = 120   # From 2h PRIOR to landing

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
    overrides = dict(list(state["overrides"].items())[-30:])
    payload = {
        "last_update_id": state["last_update_id"],
        "overrides": overrides,
    }
    OVERRIDE_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def process_telegram_commands(
    bot_token: str,
    chat_id: str,
    next_flight_key: str,
) -> tuple[str | None, int | None]:
    """
    Returns (command_mode, override_mins) where command_mode is:
      - "next3" if /next3 was requested
      - "next" if /next or /nextflight was requested
      - None otherwise
    """
    state = load_override_state()
    command_mode: str | None = None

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
            # Matches /next, /nextflight, /next3, /next 90, /pickup 90
            match = re.match(r"^/(next3|next(?:flight)?|pickup)(?:@\w+)?(?:\s+(\d+))?$", text)
            if not match:
                continue

            cmd, mins_str = match.group(1), match.group(2)
            if mins_str is not None and cmd != "next3":
                mins_val = int(mins_str)
                if 0 <= mins_val <= 240:
                    state["overrides"][next_flight_key] = mins_val
                    print(f"Saved pickup offset override for {next_flight_key}: {mins_val}m")
                else:
                    print(f"Ignored out-of-range pickup minutes ({mins_val}); use 0-240.")

            if cmd == "next3":
                command_mode = "next3"
            elif cmd.startswith("next") and command_mode != "next3":
                command_mode = "next"

        save_override_state(state)

    override_mins = state["overrides"].get(next_flight_key)
    return command_mode, int(override_mins) if override_mins is not None else None


def get_upcoming_flights(ics_url: str, now_local: datetime) -> list[dict]:
    resp = requests.get(ics_url, timeout=15)
    resp.raise_for_status()

    cal = Calendar.from_ical(resp.content)
    raw_sectors = []

    for component in cal.walk("VEVENT"):
        summary = str(component.get("SUMMARY", "")).strip()
        dtstart = component.get("DTSTART")
        if not dtstart or not isinstance(dtstart.dt, datetime):
            continue

        start_val = dtstart.dt
        start_dt = start_val if start_val.tzinfo else start_val.replace(tzinfo=timezone.utc)
        start_local = start_dt.astimezone().replace(tzinfo=None)

        dtend = component.get("DTEND")
        if dtend and isinstance(dtend.dt, datetime):
            end_val = dtend.dt
            end_dt = end_val if end_val.tzinfo else end_val.replace(tzinfo=timezone.utc)
            end_local = end_dt.astimezone().replace(tzinfo=None)
        else:
            end_local = start_local

        is_dep = bool(re.search(r"\bSIN-[A-Z]{3}\b", summary))
        is_arr = bool(re.search(r"\b[A-Z]{3}-SIN\b", summary))
        if not (is_dep or is_arr):
            continue

        # Shift by 3h so post-midnight turnarounds group with the same duty day
        duty_day = (start_local - timedelta(hours=3)).date()
        direction = "DEP" if is_dep else "ARR"
        ref_dt = start_local if direction == "DEP" else end_local

        raw_sectors.append({
            "direction": direction,
            "summary": summary,
            "start_local": start_local,
            "end_local": end_local,
            "ref_dt": ref_dt,
            "duty_day": duty_day,
        })

    # Group sectors by duty day to identify 4-sector days
    by_day: dict = defaultdict(list)
    for sec in raw_sectors:
        by_day[sec["duty_day"]].append(sec)

    filtered = []
    for day_sectors in by_day.values():
        day_sectors.sort(key=lambda s: s["start_local"])
        arrivals = [s for s in day_sectors if s["direction"] == "ARR"]

        # On 4+ sector days, keep only the first SIN departure (Sector 1) and final SIN arrival (Sector 4)
        if len(day_sectors) >= 4:
            deps = [s for s in day_sectors if s["direction"] == "DEP"]
            arrs = [s for s in day_sectors if s["direction"] == "ARR"]
            keep_ids = set()
            if deps:
                keep_ids.add(id(deps[0]))
            if arrs:
                keep_ids.add(id(arrs[-1]))
            day_sectors_to_check = [s for s in day_sectors if id(s) in keep_ids]
        else:
            day_sectors_to_check = day_sectors

        for sec in day_sectors_to_check:
            # Keep departures that haven't departed yet, and arrivals within 30m post-landing
            cutoff = now_local if sec["direction"] == "DEP" else now_local - timedelta(minutes=30)
            if sec["ref_dt"] >= cutoff:
                sec["flight_key"] = f"{sec['direction']}|{sec['ref_dt'].isoformat()}|{sec['summary']}"
                filtered.append(sec)
                
            # Keep departures that haven't departed yet, and arrivals within 30m post-landing
            cutoff = now_local if sec["direction"] == "DEP" else now_local - timedelta(minutes=30)
            if sec["ref_dt"] >= cutoff:
                sec["flight_key"] = f"{sec['direction']}|{sec['ref_dt'].isoformat()}|{sec['summary']}"
                filtered.append(sec)
    
    filtered.sort(key=lambda s: s["ref_dt"])
    return filtered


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


def estimate_trip(flight: dict, offset_minutes: int) -> dict:
    if flight["direction"] == "DEP":
        pickup_dt = flight["ref_dt"] - timedelta(minutes=offset_minutes)
    else:
        pickup_dt = flight["ref_dt"] + timedelta(minutes=offset_minutes)

    tier = get_flexar_tier(pickup_dt)
    billed_minutes = max(0, DEFAULT_RENTAL_MINUTES - FREE_MINUTES)
    rate = RATES_PER_MIN[tier]
    total = round((billed_minutes * rate) + PLATFORM_FEE + EXTRA_SURCHARGES, 2)

    return {
        "pickup_dt": pickup_dt,
        "offset_minutes": offset_minutes,
        "tier": tier,
        "rate_per_min": rate,
        "total": total,
    }


def format_flight_block(flight: dict, now_local: datetime, override_mins: int | None = None) -> str:
    is_dep = flight["direction"] == "DEP"
    default_offset = LEAD_MINUTES_BEFORE_DEP if is_dep else BUFFER_MINUTES_AFTER_ARR
    active_offset = override_mins if override_mins is not None else default_offset

    minutes_until = (flight["ref_dt"] - now_local).total_seconds() / 60.0
    if minutes_until >= 0:
        rel_str = f"in ~{int(round(minutes_until))}m"
    else:
        rel_str = f"{int(round(abs(minutes_until)))}m ago"

    est = estimate_trip(flight, offset_minutes=active_offset)
    custom_tag = " (custom)" if override_mins is not None else ""

    if is_dep:
        header = f"Outbound: {flight['summary']}"
        time_line = f"Departure: {flight['ref_dt'].strftime('%a %d %b %H:%M')} ({rel_str})"
        offset_note = f"{active_offset}m before{custom_tag}"
    else:
        header = f"Inbound: {flight['summary']}"
        time_line = f"Landing: {flight['ref_dt'].strftime('%a %d %b %H:%M')} ({rel_str})"
        offset_note = f"{active_offset}m after{custom_tag}"

    return (
        f"{header}\n"
        f"{time_line}\n"
        f"Est. Flexar Pickup: {est['pickup_dt'].strftime('%a %d %b %H:%M')} ({offset_note})\n"
        f"Rate Tier: {est['tier'].title()} (S${est['rate_per_min']:.2f}/min)\n"
        f"Est. Fare ({DEFAULT_RENTAL_MINUTES} min): S${est['total']:.2f}"
    )


def send_telegram(text: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    resp = requests.post(
        url,
        json={"chat_id": CHAT_ID, "text": text},
        timeout=10,
    )
    resp.raise_for_status()


if __name__ == "__main__":
    now_local = datetime.now()
    upcoming = get_upcoming_flights(ICS_URL, now_local)

    if not upcoming:
        print("No upcoming qualifying SIN flights found.")
    else:
        next_flight = upcoming[0]
        flight_key = next_flight["flight_key"]
        command_mode, override_mins = process_telegram_commands(
            BOT_TOKEN,
            CHAT_ID,
            flight_key,
        )

        if command_mode == "next3":
            blocks = [
                f"{idx}. {format_flight_block(flt, now_local, override_mins if idx == 1 else None)}"
                for idx, flt in enumerate(upcoming[:3], start=1)
            ]
            msg = "Next 3 Flights:\n\n" + "\n\n".join(blocks)
            print(msg)
            send_telegram(msg)
            print("Sent /next3 forward look to Telegram.")
        else:
            is_dep = next_flight["direction"] == "DEP"
            minutes_until = (next_flight["ref_dt"] - now_local).total_seconds() / 60.0

            if is_dep:
                if override_mins is not None:
                    window_low = max(10.0, override_mins - 60.0)
                    window_high = override_mins + 90.0
                else:
                    window_low = float(DEP_MIN_MINUTES_BEFORE)
                    window_high = float(DEP_MAX_MINUTES_BEFORE)
            else:
                window_low = float(ARR_MIN_MINUTES_BEFORE)
                window_high = float(ARR_MAX_MINUTES_BEFORE)

            in_window = window_low <= minutes_until <= window_high
            already_sent = has_already_sent(flight_key)
            msg = format_flight_block(next_flight, now_local, override_mins)

            print(msg)

            if FORCE_SEND or command_mode == "next" or (in_window and not already_sent):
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
