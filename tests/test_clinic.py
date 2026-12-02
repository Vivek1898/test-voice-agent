"""Layer 1: deterministic tests for clinic.py (validators, slots, tools, DB integrity). IDs map to EVALS.md."""
import threading
from pathlib import Path

import pytest

import clinic


# ---------------------------------------------------------------- VAL: validators

@pytest.mark.parametrize("raw,expected", [
    ("9876543210", "9876543210"),
    ("+91 98765 43210", "9876543210"),
    ("09876543210", "9876543210"),
    ("98765-43210", "9876543210"),
    ("98765", None),                 # too short
    ("98765432101", None),           # 11 digits, no leading 0
    ("5876543210", None),            # not a mobile prefix
    ("", None),
    (None, None),
])
def test_val01_phone(raw, expected):
    assert clinic.normalize_phone(raw) == expected


@pytest.mark.parametrize("raw,reason", [
    ("2026-12-06", "Sundays"),       # Sunday
    ("2026-11-30", "past"),          # yesterday
    ("2027-02-29", "understand"),    # invalid date
    ("2027-03-01", "two months"),    # > 60 days ahead
    ("tomorrow", "understand"),      # code expects ISO, LLM must resolve
])
def test_val03_dates_rejected(raw, reason):
    d, err = clinic.validate_date(raw)
    assert d is None and reason in err


def test_val03_dates_accepted():
    for raw in ("2026-12-01", "2026-12-05", "2027-01-29"):
        d, err = clinic.validate_date(raw)
        assert err is None and d.isoformat() == raw


@pytest.mark.parametrize("raw,expected", [
    ("10:30", "10:30"), ("10:30 am", "10:30"), ("10:30am", "10:30"), ("2:20 pm", "14:20"),
    ("10 am", "10:00"), ("10", "10:00"), ("noon", "12:00"), ("25:00", None), ("half past ten", None), ("", None),
])
def test_val04_times(raw, expected):
    assert clinic.parse_time(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("Dr. Mehta", "Dr. Mehta"), ("general physician", "Dr. Mehta"), ("gp", "Dr. Mehta"),
    ("skin doctor", "Dr. Rao"), ("dermatologist", "Dr. Rao"), ("Rao", "Dr. Rao"),
    ("child specialist", "Dr. Iyer"), ("pediatrician", "Dr. Iyer"), ("paediatrician", "Dr. Iyer"),
    ("my kids need a checkup", "Dr. Iyer"), ("baby", "Dr. Iyer"),
    ("I have a kidney problem", None),                       # BUG-01
    ("not Dr. Mehta, I want the skin doctor", "Dr. Rao"),    # BUG-02
    ("I don't want Dr. Rao, give me Dr. Iyer", "Dr. Iyer"),  # BUG-02
    ("cardiologist", None),
    ("Dr. Mehta or Dr. Rao, whoever is free", None),         # ambiguous -> ask
    ("", None),
])
def test_val05_resolve_doctor(raw, expected):
    assert clinic.resolve_doctor(raw) == expected


@pytest.mark.parametrize("raw", ["CF-1001", "cf-1001", "CF 1001", "C F 1 0 0 1", "cf1001", "1001", " CF-1001 "])
def test_booking_id_normalisation(raw):
    assert clinic.normalize_booking_id(raw) == "CF-1001"


# ---------------------------------------------------------------- BOOK: slots + availability

def test_slots_respect_doctor_schedule(db):
    from datetime import date
    assert db.slots_for("Dr. Rao", date(2026, 12, 1)) == []          # Rao doesn't work Tuesdays
    mehta = db.slots_for("Dr. Mehta", date(2026, 12, 2))
    assert mehta[0] == "09:00" and mehta[-1] == "12:45" and len(mehta) == 16
    rao = db.slots_for("Dr. Rao", date(2026, 12, 2))
    assert rao[0] == "14:00" and rao[-1] == "17:40" and len(rao) == 12
    today = db.slots_for("Dr. Mehta", date(2026, 12, 1))
    assert "09:00" not in today and today[0] == "09:15"               # NOW is 09:00 -> past slot excluded


def test_book01_free_slot(db):
    r = db.check_availability("Dr. Mehta", "2026-12-02", "10:00")
    assert r["available"] is True and r["spoken"] == "Wednesday, 2 December at 10:00 AM"


def test_book02_taken_slot_offers_nearest_three(db):
    r = db.check_availability("mehta", "2026-12-03", "10:00")
    assert r["available"] is False and len(r["alternatives"]) == 3
    assert "2026-12-03 10:00" not in r["alternatives"] and "2026-12-03 10:15" not in r["alternatives"]
    assert all(a.startswith("2026-12-03") for a in r["alternatives"])  # same day first


def test_book06_off_grid_time(db):
    r = db.check_availability("Dr. Rao", "2026-12-02", "14:30")
    assert r["available"] is False and "20 minute" in r["reason"] and r["alternatives"]


def test_book07_non_working_day(db):
    r = db.check_availability("Dr. Rao", "2026-12-01", "15:00")
    assert r["available"] is False and "does not work on Tuesday" in r["reason"]
    assert all(a.startswith("2026-12-02") for a in r["alternatives"])


@pytest.mark.parametrize("day,err", [("2026-12-06", "Sundays"), ("2026-11-30", "past")])
def test_book08_sunday_and_past_rejected_with_alternatives(db, day, err):
    r = db.check_availability("Dr. Mehta", day, "10:00")
    assert r["ok"] is False and err in r["error"] and len(r["alternatives"]) == 3


def test_book11_fully_booked_returns_note(db, monkeypatch):
    monkeypatch.setattr(db, "free_slots", lambda doctor, d: [])
    r = db.check_availability("Dr. Mehta", "2026-12-03", "10:00")  # taken slot, and nothing else free
    assert r["alternatives"] == [] and "transfer" in r["note"]


def test_book12_last_slot_of_day(db):
    assert db.check_availability("Dr. Mehta", "2026-12-02", "12:45")["available"] is True
    assert db.check_availability("Dr. Mehta", "2026-12-02", "13:00")["available"] is False


def test_book_rejects_invalid_inputs(db):
    assert "10 digit" in db.book_appointment("Ravi", "98765", "mehta", "2026-12-02", "10:00")["error"]
    assert "name" in db.book_appointment(" ", "9876543210", "mehta", "2026-12-02", "10:00")["error"]
    assert db.book_appointment("Ravi", "9876543210", "mehta", "2026-12-03", "10:00")["ok"] is False  # taken


def test_book_ids_increment_from_1042(db):
    a = db.book_appointment("A", "9876543210", "mehta", "2026-12-02", "10:00")
    b = db.book_appointment("B", "9876543210", "mehta", "2026-12-02", "10:15")
    assert (a["booking_id"], b["booking_id"]) == ("CF-1042", "CF-1043")


# ---------------------------------------------------------------- CAN / RES

def test_can01_cancel_with_correct_phone(db):
    r = db.cancel_appointment("CF 1001", "+91 9876543210")
    assert r["ok"] and r["cancelled"] == "CF-1001"
    assert db.check_availability("Dr. Mehta", "2026-12-03", "10:00")["available"] is True  # slot freed


def test_can02_cancel_with_wrong_phone_refused(db):
    r = db.cancel_appointment("CF-1001", "9999999999")
    assert r["ok"] is False and "does not match" in r["error"]
    assert db.find_bookings("9876543210")["bookings"][0]["booking_id"] == "CF-1001"


def test_can05_cancel_twice_or_unknown(db):
    db.cancel_appointment("CF-1001", "9876543210")
    assert db.cancel_appointment("CF-1001", "9876543210")["ok"] is False
    assert db.cancel_appointment("CF-9999", "9876543210")["ok"] is False


def test_res01_reschedule_to_free_slot(db):
    r = db.reschedule_appointment("CF-1001", "9876543210", "2026-12-04", "11:00")
    assert r["ok"] and r["old_booking_id"] == "CF-1001" and r["booking_id"] == "CF-1042"
    active = [b["booking_id"] for b in db.find_bookings("9876543210")["bookings"]]
    assert active == ["CF-1042"]


def test_res02_reschedule_accepts_spoken_id(db):  # BUG-03
    assert db.reschedule_appointment("C F 1 0 0 1", "9876543210", "2026-12-04", "11:00")["ok"]


def test_res03_reschedule_to_taken_slot_keeps_original(db):
    r = db.reschedule_appointment("CF-1001", "9876543210", "2026-12-03", "10:15")  # taken by CF-1002
    assert r["ok"] is False and r["alternatives"]
    assert db.find_bookings("9876543210")["bookings"][0]["booking_id"] == "CF-1001"


def test_res04_reschedule_rolls_back_on_failure(db, monkeypatch):  # BUG-06 fault injection
    def boom(*a, **k):
        raise RuntimeError("crash after cancel")
    monkeypatch.setattr(db, "_insert_booking", boom)
    with pytest.raises(RuntimeError):
        db.reschedule_appointment("CF-1001", "9876543210", "2026-12-04", "11:00")
    assert db.find_bookings("9876543210")["bookings"][0]["booking_id"] == "CF-1001"  # still active


def test_res_wrong_phone(db):
    assert db.reschedule_appointment("CF-1001", "9999999999", "2026-12-04", "11:00")["ok"] is False


# ---------------------------------------------------------------- INF: integrity + concurrency

def test_inf01_concurrent_double_booking_only_one_wins(db):  # BUG-04 / BUG-05
    results, barrier = [], threading.Barrier(20)

    def worker(i):
        barrier.wait()
        results.append(db.book_appointment(f"P{i}", "9876543210", "Dr. Mehta", "2026-12-02", "11:00"))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wins = [r for r in results if r.get("ok")]
    assert len(wins) == 1, results
    assert all("taken" in (r.get("error") or r.get("reason") or "") or not r["ok"] for r in results if r is not wins[0])


def test_inf01_concurrent_different_slots_unique_ids(db):
    results, barrier = [], threading.Barrier(12)
    slots = db.slots_for("Dr. Mehta", __import__("datetime").date(2026, 12, 2))[:12]

    def worker(slot):
        barrier.wait()
        results.append(db.book_appointment("P", "9876543210", "Dr. Mehta", "2026-12-02", slot))

    threads = [threading.Thread(target=worker, args=(s,)) for s in slots]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ids = [r["booking_id"] for r in results if r.get("ok")]
    assert len(ids) == 12 and len(set(ids)) == 12


def test_db_rejects_duplicate_active_slot_directly(db):
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        with db.db() as conn:
            conn.execute("INSERT INTO appointments(booking_id, patient_name, phone, doctor, date, time) "
                         "VALUES ('CF-5000','X','9876543210','Dr. Mehta','2026-12-03','10:00')")


def test_inf03_stale_wal_files_cleaned(tmp_path, monkeypatch):
    path = tmp_path / "clinic.db"
    Path(str(path) + "-shm").write_bytes(b"\0" * 32768)
    Path(str(path) + "-wal").write_bytes(b"")
    monkeypatch.setattr(clinic, "DB_PATH", path)
    clinic.init_db()
    assert clinic.find_bookings("9876543210")["ok"]


# ---------------------------------------------------------------- MEM: long-term memory

def test_caller_memory_merge(db):
    assert db.get_caller("9876543210") is None
    db.save_caller("9876543210", "Ravi Kumar", "Dr. Mehta", "CF-1042", "Booked Mehta.")
    db.save_caller("+91 9876543210", None, None, None, "Cancelled.")  # partial update keeps old fields
    m = db.get_caller("9876543210")
    assert (m["name"], m["preferred_doctor"], m["last_booking_id"], m["summary"]) == \
           ("Ravi Kumar", "Dr. Mehta", "CF-1042", "Cancelled.")
