"""FastAPI voice server for Asha: HTTP call API + ElevenLabs STT/TTS (+ Twilio webhook stretch).

Run:  uvicorn server:app --reload
  POST /calls                  {"caller_phone": "9876543210"?, "tts": true}  -> greeting (+ audio_url)
  POST /calls/{id}/turn        JSON {"text": "..."}  or multipart file field "audio"  -> reply (+ audio_url)
  GET  /calls/{id}/summary     -> JSON call summary
  GET  /audio/{file}           -> generated mp3
  GET  /dashboard              -> observability dashboard (obs.db)
  GET  /metrics/summary?window=1h, /metrics/calls/{id}  -> dashboard JSON
  POST /twilio/voice           -> TwiML entry point for a real phone number (set PUBLIC_BASE_URL)
"""
import os
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from xml.sax.saxutils import escape

from dotenv import load_dotenv
from elevenlabs.client import ElevenLabs
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

import obs
from bot import GREETING, CallSession, _short, latency_log, warm_llm

load_dotenv()

AUDIO_DIR = Path(__file__).with_name("audio")
AUDIO_DIR.mkdir(exist_ok=True)
VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "JBFqnCBsd6RMkjVDRZzb")
TTS_MODEL = os.getenv("ELEVENLABS_TTS_MODEL", "eleven_flash_v2_5")  # lowest-latency model
STT_MODEL = os.getenv("ELEVENLABS_STT_MODEL", "scribe_v1")

_eleven: ElevenLabs | None = None


def eleven() -> ElevenLabs:
    global _eleven
    if _eleven is None:
        _eleven = ElevenLabs(api_key=os.getenv("TTS_ELEVEN_LABS"), httpx_client=obs.httpx_client("elevenlabs"))
    return _eleven


# ---------------------------------------------------------------- ElevenLabs helpers

def tts(text: str) -> bytes:
    t0 = time.perf_counter()
    try:
        with obs.span("tts", provider="elevenlabs", model=TTS_MODEL) as sp:
            audio = b"".join(eleven().text_to_speech.convert(VOICE_ID, text=text, model_id=TTS_MODEL,
                                                             output_format="mp3_44100_128"))
            sp.fields["bytes_in"] = len(audio)
    except Exception as e:
        latency_log.info(f"API  ElevenLabs TTS | {(time.perf_counter() - t0) * 1000:7.0f} ms | ERROR {e!r}")
        raise
    latency_log.info(f"API  ElevenLabs TTS | {(time.perf_counter() - t0) * 1000:7.0f} ms | model={TTS_MODEL} "
                     f"chars={len(text)} bytes={len(audio)} | \"{_short(text, 60)}\"")
    return audio


def tts_file(text: str) -> str | None:
    """Synthesize to audio/<id>.mp3 and return its filename; None if TTS fails (call continues text-only)."""
    try:
        name = f"{uuid.uuid4().hex}.mp3"
        (AUDIO_DIR / name).write_bytes(tts(text))
        return name
    except Exception as e:
        print(f"[warn] TTS failed: {e!r}")
        return None


def stt(audio: bytes, filename: str = "audio.wav") -> str:
    t0 = time.perf_counter()
    try:
        with obs.span("stt", provider="elevenlabs", model=STT_MODEL) as sp:
            sp.fields["bytes_out"] = len(audio)
            text = (eleven().speech_to_text.convert(model_id=STT_MODEL, file=(filename, audio)).text or "").strip()
    except Exception as e:
        latency_log.info(f"API  ElevenLabs STT | {(time.perf_counter() - t0) * 1000:7.0f} ms | ERROR {e!r}")
        raise
    latency_log.info(f"API  ElevenLabs STT | {(time.perf_counter() - t0) * 1000:7.0f} ms | model={STT_MODEL} "
                     f"bytes={len(audio)} | \"{_short(text, 60)}\"")
    return text


def play(text: str) -> None:
    """Speak text locally (used by `python bot.py --tts`, macOS afplay)."""
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
            f.write(tts(text))
        subprocess.run(["afplay", f.name], check=False)
        os.unlink(f.name)
    except Exception as e:
        print(f"[warn] TTS playback failed: {e!r}")


# ---------------------------------------------------------------- HTTP call API

def _prewarm() -> None:
    """Open the LLM and ElevenLabs connections (DNS + TCP + TLS) so the first caller doesn't pay for it."""
    try:
        warm_llm()
        with obs.span("warmup", provider="elevenlabs"):
            eleven().models.list()
    except Exception as e:
        print(f"[warn] prewarm failed: {e!r}")


@asynccontextmanager
async def lifespan(_app):
    if os.getenv("ASHA_PREWARM", "1") != "0":
        threading.Thread(target=_prewarm, name="prewarm", daemon=True).start()
    yield


app = FastAPI(title="Asha - CareFirst Clinic voice agent", lifespan=lifespan)
sessions: dict[str, CallSession] = {}


@app.middleware("http")
async def log_requests(request: Request, call_next):
    """One line per HTTP request: method, path, status and wall time (STT + LLM + TTS for a turn)."""
    t0 = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        if not request.url.path.startswith(("/audio/", "/metrics/", "/dashboard")):
            latency_log.info(f"HTTP {request.method} {request.url.path} | {(time.perf_counter() - t0) * 1000:7.0f} ms "
                             f"| status={status}")


class StartCall(BaseModel):
    caller_phone: str | None = None
    provider: str | None = None
    tts: bool = True


def _session(call_id: str) -> CallSession:
    if call_id not in sessions:
        raise HTTPException(404, "Unknown call_id")
    return sessions[call_id]


@app.post("/calls")
def start_call(body: StartCall):
    call = CallSession(provider=body.provider, caller_phone=body.caller_phone)
    sessions[call.call_id] = call
    with obs.scope(call.call_id, 0):
        audio = tts_file(GREETING) if body.tts else None
    return {"call_id": call.call_id, "text": GREETING, "audio_url": audio and f"/audio/{audio}"}


@app.post("/calls/{call_id}/turn")
async def turn(call_id: str, request: Request):
    call = _session(call_id)
    want_tts, transcript = True, None
    if request.headers.get("content-type", "").startswith("multipart/"):
        form = await request.form()
        upload = form.get("audio")
        if upload is None:
            raise HTTPException(400, "multipart request needs an 'audio' file field")
        audio_bytes = await upload.read()

        def _stt():
            with obs.scope(call_id, call.state.turns + 1):
                return stt(audio_bytes, upload.filename or "audio.wav")
        transcript = await run_in_threadpool(_stt)  # blocking SDK call off the event loop
        text = transcript
        want_tts = form.get("tts", "true") != "false"
    else:
        body = await request.json()
        text, want_tts = (body.get("text") or "").strip(), body.get("tts", True)
    if not text:
        raise HTTPException(400, "Empty caller turn")

    def _respond():  # LLM + TTS are blocking: run in a worker thread so other calls keep flowing
        r = call.handle(text)
        with obs.scope(call_id, call.state.turns):
            a = tts_file(r.text) if want_tts and r.text else None
        return r, a
    reply, audio = await run_in_threadpool(_respond)
    return {"caller_text": text, "transcribed": transcript is not None, "text": reply.text,
            "audio_url": audio and f"/audio/{audio}", "ended": reply.ended, "summary": reply.summary,
            "latency": reply.latency}


@app.post("/calls/{call_id}/end")
def end_call(call_id: str):
    return _session(call_id).finalize(abandoned=True)


@app.get("/calls/{call_id}/summary")
def summary(call_id: str):
    call = _session(call_id)
    return {"summary": call.summary, "state": call.state.__dict__, "latencies": call.latencies}


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard():
    return obs.DASHBOARD_HTML


@app.get("/metrics/summary")
def metrics_summary(window: str = "1h"):
    return obs.summary(window)


@app.get("/metrics/calls/{call_id}")
def metrics_call(call_id: str):
    return {"call_id": call_id, "events": obs.call_events(call_id)}


@app.get("/audio/{name}")
def audio(name: str):
    path = AUDIO_DIR / Path(name).name  # strip any path components
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type="audio/mpeg")


# ---------------------------------------------------------------- Twilio (stretch)

def _twiml(text: str, call_sid: str, hangup: bool) -> Response:
    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    audio = tts_file(text) if base else None
    say = f"<Play>{base}/audio/{audio}</Play>" if audio else f"<Say>{escape(text)}</Say>"
    if hangup:
        body = f"{say}<Hangup/>"
    else:
        body = (f'<Gather input="speech" action="/twilio/gather" method="POST" speechTimeout="auto" '
                f'language="en-IN">{say}</Gather><Redirect method="POST">/twilio/gather</Redirect>')
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response>{body}</Response>',
                    media_type="application/xml")


@app.post("/twilio/voice")
async def twilio_voice(request: Request):
    form = await request.form()
    sid = form.get("CallSid", uuid.uuid4().hex)
    sessions[sid] = CallSession(caller_phone=form.get("From"))
    with obs.scope(sessions[sid].call_id, 0):
        return _twiml(GREETING, sid, hangup=False)


@app.post("/twilio/gather")
async def twilio_gather(request: Request):
    form = await request.form()
    sid = form.get("CallSid")
    call = sessions.get(sid)
    if call is None:
        return _twiml("Sorry, this call has expired. Please call again.", sid, hangup=True)
    speech = (form.get("SpeechResult") or "").strip()
    reply = call.handle(speech or "(silence)")
    with obs.scope(call.call_id, call.state.turns):
        return _twiml(reply.text, sid, hangup=reply.ended)
