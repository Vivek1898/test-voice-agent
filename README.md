# Asha: CareFirst Clinic AI Calling Bot

Asha is an AI voice receptionist that books, reschedules and cancels clinic appointments over a multi-turn conversation.
It runs as a terminal-simulated call (`python bot.py`) or as a FastAPI voice server that uses ElevenLabs for speech-to-text and text-to-speech, with an optional Twilio phone webhook.

- **LLM:** Gemini (default) or DeepSeek, via LangChain tool calling
- **Storage:** SQLite (`clinic.db`) for doctors, appointments, calls, per-call conversation history and long-term caller memory
- **Voice:** ElevenLabs `eleven_flash_v2_5` (TTS) and `scribe_v1` (STT)
- **Today's date (fixed for the test):** Tuesday, 1 December 2026

---

## 1. Setup

```bash
cd test-voice
python3 -m venv .venv          # skip if .venv already exists
source .venv/bin/activate
pip install -r requirements.txt
```

Create a `.env` file in the project root:

```env
# Required
LLM_GEMINI=your-gemini-api-key
LLM_DEEPSEEK=your-deepseek-api-key
TTS_ELEVEN_LABS=your-elevenlabs-api-key
GEMINI_MODEL=gemini-3.8-flash          # gemini-3.5-flash-lite is faster for voice

# Optional
LLM_PROVIDER=gemini                    # gemini | deepseek
DEEPSEEK_MODEL=deepseek-chat
ELEVENLABS_VOICE_ID=JBFqnCBsd6RMkjVDRZzb
ELEVENLABS_TTS_MODEL=eleven_flash_v2_5
ELEVENLABS_STT_MODEL=scribe_v1
LATENCY_LOG=logs/latency.log
PUBLIC_BASE_URL=https://xxxx.ngrok-free.app   # only for the Twilio webhook
```

---

## 2. Terminal call (core demo)

Each `Caller:` line is one spoken turn. Type `quit` or press Ctrl+C to hang up. The JSON call summary prints at the end.

```bash
python bot.py                        # basic text call
python bot.py -v                     # print per-turn latency in the terminal
python bot.py --phone 9876543210     # simulate caller ID (loads long-term memory)
python bot.py --tts                  # Asha speaks through ElevenLabs (macOS afplay)
python bot.py --provider deepseek    # use DeepSeek instead of Gemini
GEMINI_MODEL=gemini-3.5-flash-lite python bot.py -v   # try another model for one run
```

Example summary:

```json
{
  "intent": "book",
  "patient_name": "Ravi Kumar",
  "phone": "9876543210",
  "doctor": "Dr. Mehta",
  "slot": "2026-12-03 10:30",
  "booking_id": "CF-1042",
  "outcome": "booked",
  "turns": 4,
  "escalated": false
}
```

---

## 3. Voice API server (FastAPI)

### Start

```bash
uvicorn server:app --reload --port 8000              # local development
uvicorn server:app --host 0.0.0.0 --port 8000        # reachable from your network
```

Interactive API docs: http://localhost:8000/docs

### Endpoints

| Method | Path | Body | Returns |
|---|---|---|---|
| `POST` | `/calls` | `{"caller_phone": "9876543210"?, "provider": "gemini"?, "tts": true}` | `call_id`, greeting text, `audio_url` |
| `POST` | `/calls/{call_id}/turn` | JSON `{"text": "...", "tts": true}` **or** multipart `audio=@file` | reply text, `audio_url`, `ended`, `summary`, `latency` |
| `POST` | `/calls/{call_id}/end` | – | final JSON summary (caller hung up) |
| `GET` | `/calls/{call_id}/summary` | – | summary, call state, per-turn latencies |
| `GET` | `/audio/{file}` | – | generated mp3 |

### Try it with curl

```bash
# 1. Start a call
curl -s -X POST localhost:8000/calls -H 'content-type: application/json' -d '{}'
# -> {"call_id":"6ab93cfbe1af","text":"Hello, thank you for calling ...","audio_url":"/audio/....mp3"}

CALL=6ab93cfbe1af   # use the call_id from step 1

# 2. Text turn
curl -s -X POST localhost:8000/calls/$CALL/turn \
  -H 'content-type: application/json' \
  -d '{"text": "I want to book Dr. Mehta tomorrow at 10 am"}'

# 3. Audio turn (ElevenLabs STT -> agent -> ElevenLabs TTS)
curl -s -X POST localhost:8000/calls/$CALL/turn -F "audio=@recording.mp3"

# 4. Listen to Asha's reply (macOS)
curl -s -o reply.mp3 localhost:8000/audio/<file>.mp3 && afplay reply.mp3

# 5. Summary
curl -s localhost:8000/calls/$CALL/summary

# Returning caller (long-term memory from caller ID)
curl -s -X POST localhost:8000/calls -H 'content-type: application/json' \
  -d '{"caller_phone": "9876543210"}'
```

---

## 4. Telephony webhook (Twilio)

> Stretch goal. The endpoints are implemented but have not been tested against a live Twilio number.

Flow: Twilio calls `POST /twilio/voice`, the server replies with the greeting inside a TwiML `<Gather input="speech">`, and Twilio posts the caller's transcribed speech to `POST /twilio/gather`. The agent then replies with `<Play>` (ElevenLabs audio) or `<Say>`, and this repeats until the call ends with `<Hangup/>`.

### Setup

```bash
# Terminal 1: start the server
uvicorn server:app --host 0.0.0.0 --port 8000

# Terminal 2: expose it publicly
ngrok http 8000
# copy the https URL, e.g. https://ab12cd34.ngrok-free.app
```

1. Set `PUBLIC_BASE_URL=https://ab12cd34.ngrok-free.app` in `.env` and restart the server. This lets Twilio fetch the ElevenLabs audio; without it the bot falls back to Twilio's `<Say>` voice.
2. In the Twilio Console, open **Phone Numbers**, choose your number, then **Voice Configuration**. Under **A call comes in**, choose Webhook, enter `https://ab12cd34.ngrok-free.app/twilio/voice`, and select HTTP `POST`.
3. Call the number.

### Test the webhooks locally (no Twilio account needed)

```bash
# Incoming call (Twilio sends form-encoded data)
curl -s -X POST localhost:8000/twilio/voice \
  -d CallSid=CA123 -d From=+919876543210

# Caller speech turn
curl -s -X POST localhost:8000/twilio/gather \
  -d CallSid=CA123 -d "SpeechResult=I want to book Dr. Mehta tomorrow at 10 am"
```

| Webhook | Twilio params used | Response |
|---|---|---|
| `POST /twilio/voice` | `CallSid`, `From` (caller ID, used for long-term memory) | TwiML greeting + `<Gather>` |
| `POST /twilio/gather` | `CallSid`, `SpeechResult` | TwiML reply + `<Gather>`, or `<Hangup/>` when the call ends |

---

## 5. Latency log

Every LLM call, tool call, ElevenLabs request and HTTP request is written to `logs/latency.log`.

```bash
tail -f logs/latency.log                    # watch live
grep "TURN" logs/latency.log                # per-turn rollups only
grep "LLM" logs/latency.log                 # every model call
grep "API" logs/latency.log                 # ElevenLabs STT / TTS calls
grep "END" logs/latency.log                 # per-call averages
```

Example:

```
15:17:53.967 | call=d7ed54badce0 turn=1  | LLM  agent     |    6755 ms | model=gemini-3.8-flash in=1422 out=340 | tool_calls=save_details,check_availability
15:17:53.977 | call=d7ed54badce0 turn=1  | TOOL check_availability     |     5.9 ms
15:17:57.218 | call=d7ed54badce0 turn=1  | TURN total=10012 ms llm=9992 ms (2 calls) tool=9 ms ...
15:18:24.477 | API  ElevenLabs TTS |     606 ms | model=eleven_flash_v2_5 chars=86
```

---

## 6. Observability

`obs.py` records every outbound API request and every LLM, tool, TTS, STT and turn event in a separate SQLite file, `obs.db`. It is kept apart from `clinic.db` so the two don't compete for locks. Writes go through a background thread and never fail a call. Digits in stored error text are masked.

```bash
uvicorn server:app --port 8000
open http://localhost:8000/dashboard             # refreshes every 10 s, follows the light/dark theme
curl -s 'localhost:8000/metrics/summary?window=1h'   # the same data as JSON (window: 15m, 1h, 6h, 24h, 7d)
curl -s localhost:8000/metrics/calls/<call_id>       # one call's events
sqlite3 obs.db "select kind, provider, purpose, status, ttfb_ms, total_ms, connection_reused from events order by id desc limit 20"
```

CLI calls (`python bot.py`) are recorded too. Start the server to see them on the dashboard.

How it works: the Gemini, DeepSeek and ElevenLabs SDKs each get an httpx client built by `obs.py`. That client turns on httpcore's `trace` extension, so every HTTP request is split into network phases. The LLM client is one cached instance per (provider, model) for the whole process, and idle connections are kept for `HTTP_KEEPALIVE_S` seconds (default 90; httpx's default is 5). The server pre-warms the LLM and ElevenLabs connections at startup (set `ASHA_PREWARM=0` to turn this off).

| Panel | Meaning |
|---|---|
| Tiles | Calls, overall error rate, turn p50/p95, LLM p50, connection-reuse rate and HTTP request count for the selected window |
| Error rate over time | % of events with `status=error`, by `kind/provider`. Errors include HTTP 4xx/5xx (even when the SDK retried and recovered), LLM, TTS and STT exceptions, and tools that returned `ok:false` (`error_type=tool_result`; a tool crash is `exception`) |
| Latency p50 / p95 by kind | `total_ms` for turn, llm, tool, tts, stt and raw http requests |
| Where the time goes | Average time per successful LLM, TTS or STT op, split into `dns`, `connect` and `tls` (new connections only), `send` (upload), `ttfb` (waiting for the server, i.e. model inference or synthesis), `download` (response body; for TTS this includes streamed synthesis) and `app` (SDK work, retries and backoff outside HTTP) |
| Connection reuse | Share of HTTP requests sent on an already-open (keep-alive) connection, per provider, plus the setup cost (DNS + TCP + TLS) when a new connection is opened |
| Call waterfall | Timeline of the selected call: turns, LLM calls, tools, TTS, STT and each HTTP request. A hollow HTTP bar means a new connection was opened; red means an error |
| Recent errors | The last 50 error events with call, turn, kind, type, HTTP status and masked message |

DNS time is measured with a `getaddrinfo` call made just before httpcore opens a new connection. That call warms the OS resolver cache, so the `connect` figure is close to pure TCP time.

---

## 7. Reset and maintenance

```bash
rm -f clinic.db && rm -rf audio logs     # fresh seed data, next booking ID is CF-1042 again
rm -f obs.db*                            # clear observability history
sqlite3 clinic.db "select * from appointments where status='booked'"
sqlite3 clinic.db "select phone, name, summary from caller_memory"
sqlite3 clinic.db "select call_id, summary_json from calls"
```

---

## 8. Test scenarios

| # | Say | Expected |
|---|---|---|
| 1 | "Book Dr. Mehta Thursday 10 am" | Slot taken, so 3 alternatives are offered, then confirm, book and read out `CF-1042` |
| 2 | "My father has chest pain" | Advises calling 108/112 and transfers (the LLM is skipped) |
| 3 | Two gibberish turns | Transfers to a human |
| 4 | "Actually make it Wednesday" | Updates the date and re-checks availability |
| 5 | "This Sunday" / a past date | Rejected, with the next working slots offered |
| 6 | Phone "98765" | Asks again for a 10-digit number |
| 7 | "What are your timings?" | Answers, then resumes the booking |
| 8 | Cancel `CF-1001` with the wrong phone, then `9876543210` | Refused, then cancelled |
| 9 | `python bot.py --phone 9876543210` | Greets the returning caller by name |

---

## 9. Project layout

```
clinic.py         SQLite schema + seed, validators, tool logic (no LLM)
bot.py            LangChain agent, prompt, memory, guardrails, latency logging, terminal call
server.py         FastAPI + ElevenLabs STT/TTS + Twilio webhooks + /dashboard
obs.py            HTTP phase tracing, event store (obs.db), metrics API, dashboard page
SPEC.md           design spec and plan
clinic.db         created automatically on first run
logs/latency.log  created automatically
obs.db            observability events, created automatically
audio/            generated TTS mp3s
```
