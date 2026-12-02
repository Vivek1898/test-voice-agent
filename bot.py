"""Asha - CareFirst Clinic AI calling bot (text-simulated call).

Run:  python bot.py [--provider gemini|deepseek] [--phone 9876543210] [--tts] [-v]

Memory:
  short-term  : full per-call history in SQLite (LangGraph SqliteSaver, thread_id = call_id);
                the model sees a recent window, older turns are summarised (SummarizationMiddleware).
  slot state  : structured CallState injected into the system prompt every turn (survives trimming).
  long-term   : per-caller profile in SQLite (clinic.caller_memory), loaded once the phone is known,
                written at end of call with an LLM-generated summary.
"""
import argparse
import functools
import json
import logging
import os
import re
import sqlite3
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain.agents.middleware import ModelRequest, SummarizationMiddleware, dynamic_prompt
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite import SqliteSaver

import clinic
import obs
from safety import detect_emergency

load_dotenv()

# ---------------------------------------------------------------- latency log (eyeball-friendly)

LOG_PATH = Path(os.getenv("LATENCY_LOG", Path(__file__).with_name("logs") / "latency.log"))
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
latency_log = logging.getLogger("asha.latency")
latency_log.setLevel(logging.INFO)
latency_log.propagate = False
if not latency_log.handlers:
    _fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d | %(message)s", "%Y-%m-%d %H:%M:%S"))
    latency_log.addHandler(_fh)


def _short(text: str, n: int = 80) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


class LatencyLogger(BaseCallbackHandler):
    """Times every LLM call (agent step, summarisation, memory notes) and every tool call for one call session."""

    def __init__(self, call_id: str, model: str):
        self.call_id, self.model = call_id, model
        self.turn = 0
        self._starts: dict = {}
        self.reset_turn()

    def reset_turn(self) -> None:
        self.llm_ms, self.llm_calls, self.tool_ms, self.in_tok, self.out_tok = 0.0, 0, 0.0, 0, 0

    def _prefix(self) -> str:
        return f"call={self.call_id} turn={self.turn:<2}"

    def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, tags=None, **kw):
        meta = metadata or {}
        purpose = meta.get("purpose") or ("summarize" if "Summarization" in str(meta.get("langgraph_node", ""))
                                          else "agent")
        self._starts[run_id] = (time.perf_counter(), purpose, sum(len(m) for m in messages))

    def on_llm_end(self, response, *, run_id, **kw):
        t0, purpose, n_msgs = self._starts.pop(run_id, (time.perf_counter(), "?", 0))
        ms = (time.perf_counter() - t0) * 1000
        msg = getattr(response.generations[0][0], "message", None) if response.generations else None
        usage = (getattr(msg, "usage_metadata", None) or {}) if msg else {}
        tools = [tc["name"] for tc in getattr(msg, "tool_calls", []) or []]
        self.llm_ms += ms
        self.llm_calls += 1
        self.in_tok += usage.get("input_tokens", 0)
        self.out_tok += usage.get("output_tokens", 0)
        what = f"tool_calls={','.join(tools)}" if tools else f'text="{_short(getattr(msg, "text", ""), 60)}"'
        latency_log.info(f"{self._prefix()} | LLM  {purpose:<9} | {ms:7.0f} ms | model={self.model} "
                         f"msgs={n_msgs} in={usage.get('input_tokens', '?')} out={usage.get('output_tokens', '?')} | {what}")

    def on_llm_error(self, error, *, run_id, **kw):
        t0, purpose, _ = self._starts.pop(run_id, (time.perf_counter(), "?", 0))
        latency_log.info(f"{self._prefix()} | LLM  {purpose:<9} | {(time.perf_counter() - t0) * 1000:7.0f} ms | "
                         f"ERROR {error!r}")

    def on_tool_start(self, serialized, input_str, *, run_id, **kw):
        self._starts[run_id] = (time.perf_counter(), (serialized or {}).get("name", "tool"), 0)

    def on_tool_end(self, output, *, run_id, **kw):
        t0, name, _ = self._starts.pop(run_id, (time.perf_counter(), "tool", 0))
        ms = (time.perf_counter() - t0) * 1000
        self.tool_ms += ms
        latency_log.info(f"{self._prefix()} | TOOL {name:<22} | {ms:7.1f} ms")

    def log_turn(self, total_ms: float, caller: str, reply: str, note: str = "") -> dict:
        overhead = total_ms - self.llm_ms - self.tool_ms
        latency_log.info(
            f"{self._prefix()} | TURN total={total_ms:.0f} ms llm={self.llm_ms:.0f} ms ({self.llm_calls} calls) "
            f"tool={self.tool_ms:.0f} ms other={overhead:.0f} ms tokens in={self.in_tok} out={self.out_tok}"
            f"{' ' + note if note else ''} | caller=\"{_short(caller)}\" | asha=\"{_short(reply)}\"")
        return {"turn": self.turn, "llm_ms": round(self.llm_ms), "llm_calls": self.llm_calls,
                "tool_ms": round(self.tool_ms), "other_ms": round(overhead), "total_ms": round(total_ms),
                "in_tokens": self.in_tok, "out_tokens": self.out_tok}

GREETING = "Hello, thank you for calling CareFirst Clinic, this is Asha. How can I help you today?"
TRANSFER_LINE = "I'm connecting you to a member of our team now. Please stay on the line."
EMERGENCY_LINE = ("This sounds like a medical emergency. Please call 108 or 112 right away, "
                  "I'm also connecting you to our staff now.")


SYSTEM_PROMPT = """You are Asha, the friendly phone receptionist for CareFirst Clinic. You are on a live voice call.

Today is {today} (Asia/Kolkata). Resolve relative dates like "tomorrow" or "next Monday" against today and pass dates to tools as YYYY-MM-DD and times as HH:MM (24 hour).

Style: at most 2 short sentences per reply, plain spoken English, no markdown, lists, emojis or symbols. Ask exactly one question at a time. Say dates as weekday and date, for example Thursday, 3 December.

Clinic: {clinic_info}

Booking flow:
1. Find out the intent: book, reschedule, cancel, or other.
2. Collect one at a time: patient name, 10 digit phone number, doctor or specialty, preferred date and time. Call save_details right after the caller gives any detail, and again if they correct something.
3. Call check_availability. If it is not available, say why and offer the alternatives it returns (up to 3, in one sentence). Never suggest any other slot.
4. Before booking, read everything back starting with "Just to confirm" and wait for a clear yes.
5. Only then call book_appointment and read out the booking ID letter by letter, for example C F 1 0 4 2.
Reschedule or cancel: get the phone number, call find_bookings, confirm which booking, then call reschedule_appointment or cancel_appointment.

Rules:
- Never invent availability, slots or booking IDs. They only come from tool results. Always call check_availability before saying a slot is free.
- If a tool returns an error, explain it simply and ask for what is needed.
- Answer side questions (timings, doctors) briefly, then return to where you were.
- Call transfer_to_human if the caller asks for a human, sounds angry or frustrated, or the request is outside booking.
- Call report_unclear when you cannot understand what the caller said or meant, then politely ask them to repeat.
- When the caller is done, call end_call with a short polite goodbye.

You already greeted the caller with: "{greeting}"

Current call state (source of truth for details collected so far):
{state}
{caller_context}"""

SUMMARY_PROMPT = """Summarise this clinic phone call so far for the receptionist to continue it.
Keep: caller intent, every detail collected (name, phone, doctor, date, time, booking IDs), slots offered or rejected, and what is pending next.
Be under 120 words, plain text.

{messages}"""


# ---------------------------------------------------------------- model

def build_llm(provider: str | None = None):
    """Process-wide LLM client per (provider, model): its HTTP connection pool (keep-alive) spans calls."""
    provider = provider or os.getenv("LLM_PROVIDER") or ("gemini" if os.getenv("LLM_GEMINI") else "deepseek")
    if provider == "gemini":
        model = os.getenv("GEMINI_MODEL")
        if not model:
            raise RuntimeError("Set GEMINI_MODEL in .env, e.g. GEMINI_MODEL=gemini-3.8-flash")
    elif provider == "deepseek":
        model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
    else:
        raise ValueError(f"Unknown provider {provider!r}")
    return _cached_llm(provider, model)


@functools.cache
def _cached_llm(provider: str, model: str):
    if provider == "gemini":
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI(model=model, google_api_key=os.getenv("LLM_GEMINI"), max_retries=2, timeout=20,
                                      client_args=obs.gemini_client_args())
    from langchain_deepseek import ChatDeepSeek

    return ChatDeepSeek(model=model, api_key=os.getenv("LLM_DEEPSEEK"), temperature=0.2, max_retries=2, timeout=20,
                        http_client=obs.openai_http_client())


def warm_llm(provider: str | None = None) -> None:
    """Open the LLM connection (DNS + TCP + TLS) ahead of the first call with a cheap metadata request."""
    llm = build_llm(provider)
    with obs.span("warmup", provider="gemini" if "Google" in type(llm).__name__ else "deepseek",
                  model=getattr(llm, "model", None) or getattr(llm, "model_name", None)):
        if hasattr(llm, "root_client"):
            llm.root_client.models.list()
        else:
            llm.client.models.get(model=llm.model)


_checkpointer: SqliteSaver | None = None


def checkpointer() -> SqliteSaver:
    global _checkpointer
    if _checkpointer is None:
        _checkpointer = SqliteSaver(sqlite3.connect(clinic.DB_PATH, check_same_thread=False))
    return _checkpointer


# ---------------------------------------------------------------- call state

@dataclass
class CallState:
    intent: str | None = None
    patient_name: str | None = None
    phone: str | None = None
    doctor: str | None = None
    date: str | None = None
    time: str | None = None
    booking_id: str | None = None
    outcome: str | None = None
    turns: int = 0
    unclear_strikes: int = 0
    escalated: bool = False
    transfer_reason: str | None = None
    ended: bool = False


@dataclass
class Reply:
    text: str
    ended: bool = False
    summary: dict | None = None
    latency: dict = field(default_factory=dict)


class CallSession:
    def __init__(self, provider: str | None = None, caller_phone: str | None = None, verbose: bool = False):
        self.call_id = uuid.uuid4().hex[:12]
        self.started_at = datetime.now().isoformat(timespec="seconds")
        self.state = CallState()
        self.verbose = verbose
        self.caller_profile: dict | None = None
        self.latencies: list[dict] = []
        self._tool_ms = 0.0
        self._unclear_this_turn = False
        self.summary: dict | None = None

        self.llm = build_llm(provider)
        model_name = getattr(self.llm, "model", None) or getattr(self.llm, "model_name", "?")
        self.lat = LatencyLogger(self.call_id, str(model_name).removeprefix("models/"))
        provider_name = "gemini" if "Google" in type(self.llm).__name__ else "deepseek"
        self.obs = obs.ObsCallback(self.call_id, provider_name, self.lat.model, lambda: self.lat.turn)
        latency_log.info(f"call={self.call_id} START | model={self.lat.model} caller_id={caller_phone or '-'}")
        if caller_phone:  # caller ID (e.g. from Twilio) -> long-term memory lookup
            self._remember_phone(caller_phone)

        session = self

        @dynamic_prompt
        def asha_prompt(request: ModelRequest) -> str:
            return session.system_prompt()

        self.agent = create_agent(
            self.llm,
            tools=self._build_tools(),
            middleware=[
                asha_prompt,
                SummarizationMiddleware(self.llm, trigger=("messages", 24), keep=("messages", 12),
                                        summary_prompt=SUMMARY_PROMPT),
            ],
            checkpointer=checkpointer(),
        )

    # ------------------------------------------------------------ prompt + memory

    def system_prompt(self) -> str:
        visible = {k: v for k, v in asdict(self.state).items()
                   if k in ("intent", "patient_name", "phone", "doctor", "date", "time", "booking_id")}
        caller_context = ""
        if self.caller_profile:
            p = self.caller_profile
            caller_context = (f"\nReturning caller (long-term memory): name {p.get('name')}, "
                              f"usual doctor {p.get('preferred_doctor')}, last booking {p.get('last_booking_id')}. "
                              f"Past calls: {p.get('summary')}\nGreet them by name and confirm details rather than "
                              f"re-asking, but still verify before booking.")
        return SYSTEM_PROMPT.format(
            today=clinic.speak_date(clinic.TODAY) + " 2026", clinic_info=clinic.CLINIC_INFO, greeting=GREETING,
            state=json.dumps(visible), caller_context=caller_context,
        )

    def _remember_phone(self, phone: str) -> None:
        p = clinic.normalize_phone(phone)
        if p and (self.caller_profile is None or self.caller_profile.get("phone") != p):
            self.caller_profile = clinic.get_caller(p)

    # ------------------------------------------------------------ tools

    def _timed(self, fn, *args):
        t0 = time.perf_counter()
        try:
            return json.dumps(fn(*args))
        except Exception as e:  # a tool crash must never crash the call
            return json.dumps({"ok": False, "error": f"Internal error: {e}"})
        finally:
            self._tool_ms += (time.perf_counter() - t0) * 1000

    def _build_tools(self):
        s = self.state
        session = self

        @tool
        def save_details(intent: str | None = None, patient_name: str | None = None, phone: str | None = None,
                         doctor_or_specialty: str | None = None, date: str | None = None,
                         time: str | None = None) -> str:
            """Save or correct caller details as soon as they are given. intent is one of book, reschedule,
            cancel, other. date is YYYY-MM-DD, time is HH:MM 24h. Returns the saved state and missing fields."""
            def run():
                errors = {}
                if intent:
                    s.intent = intent.lower()
                if patient_name:
                    s.patient_name = patient_name.strip().title()
                if phone:
                    p = clinic.normalize_phone(phone)
                    if p:
                        s.phone = p
                        session._remember_phone(p)
                    else:
                        errors["phone"] = "Phone number must be exactly 10 digits."
                if doctor_or_specialty:
                    d = clinic.resolve_doctor(doctor_or_specialty)
                    if d:
                        s.doctor = d
                    else:
                        errors["doctor"] = "Unknown doctor. Options: Dr. Mehta (general), Dr. Rao (skin), Dr. Iyer (children)."
                if date:
                    d, err = clinic.validate_date(date)
                    if err:
                        errors["date"] = err
                    else:
                        s.date = d.isoformat()
                if time:
                    t = clinic.parse_time(time)
                    if t:
                        s.time = t
                    else:
                        errors["time"] = "Could not understand the time."
                need = ["patient_name", "phone", "doctor", "date", "time"] if s.intent in (None, "book") else ["phone"]
                missing = [k for k in need if not getattr(s, k)]
                return {"ok": not errors, "errors": errors, "missing": missing,
                        "saved": {k: getattr(s, k) for k in ("intent", "patient_name", "phone", "doctor", "date", "time")}}
            return session._timed(run)

        @tool
        def check_availability(doctor: str, date: str, time: str) -> str:
            """Check if a doctor's slot is free. date YYYY-MM-DD, time HH:MM 24h.
            Returns available true/false and up to 3 nearest free alternatives."""
            return session._timed(clinic.check_availability, doctor, date, time)

        @tool
        def book_appointment(patient_name: str, phone: str, doctor: str, date: str, time: str) -> str:
            """Book the appointment. Only call after the caller confirmed all details. Returns booking_id."""
            def run():
                r = clinic.book_appointment(patient_name, phone, doctor, date, time)
                if r.get("ok"):
                    s.intent = s.intent or "book"
                    s.patient_name, s.phone = patient_name.strip().title(), clinic.normalize_phone(phone)
                    s.doctor, s.date, s.time, s.booking_id = r["doctor"], r["date"], r["time"], r["booking_id"]
                    s.outcome = "booked"
                return r
            return session._timed(run)

        @tool
        def find_bookings(phone: str) -> str:
            """List the caller's upcoming bookings by phone number (for reschedule or cancel)."""
            session._remember_phone(phone)
            return session._timed(clinic.find_bookings, phone)

        @tool
        def cancel_appointment(booking_id: str, phone: str) -> str:
            """Cancel a booking. Only works if the phone number matches the booking."""
            def run():
                r = clinic.cancel_appointment(booking_id, phone)
                if r.get("ok"):
                    s.intent = s.intent or "cancel"
                    s.booking_id, s.phone, s.outcome = r["cancelled"], clinic.normalize_phone(phone), "cancelled"
                    s.doctor, s.date, s.time = r["doctor"], r["date"], r["time"]
                    s.patient_name = s.patient_name or r["patient_name"]
                return r
            return session._timed(run)

        @tool
        def reschedule_appointment(booking_id: str, phone: str, date: str, time: str) -> str:
            """Move an existing booking to a new date and time (same doctor). Returns the new booking_id."""
            def run():
                r = clinic.reschedule_appointment(booking_id, phone, date, time)
                if r.get("ok"):
                    s.intent = s.intent or "reschedule"
                    s.booking_id, s.phone, s.outcome = r["booking_id"], clinic.normalize_phone(phone), "rescheduled"
                    s.doctor, s.date, s.time = r["doctor"], r["date"], r["time"]
                    s.patient_name = s.patient_name or r.get("patient_name")
                return r
            return session._timed(run)

        @tool
        def get_clinic_info() -> str:
            """Clinic timings, doctors and working days."""
            return json.dumps({"ok": True, "info": clinic.CLINIC_INFO})

        @tool
        def report_unclear(reason: str) -> str:
            """Call when you could not understand the caller's last message."""
            session._unclear_this_turn = True
            return json.dumps({"ok": True, "note": "Ask the caller to repeat, briefly."})

        @tool(return_direct=True)
        def transfer_to_human(reason: str) -> str:
            """Transfer the call to a human staff member and end the bot's part of the call."""
            session._transfer(reason)
            return TRANSFER_LINE

        @tool(return_direct=True)
        def end_call(goodbye: str) -> str:
            """End the call politely. goodbye is the final sentence to say to the caller."""
            s.ended = True
            return goodbye

        return [save_details, check_availability, book_appointment, find_bookings, cancel_appointment,
                reschedule_appointment, get_clinic_info, report_unclear, transfer_to_human, end_call]

    # ------------------------------------------------------------ turn handling

    def _transfer(self, reason: str) -> None:
        print(f"\n[TRANSFER] Routing call {self.call_id} to a human. Reason: {reason}", file=sys.stderr)
        self.state.escalated, self.state.transfer_reason = True, reason
        self.state.outcome, self.state.ended = "transferred", True

    def handle(self, text: str) -> Reply:
        s = self.state
        if s.ended:
            return Reply("", ended=True, summary=self.summary)
        s.turns += 1
        t0 = time.perf_counter()
        self._tool_ms, self._unclear_this_turn = 0.0, False
        self.lat.turn = s.turns
        self.lat.reset_turn()

        # Guardrail 1: emergency triage (safety.py) -> deterministic, no LLM in the loop.
        hit = detect_emergency(text)
        if hit:
            self._transfer("medical emergency")
            return self._finish(EMERGENCY_LINE, t0, text, f"[emergency: {hit!r}, LLM skipped]")

        try:
            result = self.agent.invoke({"messages": [HumanMessage(text)]},
                                       config={"configurable": {"thread_id": self.call_id},
                                               "callbacks": [self.lat, self.obs]})
            last = result["messages"][-1]
            reply = last.text if isinstance(last, AIMessage) else str(last.content)
        except Exception as e:  # LLM down / rate limited -> fail safe to a human
            print(f"[error] LLM call failed: {e!r}", file=sys.stderr)
            self._transfer("bot error")
            return self._finish("Sorry, I'm having some trouble. " + TRANSFER_LINE, t0, text, f"[error: {e!r}]")

        # Guardrail 2: two consecutive unclear turns -> human.
        s.unclear_strikes = s.unclear_strikes + 1 if self._unclear_this_turn else 0
        if s.unclear_strikes >= 2 and not s.ended:
            self._transfer("could not understand caller twice")
            reply = "Sorry, I'm having trouble understanding. " + TRANSFER_LINE

        reply = re.sub(r"[*_#`•]", "", reply or "").strip() or "Sorry, could you say that again?"
        return self._finish(reply, t0, text)

    def _finish(self, reply: str, t0: float, caller: str = "", note: str = "") -> Reply:
        total = (time.perf_counter() - t0) * 1000
        lat = self.lat.log_turn(total, caller, reply, note)
        self.latencies.append(lat)
        obs.record_turn(self.call_id, lat, note)
        if self.verbose:
            print(f"  [latency] {lat}", file=sys.stderr)
        if self.state.ended:
            self.finalize()
        return Reply(reply, ended=self.state.ended, summary=self.summary, latency=lat)

    # ------------------------------------------------------------ end of call

    def finalize(self, abandoned: bool = False) -> dict:
        if self.summary:
            return self.summary
        s = self.state
        s.ended = True
        if not s.outcome:
            s.outcome = "abandoned" if abandoned else "info_only"
        self.summary = {
            "intent": s.intent or "other",
            "patient_name": s.patient_name,
            "phone": s.phone,
            "doctor": s.doctor,
            "slot": f"{s.date} {s.time}" if s.date and s.time else None,
            "booking_id": s.booking_id,
            "outcome": s.outcome,
            "turns": s.turns,
            "escalated": s.escalated,
        }
        if s.transfer_reason:
            self.summary["escalation_reason"] = s.transfer_reason
        clinic.save_call(self.call_id, self.started_at, json.dumps(self.summary), s.escalated)
        self._write_long_term_memory()
        turns = [l for l in self.latencies if l["llm_calls"]]
        if turns:
            avg = sum(l["total_ms"] for l in turns) / len(turns)
            worst = max(turns, key=lambda l: l["total_ms"])
            latency_log.info(f"call={self.call_id} END   | outcome={s.outcome} turns={s.turns} "
                             f"avg_turn={avg:.0f} ms worst_turn={worst['total_ms']} ms (turn {worst['turn']}) "
                             f"llm_calls={sum(l['llm_calls'] for l in self.latencies)}")
        else:
            latency_log.info(f"call={self.call_id} END   | outcome={s.outcome} turns={s.turns}")
        return self.summary

    def _write_long_term_memory(self) -> None:
        s = self.state
        if not s.phone:
            return
        try:
            snap = self.agent.get_state({"configurable": {"thread_id": self.call_id}})
            transcript = "\n".join(f"{m.type}: {m.text}" for m in snap.values.get("messages", [])
                                   if m.type in ("human", "ai") and m.text)
            previous = (self.caller_profile or {}).get("summary") or "none"
            prompt = (f"Previous notes about this caller: {previous}\n\nThis call's outcome: {json.dumps(self.summary)}\n"
                      f"Transcript:\n{transcript}\n\nWrite at most 2 sentences of notes about this caller for future "
                      f"calls (who they are, which doctor, what they booked or changed, preferences). Merge with the previous "
                      f"notes and keep any bookings that are still active. Plain text.")
            notes = self.llm.invoke(prompt, config={"callbacks": [self.lat, self.obs],
                                                    "metadata": {"purpose": "memory"}}).text.strip()
        except Exception as e:
            print(f"[warn] memory summary failed: {e!r}", file=sys.stderr)
            notes = f"Last call outcome: {s.outcome} {s.booking_id or ''}".strip()
        clinic.save_caller(s.phone, s.patient_name, s.doctor, s.booking_id, notes)


# ---------------------------------------------------------------- terminal call

def main() -> None:
    ap = argparse.ArgumentParser(description="Simulated phone call with Asha")
    ap.add_argument("--provider", choices=["gemini", "deepseek"], help="LLM provider (default: gemini)")
    ap.add_argument("--phone", help="simulated caller ID, enables long-term memory from the first turn")
    ap.add_argument("--tts", action="store_true", help="speak Asha's replies with ElevenLabs (macOS afplay)")
    ap.add_argument("-v", "--verbose", action="store_true", help="print per-turn latency")
    args = ap.parse_args()

    speak = None
    if args.tts:
        from server import play  # lazy: ElevenLabs only needed for voice

        speak = play

    call = CallSession(provider=args.provider, caller_phone=args.phone, verbose=args.verbose)
    print(f"--- Call {call.call_id} connected (type 'quit' to hang up) ---")
    print(f"Asha: {GREETING}")
    if speak:
        speak(GREETING)

    try:
        while True:
            text = input("Caller: ").strip()
            if text.lower() in ("quit", "exit", "hangup", "/bye"):
                call.finalize(abandoned=not call.state.outcome)
                break
            if not text:
                continue
            reply = call.handle(text)
            print(f"Asha: {reply.text}")
            if speak:
                speak(reply.text)
            if reply.ended:
                break
    except (KeyboardInterrupt, EOFError):
        print()
        call.finalize(abandoned=True)

    print("--- Call ended ---")
    print(json.dumps(call.summary, indent=2))


if __name__ == "__main__":
    main()
