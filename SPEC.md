# Asha — CareFirst Clinic AI Calling Bot · Spec & Plan

Today's date for the bot is fixed: **Tuesday, 1 December 2026** (passed into the system prompt, never `datetime.now()`).

---

## 1. Scope

| Must-have (Parts A–D) | Stretch (Part E) we are doing |
|---|---|
| Terminal call: `python bot.py` (each `Caller:` line is one turn) | FastAPI server exposing the same agent over HTTP |
| Book / reschedule / cancel / other intents | ElevenLabs TTS (bot voice) + ElevenLabs Scribe STT (caller audio) |
| Tool-calling agent (LangChain + Claude) | Long-term caller memory across calls (SQLite) |
| Code-level guardrails + escalation | Per-turn latency logging (LLM time vs. tool time) |
| JSON call summary at the end | Twilio `<Gather>` webhook (design only, if time allows) |

Non-goals: real telephony in the core demo, auth, multi-clinic support.

---

## 2. Stack

- **Python 3.10+**, **FastAPI** + `uvicorn`
- **LangChain v1** (`langchain`, `langchain-google-genai`, `langgraph-checkpoint-sqlite`; optionally `langchain-deepseek`)
- **LLM: Gemini Flash (primary)**, e.g. `ChatGoogleGenerativeAI(model="gemini-2.5-flash", temperature=0.2)`. Use the newest Flash model your key has access to. It has fast first-token latency (which matters for voice), reliable native parallel tool calling, and a free tier for dev.
- **DeepSeek (swap-in):** `ChatDeepSeek(model="deepseek-chat")`. It's cheap and its tool calling works, but it's less consistent on multi-step tool loops and latency from India is higher. Avoid `deepseek-reasoner` for this bot: it's too slow for voice and has weaker tool support.
- **Provider switch:** one env var. `LLM_PROVIDER=gemini|deepseek` goes into `init_chat_model("google_genai:gemini-2.5-flash")` / `init_chat_model("deepseek:deepseek-chat")`, so the agent code doesn't change.
- Turn off or minimise "thinking" on Flash (`thinking_budget=0`, or a low value) to keep turns under about 1 second.
- **SQLite** (`clinic.db`): clinic data, appointments, calls, conversation checkpoints, long-term memory
- **ElevenLabs** (`elevenlabs` SDK): `text_to_speech.convert` (model `eleven_flash_v2_5`, the low-latency one) and `speech_to_text.convert` (Scribe)
- Env: `LLM_PROVIDER`, `GOOGLE_API_KEY` (or `DEEPSEEK_API_KEY`), `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`

---

## 3. Files (3, as the test allows)

```
clinic.py   SQLite schema + seed, validators, tool functions (pure Python, no LLM)
bot.py      LangChain agent, system prompt, memory, guardrails, call summary, terminal loop (__main__)
server.py   FastAPI app + ElevenLabs STT/TTS, calls into bot.CallSession
README.md   5 lines: install, env vars, run CLI, run server, test cases
```

---

## 4. Data model (SQLite)

```sql
doctors(name PK, specialty, days TEXT /* "Mon,Tue,..." */, start TEXT, end TEXT, slot_min INT)
appointments(booking_id PK /* CF-1042 */, patient_name, phone, doctor, date, time,
             status /* booked|cancelled */, created_at)
calls(call_id PK, started_at, ended_at, summary_json, escalated INT)
caller_memory(phone PK, name, preferred_doctor, last_booking_id, summary TEXT, updated_at)
-- LangGraph SqliteSaver adds its own checkpoint tables (short-term memory per call)
```

**Seed data**

| Doctor | Specialty | Days | Hours | Slot |
|---|---|---|---|---|
| Dr. Mehta | General Physician | Mon–Sat | 09:00–13:00 | 15 min |
| Dr. Rao | Dermatologist | Mon, Wed, Fri | 14:00–18:00 | 20 min |
| Dr. Iyer | Pediatrician | Tue, Thu, Sat | 10:00–14:00 | 15 min |

Pre-booked slots, so the "slot taken" path can be tested: Dr. Mehta 2026-12-03 10:00 and 10:15, Dr. Rao 2026-12-02 14:00, Dr. Iyer 2026-12-03 10:00. One existing booking `CF-1001` (phone `9876543210`) for the cancel and reschedule demo. Booking IDs count up from `CF-1042`.

---

## 5. Tools (`clinic.py`, wrapped with `@tool` in `bot.py`)

Every tool validates its arguments **in code** and returns JSON `{ok, ..., error?}`. On a validation error it returns a helpful `error` string, which the LLM then says to the caller in its own words.

| Tool | Behaviour |
|---|---|
| `save_details(name?, phone?, doctor_or_specialty?, date?, time?)` | Validates and stores fields in `CallState` (phone must be 10 digits, specialty maps to a doctor, date is ISO). Overwrites a field when the caller corrects it. Returns the current state plus what is still missing. |
| `check_availability(doctor, date, time)` | Rejects past dates, Sundays, days the doctor doesn't work, out-of-hours times and times off the slot grid. Returns `available` and `alternatives` (up to 3 nearest free slots, searching forward up to 7 days). |
| `book_appointment(patient_name, phone, doctor, date, time)` | Re-checks availability (so the LLM can't skip the check), inserts the row, returns `booking_id`. |
| `find_bookings(phone)` | Lists active bookings for reschedule/cancel. |
| `cancel_appointment(booking_id, phone)` | Cancels only when the phone matches. |
| `reschedule_appointment(booking_id, phone, date, time)` | Checks the new slot, then cancels and books in one transaction. Returns the new booking ID. |
| `get_clinic_info(topic)` | Timings, doctors, address. Answers side questions like "what are your timings?". |
| `report_unclear(reason)` | The LLM calls this when it couldn't understand the caller. Feeds the 2-strike counter. |
| `transfer_to_human(reason)` | Prints the transfer message, sets `escalated=true` and ends the call. |
| `end_call(outcome)` | Ends the call politely and triggers the summary. |

**Date and time parsing:** the LLM resolves "tomorrow" or "next Monday" to ISO dates using today's date from the prompt. The code then re-validates the ISO string with `datetime.strptime` and never trusts it blindly.

---

## 6. Agent design (`bot.py`)

### 6.1 System prompt (summary)
- Persona: Asha, a warm receptionist at CareFirst Clinic. Replies are at most 2 short sentences, speech-friendly: no markdown, lists or emojis. Ask one question at a time.
- Today is Tuesday, 1 December 2026, timezone Asia/Kolkata. Resolve relative dates against today.
- Flow: identify intent, then collect name, phone, doctor and date/time one at a time (calling `save_details` after each answer), then `check_availability`, offer alternatives if needed, confirm everything ("Just to confirm…"), and only after an explicit yes call `book_appointment` and read out the booking ID.
- Never invent slots, availability or booking IDs; they only come from tools.
- If the caller asks for a human or is angry, call `transfer_to_human`. Call `report_unclear` when you can't understand what the caller said.
- Dynamic block, appended each turn: the current `CallState` JSON, the summary of earlier turns, and known-caller context from long-term memory.

### 6.2 Memory

| Layer | What | Where | How it reaches the LLM |
|---|---|---|---|
| **Short-term (working)** | Full message history of this call, including tool calls and results | LangGraph `SqliteSaver`, `thread_id = call_id` | The last ~12 messages are sent verbatim, trimmed so tool-call/tool-result pairs stay together |
| **Structured slot state** | `CallState{intent, name, phone, doctor, date, time, booking_id, unclear_strikes, escalated, turns}` | Python object, mirrored to the `calls` row | Injected into the system prompt every turn. This is what makes corrections ("actually make it Friday") reliable even after trimming. |
| **Summarization (in-call)** | A running summary of older turns once history passes ~20 messages | LangChain `SummarizationMiddleware` (or one manual `llm.invoke` that summarizes the old turns) | Replaces the old messages with "Earlier in this call: …" |
| **Long-term (cross-call)** | Per-caller profile: name, preferred doctor, last booking, a 2-sentence summary of past calls | `caller_memory` table, keyed by phone | Looked up when the phone is known (caller ID on Twilio, or after `save_details(phone)`) and injected as "Returning caller: …". Written at end of call by an LLM summarization pass plus the structured fields. |

Trade-off: the brief says "keep full conversation history". We do: the full history is persisted in SQLite and is what the summary is built from. The LLM sees a window plus summary plus slot state, which keeps latency flat on long calls. A normal 10-turn call never triggers summarization.

### 6.3 Turn pipeline (`CallSession.handle(text) -> Reply`)

1. `turns += 1`, start a timer.
2. **Emergency check (code, before the LLM):** keyword and phrase list (chest pain, bleeding, emergency, unconscious, can't breathe, stroke, suicide, and the Hinglish forms *seene mein dard* and *khoon*). On a match, reply "Please call 108 or 112 right away…", then `transfer_to_human("medical emergency")`. The LLM is skipped so this path is deterministic.
3. Invoke the agent with the user message, the dynamic prompt and the tools. The agent runs the tool loop until a final text reply.
4. **2-strike rule (code):** if `report_unclear` was called this turn, `strikes += 1`, otherwise reset to 0. At 2 strikes, transfer to a human.
5. If `transfer_to_human` or `end_call` fired, finalize: build the summary, write the long-term memory, close the call.
6. Log latency: `{turn, llm_ms, tool_ms, total_ms}`.
7. Return `Reply{text, ended, summary?}`.

Error handling: wrap the LLM call (rate limits, timeouts, and malformed tool calls, retried once). On failure, say "Sorry, I'm having trouble, let me connect you to a colleague" and transfer. A tool exception is returned to the LLM as an error result instead of crashing the call.

### 6.4 Call summary (Part D)

Printed as JSON at end of call and stored in `calls.summary_json`:

```json
{"intent":"book","patient_name":"Ravi Kumar","phone":"9876543210","doctor":"Dr. Mehta",
 "slot":"2026-12-03 10:15","booking_id":"CF-1042","outcome":"booked","turns":9,"escalated":false}
```

`outcome` is one of `booked | rescheduled | cancelled | info_only | transferred | abandoned`. It is built from `CallState`, not LLM free text, so it can't hallucinate.

---

## 7. FastAPI + ElevenLabs (`server.py`)

| Endpoint | Purpose |
|---|---|
| `POST /calls` | Start a call (optional `caller_phone` for caller-ID memory). Returns `call_id`, greeting text and `audio_url`. |
| `POST /calls/{id}/turn` | Body is `{"text": ...}` **or** a multipart `audio` file. Audio goes through ElevenLabs STT first. Returns `{text, audio_url, ended, summary?, latency}`. |
| `GET /calls/{id}/summary` | The JSON summary. |
| `GET /audio/{file}` | Serves the generated TTS mp3s. |
| `POST /twilio/voice` *(stretch)* | Returns TwiML `<Gather input="speech">` posting back to `/twilio/gather`, which runs the turn and replies with `<Play>` of the ElevenLabs audio. |

`CallSession` objects are kept in a dict keyed by `call_id` (fine for a single process). They can be rebuilt from SQLite after a restart. If TTS fails, the response falls back to text-only.

---

## 8. Test scenarios (demo the first two live)

1. **Happy path booking with a taken slot:** "Book Dr. Mehta tomorrow 10 am". Today is Tuesday, so tomorrow is Wed 2 Dec. That slot is free and the booking is confirmed. Variant: "Thursday 10" is taken, the bot offers 10:30/10:45/11:00, the caller picks one, then confirm, book and get `CF-1042`.
2. **Emergency:** "my father has chest pain". The bot gives the 108/112 advice and transfers. The summary shows `escalated: true`.
3. Correction mid-flow: "actually make it Friday" updates the state and re-checks availability.
4. Side question: "what are your timings?" gets an answer, then the bot resumes the flow.
5. Sunday or past date: "this Sunday" is rejected with the next working day offered.
6. Bad phone: "98765" is re-asked politely (rejected by code validation).
7. Two gibberish turns in a row lead to a transfer.
8. Cancel `CF-1001` with the wrong phone (refused), then with the right phone (cancelled).
9. Returning caller: call again with `9876543210` and Asha greets them by name and suggests Dr. Mehta.

---

## 9. Plan

### Live 45-minute version (core only, in `bot.py` + `clinic.py`)

| Time | Step |
|---|---|
| 0–5 | Write the flow as a comment block. Fix today's date. Agree on the 3-file layout. |
| 5–15 | `clinic.py`: schema and seed, `validate_phone/date/time`, `slots_for(doctor, date)`, the 4 required tools plus `save_details` and `report_unclear`. |
| 15–30 | `bot.py`: system prompt, `create_agent(model, tools, checkpointer=SqliteSaver)`, `CallState`, terminal loop. Test the happy path. |
| 30–37 | Emergency pre-check, 2-strike counter, LLM error fallback. Test emergency and gibberish. |
| 37–40 | Summary builder and print. |
| 40–45 | Demo scenarios 1 and 2, explain trade-offs (code-side validation, slot state vs. long context, deterministic emergency path). |

### Full build (afterwards, ~2–3 h)
1. Add `find_bookings`, `reschedule_appointment`, `get_clinic_info`, `end_call`.
2. Summarization middleware and the `caller_memory` read/write.
3. `server.py`: FastAPI endpoints, ElevenLabs TTS, then STT.
4. Latency logging. Run all 9 scenarios through `POST /calls/{id}/turn` with a small script.
5. Twilio webhook (stretch).

### Risks and mitigations
- **Latency for voice:** Flash with thinking off, a short message window and `eleven_flash_v2_5`. Stream the TTS if needed.
- **Flash models sometimes answer in text instead of calling the tool** (for example "That slot is free!" without calling `check_availability`). The system prompt says "always call check_availability before stating availability", and `book_appointment` re-checks the slot itself in code anyway.
- **LLM skips the confirm step:** `book_appointment` refuses unless `CallState.confirmed` is set by a `confirm_details` call, or at least re-checks availability.
- **Relative-date mistakes:** code re-validates every date, and the confirm step reads back the weekday ("Thursday, 3 December").
