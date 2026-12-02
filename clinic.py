"""CareFirst Clinic data layer: SQLite schema + seed, validators, and tool logic.

Pure Python, no LLM. Every function returns a plain dict the agent can read:
{"ok": True, ...} on success, {"ok": False, "error": "<speakable reason>", ...} on failure.
"""
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

DB_PATH = Path(__file__).with_name("clinic.db")

# Fixed "now" for the test: Tuesday 1 December 2026, 09:00 IST.
NOW = datetime(2026, 12, 1, 9, 0)
TODAY = NOW.date()
FIRST_BOOKING_NUMBER = 1042

CLINIC_INFO = (
    "CareFirst Clinic is open Monday to Saturday and closed on Sundays. "
    "Dr. Mehta, General Physician: Monday to Saturday, 9 AM to 1 PM. "
    "Dr. Rao, Dermatologist: Monday, Wednesday and Friday, 2 PM to 6 PM. "
    "Dr. Iyer, Pediatrician: Tuesday, Thursday and Saturday, 10 AM to 2 PM."
)

DOCTORS = [
    # name, specialty, working days (Mon=0), start, end, slot minutes
    ("Dr. Mehta", "General Physician", "0,1,2,3,4,5", "09:00", "13:00", 15),
    ("Dr. Rao", "Dermatologist", "0,2,4", "14:00", "18:00", 20),
    ("Dr. Iyer", "Pediatrician", "1,3,5", "10:00", "14:00", 15),
]

# Pre-booked slots so "not available" can be tested. CF-1001 is a real patient booking for cancel/reschedule demos.
SEED_BOOKINGS = [
    ("CF-1001", "Ravi Kumar", "9876543210", "Dr. Mehta", "2026-12-03", "10:00"),
    ("CF-1002", "Anita Shah", "9123456780", "Dr. Mehta", "2026-12-03", "10:15"),
    ("CF-1003", "Karan Patel", "9988776655", "Dr. Rao", "2026-12-02", "14:00"),
    ("CF-1004", "Meera Nair", "9001122334", "Dr. Iyer", "2026-12-03", "10:00"),
]

DOCTOR_ALIASES = {
    "mehta": "Dr. Mehta", "general": "Dr. Mehta", "physician": "Dr. Mehta", "gp": "Dr. Mehta",
    "fever": "Dr. Mehta", "family": "Dr. Mehta",
    "rao": "Dr. Rao", "derma": "Dr. Rao", "skin": "Dr. Rao", "dermatologist": "Dr. Rao",
    "iyer": "Dr. Iyer", "pediatric": "Dr. Iyer", "paediatric": "Dr. Iyer", "child": "Dr. Iyer",
    "kid": "Dr. Iyer", "baby": "Dr. Iyer", "pediatrician": "Dr. Iyer",
}

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


# ---------------------------------------------------------------- database

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    if not DB_PATH.exists():  # db deleted for a reset -> drop orphaned WAL files or SQLite reports disk I/O error
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(DB_PATH) + suffix).unlink(missing_ok=True)
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS doctors(
                name TEXT PRIMARY KEY, specialty TEXT, days TEXT, start TEXT, end TEXT, slot_min INTEGER);
            CREATE TABLE IF NOT EXISTS appointments(
                booking_id TEXT PRIMARY KEY, patient_name TEXT, phone TEXT, doctor TEXT,
                date TEXT, time TEXT, status TEXT DEFAULT 'booked', created_at TEXT);
            CREATE TABLE IF NOT EXISTS calls(
                call_id TEXT PRIMARY KEY, started_at TEXT, ended_at TEXT, summary_json TEXT, escalated INTEGER);
            CREATE TABLE IF NOT EXISTS caller_memory(
                phone TEXT PRIMARY KEY, name TEXT, preferred_doctor TEXT, last_booking_id TEXT,
                summary TEXT, updated_at TEXT);
            """
        )
        conn.executemany("INSERT OR IGNORE INTO doctors VALUES (?,?,?,?,?,?)", DOCTORS)
        conn.executemany(
            "INSERT OR IGNORE INTO appointments(booking_id, patient_name, phone, doctor, date, time, created_at) "
            "VALUES (?,?,?,?,?,?,'seed')",
            SEED_BOOKINGS,
        )


def _doctor_row(name: str) -> sqlite3.Row:
    with db() as conn:
        return conn.execute("SELECT * FROM doctors WHERE name = ?", (name,)).fetchone()


def _booked_times(doctor: str, day: str) -> set[str]:
    with db() as conn:
        rows = conn.execute(
            "SELECT time FROM appointments WHERE doctor = ? AND date = ? AND status = 'booked'", (doctor, day)
        ).fetchall()
    return {r["time"] for r in rows}


def _next_booking_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT MAX(CAST(SUBSTR(booking_id, 4) AS INTEGER)) AS n FROM appointments").fetchone()
    return f"CF-{max((row['n'] or 0) + 1, FIRST_BOOKING_NUMBER)}"


# ---------------------------------------------------------------- validators

def normalize_phone(raw: str) -> str | None:
    """Return a 10-digit Indian mobile number, or None if invalid."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if re.fullmatch(r"[6-9]\d{9}", digits) else None


def resolve_doctor(raw: str) -> str | None:
    text = (raw or "").lower()
    for key, name in DOCTOR_ALIASES.items():
        if key in text:
            return name
    return None


def parse_date(raw: str) -> date | None:
    try:
        return datetime.strptime((raw or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_time(raw: str) -> str | None:
    """Accept 'HH:MM' (24h) or '10:30 am' style; return 'HH:MM'."""
    text = (raw or "").strip().lower().replace(".", "")
    for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p", "%I %p", "%I%p"):
        try:
            return datetime.strptime(text, fmt).strftime("%H:%M")
        except ValueError:
            continue
    return None


def speak_date(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]}, {d.day} {d.strftime('%B')}"


def validate_date(raw: str) -> tuple[date | None, str | None]:
    d = parse_date(raw)
    if not d:
        return None, "I couldn't understand that date."
    if d < TODAY:
        return None, "That date is in the past."
    if d.weekday() == 6:
        return None, "The clinic is closed on Sundays."
    if d > TODAY + timedelta(days=60):
        return None, "We only take bookings up to two months ahead."
    return d, None


# ---------------------------------------------------------------- slot logic

def slots_for(doctor: str, d: date) -> list[str]:
    """All slots for a doctor on a date (empty if they don't work that day). Excludes slots already past."""
    row = _doctor_row(doctor)
    if d.weekday() not in {int(x) for x in row["days"].split(",")}:
        return []
    start = datetime.combine(d, datetime.strptime(row["start"], "%H:%M").time())
    end = datetime.combine(d, datetime.strptime(row["end"], "%H:%M").time())
    out, t = [], start
    while t < end:
        if t > NOW:
            out.append(t.strftime("%H:%M"))
        t += timedelta(minutes=row["slot_min"])
    return out


def free_slots(doctor: str, d: date) -> list[str]:
    booked = _booked_times(doctor, d.isoformat())
    return [s for s in slots_for(doctor, d) if s not in booked]


def nearest_free(doctor: str, d: date, time: str | None, limit: int = 3) -> list[str]:
    """Up to `limit` free slots closest to the requested time: same day first, then the following days."""
    results: list[str] = []
    target = datetime.strptime(time, "%H:%M") if time else None
    for offset in range(0, 14):
        day = d + timedelta(days=offset)
        if day.weekday() == 6:
            continue
        free = free_slots(doctor, day)
        if offset == 0 and target:
            free.sort(key=lambda s: abs((datetime.strptime(s, "%H:%M") - target).total_seconds()))
        results += [f"{day.isoformat()} {s}" for s in free]
        if len(results) >= limit:
            break
    return results[:limit]


def _speakable(slots: list[str]) -> list[str]:
    out = []
    for s in slots:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M")
        out.append(f"{speak_date(dt.date())} at {dt.strftime('%I:%M %p').lstrip('0')}")
    return out


# ---------------------------------------------------------------- tools

def check_availability(doctor: str, date_str: str, time_str: str) -> dict:
    name = resolve_doctor(doctor)
    if not name:
        return {"ok": False, "error": "Unknown doctor. We have Dr. Mehta, Dr. Rao and Dr. Iyer."}
    t = parse_time(time_str)
    d = parse_date(date_str)
    d_valid, date_err = validate_date(date_str)

    if date_err:
        start = d + timedelta(days=1) if d and d >= TODAY else TODAY
        alts = nearest_free(name, start, None)
        return {"ok": False, "available": False, "error": date_err,
                "alternatives": alts, "alternatives_spoken": _speakable(alts)}
    if not t:
        return {"ok": False, "error": "I couldn't understand that time."}

    all_slots = slots_for(name, d_valid)
    if not all_slots:
        row = _doctor_row(name)
        days = ", ".join(WEEKDAYS[int(x)] for x in row["days"].split(","))
        alts = nearest_free(name, d_valid, None)
        return {"ok": True, "available": False,
                "reason": f"{name} does not work on {WEEKDAYS[d_valid.weekday()]}. Working days: {days}.",
                "alternatives": alts, "alternatives_spoken": _speakable(alts)}
    if t not in all_slots:
        row = _doctor_row(name)
        reason = (f"{name} sees patients {row['start']} to {row['end']} in {row['slot_min']} minute slots, "
                  f"so {t} is not a valid slot.")
        alts = nearest_free(name, d_valid, t)
        return {"ok": True, "available": False, "reason": reason,
                "alternatives": alts, "alternatives_spoken": _speakable(alts)}
    if t in _booked_times(name, d_valid.isoformat()):
        alts = nearest_free(name, d_valid, t)
        return {"ok": True, "available": False, "reason": "That slot is already booked.",
                "alternatives": alts, "alternatives_spoken": _speakable(alts)}
    return {"ok": True, "available": True, "doctor": name, "date": d_valid.isoformat(), "time": t,
            "spoken": _speakable([f"{d_valid.isoformat()} {t}"])[0]}


def book_appointment(patient_name: str, phone: str, doctor: str, date_str: str, time_str: str) -> dict:
    p = normalize_phone(phone)
    if not p:
        return {"ok": False, "error": "The phone number must be a valid 10 digit mobile number."}
    if not (patient_name or "").strip():
        return {"ok": False, "error": "Patient name is missing."}
    check = check_availability(doctor, date_str, time_str)  # never trust the LLM to have checked
    if not check.get("available"):
        return {**check, "ok": False, "error": check.get("error") or check.get("reason")}
    with db() as conn:
        booking_id = _next_booking_id(conn)
        conn.execute(
            "INSERT INTO appointments(booking_id, patient_name, phone, doctor, date, time, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (booking_id, patient_name.strip(), p, check["doctor"], check["date"], check["time"],
             datetime.now().isoformat(timespec="seconds")),
        )
    return {"ok": True, "booking_id": booking_id, "doctor": check["doctor"], "date": check["date"],
            "time": check["time"], "spoken": check["spoken"]}


def find_bookings(phone: str) -> dict:
    p = normalize_phone(phone)
    if not p:
        return {"ok": False, "error": "The phone number must be a valid 10 digit mobile number."}
    with db() as conn:
        rows = conn.execute(
            "SELECT booking_id, patient_name, doctor, date, time FROM appointments "
            "WHERE phone = ? AND status = 'booked' AND date >= ? ORDER BY date, time",
            (p, TODAY.isoformat()),
        ).fetchall()
    return {"ok": True, "bookings": [dict(r) for r in rows]}


def cancel_appointment(booking_id: str, phone: str) -> dict:
    p = normalize_phone(phone)
    bid = (booking_id or "").strip().upper().replace(" ", "")
    if not bid.startswith("CF-") and bid.startswith("CF"):
        bid = "CF-" + bid[2:]
    with db() as conn:
        row = conn.execute("SELECT * FROM appointments WHERE booking_id = ?", (bid,)).fetchone()
        if not row or row["status"] != "booked":
            return {"ok": False, "error": f"I couldn't find an active booking with ID {bid}."}
        if row["phone"] != p:
            return {"ok": False, "error": "That phone number does not match the booking, so I can't cancel it."}
        conn.execute("UPDATE appointments SET status = 'cancelled' WHERE booking_id = ?", (bid,))
    return {"ok": True, "cancelled": bid, "doctor": row["doctor"], "date": row["date"], "time": row["time"],
            "patient_name": row["patient_name"]}


def reschedule_appointment(booking_id: str, phone: str, date_str: str, time_str: str) -> dict:
    found = find_bookings(phone)
    if not found["ok"]:
        return found
    bid = (booking_id or "").strip().upper()
    old = next((b for b in found["bookings"] if b["booking_id"] == bid), None)
    if not old:
        return {"ok": False, "error": f"I couldn't find booking {bid} for that phone number."}
    check = check_availability(old["doctor"], date_str, time_str)
    if not check.get("available"):
        return {**check, "ok": False, "error": check.get("error") or check.get("reason")}
    cancel_appointment(bid, phone)
    new = book_appointment(old["patient_name"], phone, old["doctor"], date_str, time_str)
    return {**new, "old_booking_id": bid, "patient_name": old["patient_name"]}


# ---------------------------------------------------------------- calls + long-term memory

def save_call(call_id: str, started_at: str, summary_json: str, escalated: bool) -> None:
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO calls VALUES (?,?,?,?,?)",
            (call_id, started_at, datetime.now().isoformat(timespec="seconds"), summary_json, int(escalated)),
        )


def get_caller(phone: str) -> dict | None:
    p = normalize_phone(phone)
    if not p:
        return None
    with db() as conn:
        row = conn.execute("SELECT * FROM caller_memory WHERE phone = ?", (p,)).fetchone()
    return dict(row) if row else None


def save_caller(phone: str, name: str | None, preferred_doctor: str | None,
                last_booking_id: str | None, summary: str) -> None:
    p = normalize_phone(phone)
    if not p:
        return
    prev = get_caller(p) or {}
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO caller_memory VALUES (?,?,?,?,?,?)",
            (p, name or prev.get("name"), preferred_doctor or prev.get("preferred_doctor"),
             last_booking_id or prev.get("last_booking_id"), summary,
             datetime.now().isoformat(timespec="seconds")),
        )


init_db()
