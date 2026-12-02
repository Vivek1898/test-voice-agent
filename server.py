"""FastAPI voice server for Asha: HTTP call API + ElevenLabs STT/TTS (+ Twilio webhook stretch).

Run:  uvicorn server:app --reload
  POST /calls                  {"caller_phone": "9876543210"?, "tts": true}  -> greeting (+ audio_url)
  POST /calls/{id}/turn        JSON {"text": "..."}  or multipart file field "audio"  -> reply (+ audio_url)
  GET  /calls/{id}/summary     -> JSON call summary
  GET  /audio/{file}           -> generated mp3
  POST /twilio/voice           -> TwiML entry point for a real phone number (set PUBLIC_BASE_URL)
"""
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import escape

from dotenv import load_dotenv
from elevenlabs.client import ElevenLabs
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from bot import GREETING, CallSession, _short, latency_log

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
        _eleven = ElevenLabs(api_key=os.getenv("TTS_ELEVEN_LABS"))
    return _eleven


# ---------------------------------------------------------------- ElevenLabs helpers

def tts(text: str) -> bytes:
    t0 = time.perf_counter()
    try:
        audio = b"".join(eleven().text_to_speech.convert(VOICE_ID, text=text, model_id=TTS_MODEL,
                                                         output_format="mp3_44100_128"))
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

app = FastAPI(title="Asha - CareFirst Clinic voice agent")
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
        if not request.url.path.startswith("/audio/"):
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
        transcript = stt(await upload.read(), upload.filename or "audio.wav")
        text = transcript
        want_tts = form.get("tts", "true") != "false"
    else:
        body = await request.json()
        text, want_tts = (body.get("text") or "").strip(), body.get("tts", True)
    if not text:
        raise HTTPException(400, "Empty caller turn")

    reply = call.handle(text)
    audio = tts_file(reply.text) if want_tts and reply.text else None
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
    return _twiml(reply.text, sid, hangup=reply.ended)
