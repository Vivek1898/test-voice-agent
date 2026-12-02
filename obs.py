"""Observability for Asha: per-request network phases, op/turn timings and errors -> obs.db (SQLite).

How it works
  * Every outbound HTTP request (Gemini, DeepSeek, ElevenLabs) goes through an httpx/httpx2 client built here.
    A request event hook attaches httpcore's `trace` extension, which reports connect_tcp / start_tls /
    send_request_* / receive_response_headers / receive_response_body / response_closed events.
    From those we derive dns, connect, tls, send, ttfb (server processing), download, total and whether
    the connection was reused (no connect_tcp event = keep-alive hit).
    DNS: httpcore resolves inside connect_tcp, so on a *new* connection we time socket.getaddrinfo() just
    before it; that warms the OS resolver cache, so connect_tcp is then ~pure TCP.
  * Logical ops (llm, tool, tts, stt, turn) are written as their own rows. An op "span" lives in a
    ContextVar; HTTP requests made inside it add their phases to it, so an llm row carries the summed
    network phases of its HTTP attempts plus app_overhead_ms = op wall time - HTTP time.
  * Writes go through a queue to one background thread (one sqlite connection, WAL). Recording never raises.
  * Free text that could contain caller data (error messages, notes) has every digit masked.
"""
from __future__ import annotations

import atexit
import contextvars
import json
import math
import os
import queue
import re
import socket
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from langchain_core.callbacks import BaseCallbackHandler

OBS_DB = Path(os.getenv("OBS_DB", Path(__file__).with_name("obs.db")))
# httpx default keepalive_expiry is 5 s: shorter than one LLM turn or a caller's pause, so pooled
# connections were expiring between requests. Servers still close idle sockets; httpcore detects that.
KEEPALIVE_S = float(os.getenv("HTTP_KEEPALIVE_S", "90"))
TIME_DNS = os.getenv("OBS_DNS", "1") != "0"

COLUMNS = ["ts", "call_id", "turn", "kind", "provider", "model", "purpose", "status", "error_type",
           "error_message", "dns_ms", "connect_ms", "tls_ms", "send_ms", "ttfb_ms", "download_ms", "total_ms",
           "app_overhead_ms", "connection_reused", "http_status", "input_tokens", "output_tokens", "bytes_in",
           "bytes_out", "host", "method", "path", "http_count"]
PHASES = ["dns_ms", "connect_ms", "tls_ms", "send_ms", "ttfb_ms", "download_ms"]

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,              -- start time, unix epoch seconds
    call_id TEXT, turn INTEGER,
    kind TEXT NOT NULL,            -- llm | tool | tts | stt | http | turn
    provider TEXT, model TEXT, purpose TEXT,
    status TEXT NOT NULL DEFAULT 'ok',   -- ok | error
    error_type TEXT, error_message TEXT,
    dns_ms REAL, connect_ms REAL, tls_ms REAL, send_ms REAL, ttfb_ms REAL, download_ms REAL,
    total_ms REAL, app_overhead_ms REAL,
    connection_reused INTEGER, http_status INTEGER,
    input_tokens INTEGER, output_tokens INTEGER, bytes_in INTEGER, bytes_out INTEGER,
    host TEXT, method TEXT, path TEXT, http_count INTEGER);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS events_call ON events(call_id, ts);
CREATE INDEX IF NOT EXISTS events_kind ON events(kind, ts);
"""


def mask(text: Any, n: int = 300) -> str | None:
    if text is None:
        return None
    text = re.sub(r"\d", "#", " ".join(str(text).split()))
    return text if len(text) <= n else text[: n - 1] + "…"


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 2)


# ---------------------------------------------------------------- writer

class _Writer:
    def __init__(self, path: Path):
        self.path = path
        self.q: queue.SimpleQueue = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        try:
            with self._connect() as conn:
                conn.executescript(SCHEMA)
        except Exception as e:  # observability must never break the app
            print(f"[obs] init failed: {e!r}")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def put(self, row: dict) -> None:
        try:
            if self._thread is None:
                with self._lock:
                    if self._thread is None:
                        self._thread = threading.Thread(target=self._run, name="obs-writer", daemon=True)
                        self._thread.start()
            self.q.put(row)
        except Exception:
            pass

    def _run(self) -> None:
        conn = None
        sql = f"INSERT INTO events({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})"
        while True:
            item = self.q.get()
            batch, stop = [], False
            while True:
                if item is None:
                    stop = True
                else:
                    batch.append(tuple(item.get(c) for c in COLUMNS))
                try:
                    item = self.q.get_nowait()
                except queue.Empty:
                    break
            try:
                if batch:
                    conn = conn or self._connect()
                    with conn:
                        conn.executemany(sql, batch)
            except Exception as e:
                print(f"[obs] write failed: {e!r}")
                conn = None
            if stop:
                return

    def flush(self, timeout: float = 3.0) -> None:
        if self._thread and self._thread.is_alive():
            self.q.put(None)
            self._thread.join(timeout)
            self._thread = None


_writer = _Writer(OBS_DB)
atexit.register(_writer.flush)


def record(**row) -> None:
    """Queue one event row. Never raises."""
    try:
        row.setdefault("ts", time.time())
        row.setdefault("status", "ok")
        if row.get("error_message") is not None:
            row["error_message"] = mask(row["error_message"])
        for k in PHASES + ["total_ms", "app_overhead_ms"]:
            if isinstance(row.get(k), float):
                row[k] = _r(row[k])
        if isinstance(row.get("connection_reused"), bool):
            row["connection_reused"] = int(row["connection_reused"])
        _writer.put(row)
    except Exception:
        pass


# ---------------------------------------------------------------- context + spans

class Span:
    """One logical op (llm/tts/stt). HTTP requests made while it is current add their phases to it."""

    def __init__(self, kind: str, **fields):
        self.kind, self.fields = kind, fields
        self.ts, self.t0 = time.time(), time.perf_counter()
        self.http: list[dict] = []

    def row(self, **extra) -> dict:
        total = (time.perf_counter() - self.t0) * 1000
        row = {"ts": self.ts, "kind": self.kind, **self.fields, "total_ms": total, **extra}
        if self.http:
            for p in PHASES:
                vals = [h[p] for h in self.http if h.get(p) is not None]
                row[p] = sum(vals) if vals else None
            row["app_overhead_ms"] = max(0.0, total - sum(h.get("total_ms") or 0 for h in self.http))
            row["connection_reused"] = int(all(h.get("connection_reused") for h in self.http))
            row["http_count"] = len(self.http)
            row["bytes_in"] = row.get("bytes_in") or sum(h.get("bytes_in") or 0 for h in self.http)
            row["bytes_out"] = row.get("bytes_out") or sum(h.get("bytes_out") or 0 for h in self.http)
            row["host"] = self.http[-1].get("host")
            row.setdefault("http_status", self.http[-1].get("http_status"))
        return row


# current scope: {"call_id", "turn", "span"}; copied into LangGraph worker threads by contextvars
_ctx: contextvars.ContextVar[dict] = contextvars.ContextVar("asha_obs", default={})


@contextmanager
def scope(call_id: str | None = None, turn: int | None = None):
    """Tag everything inside (HTTP, TTS, STT) with a call_id / turn."""
    token = _ctx.set({**_ctx.get(), "call_id": call_id, "turn": turn})
    try:
        yield
    finally:
        _ctx.reset(token)


@contextmanager
def span(kind: str, provider: str | None = None, model: str | None = None, purpose: str | None = None, **extra):
    """Time an op (tts/stt/warmup). Records ok/error; re-raises the original exception."""
    cur = _ctx.get()
    sp = Span(kind, call_id=cur.get("call_id"), turn=cur.get("turn"), provider=provider, model=model,
              purpose=purpose or kind)
    token = _ctx.set({**cur, "span": sp})
    try:
        yield sp
    except Exception as e:
        _ctx.reset(token)
        body = getattr(e, "body", None)  # SDK API errors (e.g. ElevenLabs ApiError) carry the useful part here
        record(**sp.row(status="error", error_type=type(e).__name__, error_message=str(body or e), **extra))
        raise
    else:
        _ctx.reset(token)
        record(**sp.row(**extra))  # callers may add fields (e.g. bytes) via sp.fields


# ---------------------------------------------------------------- HTTP tracing (httpx + httpx2)

class _Done:
    """Return value of the hooks so they work on sync clients (ignored) and async clients (awaited)."""

    def __await__(self):
        return iter(())


class _Req:
    def __init__(self, provider: str, request):
        url = request.url
        self.provider, self.host, self.method = provider, url.host, request.method
        self.path = urlsplit(str(url)).path[:200]
        self.ts, self.t0 = time.time(), time.perf_counter()
        self.ev: dict[str, float] = {}
        self.dns_ms: float | None = None
        self.status: int | None = None
        self.response = None
        self.error: tuple[str, str] | None = None
        self.done = False
        cur = _ctx.get()
        self.ctx = cur
        sp = cur.get("span")
        self.span = sp
        self.bytes_out = None
        try:
            self.bytes_out = int(request.headers.get("content-length") or 0) or None
        except Exception:
            pass

    def trace(self, name: str, info: dict) -> None:
        try:
            now = time.perf_counter()
            event = name.split(".", 1)[1] if "." in name else name  # strip connection./http11./http2.
            self.ev.setdefault(event, now)
            if event == "connect_tcp.started" and TIME_DNS and info.get("host"):
                host = info["host"].decode() if isinstance(info["host"], bytes) else info["host"]
                t = time.perf_counter()
                try:
                    socket.getaddrinfo(host, info.get("port") or 443, type=socket.SOCK_STREAM)
                    self.dns_ms = (time.perf_counter() - t) * 1000
                except OSError:
                    pass
                self.ev["connect_tcp.started"] = time.perf_counter()
            elif event.endswith(".failed"):
                exc = info.get("exception")
                self.error = (type(exc).__name__ if exc else "TransportError", f"{event}: {exc!r}")
                self.finish()
            elif event == "response_closed.complete" or event == "response_closed.failed":
                self.finish()
        except Exception:
            pass

    def _dur(self, a: str, b: str = None) -> float | None:
        s, e = self.ev.get(a + ".started"), self.ev.get((b or a) + ".complete")
        return (e - s) * 1000 if s is not None and e is not None else None

    def finish(self) -> None:
        if self.done:
            return
        self.done = True
        try:
            total = (time.perf_counter() - self.t0) * 1000
            reused = "connect_tcp.started" not in self.ev
            row = {
                "ts": self.ts, "call_id": self.ctx.get("call_id"), "turn": self.ctx.get("turn"), "kind": "http",
                "provider": self.provider, "model": self.span.fields.get("model") if self.span else None,
                "purpose": self.span.fields.get("purpose") if self.span else None,
                "dns_ms": self.dns_ms if not reused else None,
                "connect_ms": self._dur("connect_tcp"), "tls_ms": self._dur("start_tls"),
                "send_ms": self._dur("send_request_headers", "send_request_body"),
                "ttfb_ms": self._dur("receive_response_headers"), "download_ms": self._dur("receive_response_body"),
                "total_ms": total, "connection_reused": reused, "http_status": self.status,
                "host": self.host, "method": self.method, "path": self.path, "bytes_out": self.bytes_out,
            }
            if self.response is not None:
                try:
                    row["bytes_in"] = self.response.num_bytes_downloaded or None
                except Exception:
                    pass
            row["app_overhead_ms"] = max(0.0, total - sum(row[p] or 0 for p in PHASES))
            if self.error:
                row.update(status="error", error_type=self.error[0], error_message=self.error[1])
            elif self.status and self.status >= 400:
                reason = getattr(self.response, "reason_phrase", "") or "error"  # code is in http_status
                row.update(status="error", error_type=f"http_{self.status}", error_message=f"HTTP {reason}")
            if self.span is not None:
                self.span.http.append(row)
            record(**row)
        except Exception:
            pass


def _hooks(provider: str) -> dict:
    def on_request(request):
        try:
            r = _Req(provider, request)
            request.extensions["trace"] = r.trace
            request.extensions["asha_obs"] = r
        except Exception:
            pass
        return _Done()

    def on_response(response):
        try:
            r = response.request.extensions.get("asha_obs")
            if r is not None:
                r.status, r.response = response.status_code, response
        except Exception:
            pass
        return _Done()

    return {"request": [on_request], "response": [on_response]}


def gemini_client_args() -> dict:
    """client_args for ChatGoogleGenerativeAI -> google-genai HttpOptions.client_args -> httpx2.Client(**args)."""
    import httpx2

    return {"event_hooks": _hooks("gemini"), "limits": httpx2.Limits(keepalive_expiry=KEEPALIVE_S)}


def openai_http_client(provider: str = "deepseek"):
    """httpx2 client for the OpenAI SDK (ChatDeepSeek http_client=), keeping the SDK's own defaults."""
    import httpx2
    import openai

    return openai.DefaultHttpxClient(event_hooks=_hooks(provider),
                                     limits=httpx2.Limits(max_connections=1000, max_keepalive_connections=100,
                                                          keepalive_expiry=KEEPALIVE_S))


def httpx_client(provider: str, timeout: float = 240):
    """Plain httpx client (ElevenLabs(httpx_client=...)); mirrors the SDK default timeout/redirects."""
    import httpx

    return httpx.Client(timeout=timeout, follow_redirects=True, event_hooks=_hooks(provider),
                        limits=httpx.Limits(keepalive_expiry=KEEPALIVE_S))


# ---------------------------------------------------------------- LangChain callback (llm + tool rows)

class ObsCallback(BaseCallbackHandler):
    """Writes llm and tool rows for one call. Pairs with bot.LatencyLogger (which keeps the text log)."""

    def __init__(self, call_id: str, provider: str, model: str, turn_getter):
        self.call_id, self.provider, self.model, self._turn = call_id, provider, model, turn_getter
        self._runs: dict = {}

    def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kw):
        try:
            meta = metadata or {}
            purpose = meta.get("purpose") or ("summarize" if "Summarization" in str(meta.get("langgraph_node", ""))
                                              else "agent")
            sp = Span("llm", call_id=self.call_id, turn=self._turn(), provider=self.provider, model=self.model,
                      purpose=purpose)
            # set in the same context the SDK's HTTP request runs in (LangChain calls sync handlers inline)
            token = _ctx.set({**_ctx.get(), "call_id": self.call_id, "turn": sp.fields["turn"], "span": sp})
            self._runs[run_id] = (sp, token)
        except Exception:
            pass

    def _end(self, run_id, **extra):
        sp, token = self._runs.pop(run_id, (None, None))
        if sp is None:
            return
        try:
            _ctx.reset(token)
        except Exception:  # ended in a different context; just clear the span
            _ctx.set({k: v for k, v in _ctx.get().items() if k != "span"})
        record(**sp.row(**extra))

    def on_llm_end(self, response, *, run_id, **kw):
        try:
            msg = getattr(response.generations[0][0], "message", None) if response.generations else None
            usage = (getattr(msg, "usage_metadata", None) or {}) if msg else {}
            self._end(run_id, input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"))
        except Exception:
            pass

    def on_llm_error(self, error, *, run_id, **kw):
        try:
            self._end(run_id, status="error", error_type=type(error).__name__, error_message=str(error))
        except Exception:
            pass

    def on_tool_start(self, serialized, input_str, *, run_id, **kw):
        self._runs[run_id] = (time.time(), time.perf_counter(), (serialized or {}).get("name", "tool"))

    def _tool_row(self, run_id, **extra):
        ts, t0, name = self._runs.pop(run_id, (time.time(), time.perf_counter(), "tool"))
        record(ts=ts, call_id=self.call_id, turn=self._turn(), kind="tool", provider="local", purpose=name,
               total_ms=(time.perf_counter() - t0) * 1000, **extra)

    def on_tool_end(self, output, *, run_id, **kw):
        try:
            extra = {}
            content = getattr(output, "content", output)
            if isinstance(content, str) and content.startswith("{"):
                try:
                    data = json.loads(content)
                except ValueError:
                    data = None
                if isinstance(data, dict) and data.get("ok") is False:
                    err = data.get("error") or json.dumps(data.get("errors") or data)
                    # bot._timed turns exceptions into {"ok": false, "error": "Internal error: ..."}
                    etype = "exception" if str(err).startswith("Internal error") else "tool_result"
                    extra = {"status": "error", "error_type": etype, "error_message": err}
            self._tool_row(run_id, **extra)
        except Exception:
            pass

    def on_tool_error(self, error, *, run_id, **kw):
        try:
            self._tool_row(run_id, status="error", error_type=type(error).__name__, error_message=str(error))
        except Exception:
            pass


def record_turn(call_id: str, lat: dict, note: str = "") -> None:
    """One row per caller turn (from bot.LatencyLogger.log_turn's dict)."""
    total = lat.get("total_ms") or 0
    err = note.startswith("[error")
    record(ts=time.time() - total / 1000, call_id=call_id, turn=lat.get("turn"), kind="turn", purpose="turn",
           total_ms=float(total), app_overhead_ms=float(lat.get("other_ms") or 0),
           input_tokens=lat.get("in_tokens"), output_tokens=lat.get("out_tokens"), http_count=lat.get("llm_calls"),
           status="error" if err else "ok", error_type="turn_error" if err else None,
           error_message=note if err else None)


# ---------------------------------------------------------------- read side (dashboard API)

WINDOWS = {"m": 60, "h": 3600, "d": 86400}


def parse_window(w: str) -> int:
    m = re.fullmatch(r"(\d+)\s*([mhd])", (w or "1h").strip().lower())
    return int(m.group(1)) * WINDOWS[m.group(2)] if m else 3600


def _pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    k = (len(vals) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (k - lo), 1)


def _read() -> sqlite3.Connection:
    conn = sqlite3.connect(OBS_DB, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def summary(window: str = "1h") -> dict:
    secs = parse_window(window)
    now = time.time()
    since = now - secs
    with _read() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM events WHERE ts >= ? ORDER BY ts", (since,))]
        calls = [dict(r) for r in conn.execute(
            "SELECT call_id, MIN(ts) AS started, MAX(ts) AS last, MAX(turn) AS turns, "
            "SUM(status='error') AS errors FROM events WHERE ts >= ? AND call_id IS NOT NULL "
            "GROUP BY call_id ORDER BY started DESC LIMIT 50", (since,))]
        errors = [dict(r) for r in conn.execute(
            "SELECT ts, call_id, turn, kind, provider, purpose, error_type, error_message, http_status, total_ms "
            "FROM events WHERE ts >= ? AND status='error' ORDER BY ts DESC LIMIT 50", (since,))]

    kinds = ["llm", "tool", "tts", "stt", "http", "turn"]
    latency = {}
    for k in kinds:
        v = [r["total_ms"] for r in rows if r["kind"] == k and r["total_ms"] is not None]
        latency[k] = {"n": len(v), "p50": _pct(v, .5), "p95": _pct(v, .95)}

    # stacked breakdown: mean ms per phase for ops that hit the network
    breakdown = {}
    for k in ["llm", "tts", "stt"]:
        rs = [r for r in rows if r["kind"] == k and r["status"] == "ok" and r["http_count"]]
        if rs:
            breakdown[k] = {p: round(sum(r[p] or 0 for r in rs) / len(rs), 1)
                            for p in PHASES + ["app_overhead_ms"]}
            breakdown[k]["n"] = len(rs)

    # error rate over time, per kind/provider
    nb = 24
    width = secs / nb
    series: dict[str, list[list[int]]] = {}
    for r in rows:
        if r["kind"] in ("turn",):
            continue
        key = f"{r['kind']}/{r['provider'] or '-'}"
        b = min(nb - 1, int((r["ts"] - since) / width))
        s = series.setdefault(key, [[0, 0] for _ in range(nb)])
        s[b][0] += 1
        s[b][1] += r["status"] == "error"
    error_rate = {"buckets": [round(since + width * (i + .5)) for i in range(nb)],
                  "series": {k: [round(100 * e / n, 1) if n else None for n, e in v] for k, v in series.items()},
                  "totals": {k: {"n": sum(n for n, _ in v), "errors": sum(e for _, e in v)} for k, v in series.items()}}

    http = [r for r in rows if r["kind"] == "http" and r["connection_reused"] is not None]
    reuse = {}
    for prov in sorted({r["provider"] for r in http}):
        rs = [r for r in http if r["provider"] == prov]
        new = [r for r in rs if not r["connection_reused"]]
        old = [r for r in rs if r["connection_reused"]]
        reuse[prov] = {
            "requests": len(rs), "reused": len(old), "rate": round(100 * len(old) / len(rs), 1),
            "new_conn_setup_ms_p50": _pct([(r["dns_ms"] or 0) + (r["connect_ms"] or 0) + (r["tls_ms"] or 0)
                                           for r in new], .5),
            "new_ttfb_ms_p50": _pct([r["ttfb_ms"] for r in new if r["ttfb_ms"] is not None], .5),
            "reused_ttfb_ms_p50": _pct([r["ttfb_ms"] for r in old if r["ttfb_ms"] is not None], .5),
        }

    n = len([r for r in rows if r["kind"] != "turn"])
    e = len([r for r in rows if r["kind"] != "turn" and r["status"] == "error"])
    return {"window": window, "window_s": secs, "since": since, "now": now, "events": len(rows),
            "error_rate_pct": round(100 * e / n, 2) if n else 0.0, "latency": latency, "breakdown": breakdown,
            "error_rate": error_rate, "reuse": reuse, "calls": calls, "recent_errors": errors}


def call_events(call_id: str) -> list[dict]:
    with _read() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT ts, turn, kind, provider, model, purpose, status, error_type, total_ms, ttfb_ms, connect_ms, "
            "tls_ms, dns_ms, download_ms, app_overhead_ms, connection_reused, http_status "
            "FROM events WHERE call_id = ? ORDER BY ts", (call_id,))]


# ---------------------------------------------------------------- dashboard (served by server.py at /dashboard)

DASHBOARD_HTML = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Asha Observability</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
:root{color-scheme:light;--bg:#f4f4f2;--surface:#fcfcfb;--border:#e2e1dc;--text:#0b0b0b;--text2:#52514e;--muted:#8a8984;
 --grid:#ecebe7;--s1:#2a78d6;--s2:#eb6834;--s3:#1baf7a;--s4:#eda100;--s5:#e87ba4;--s6:#008300;--s7:#6250d6;--s8:#e34948;
 --crit:#c9302c;--good:#0a7d32}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){color-scheme:dark;--bg:#111110;--surface:#1a1a19;
 --border:#2e2d2a;--text:#f0efec;--text2:#c3c2b7;--muted:#8d8c85;--grid:#2a2927;--s1:#3987e5;--s2:#d95926;--s3:#199e70;
 --s4:#c98500;--s5:#d55181;--s6:#0ca30c;--s7:#9085e9;--s8:#e66767;--crit:#ef6b67;--good:#3ccf6e}}
:root[data-theme="dark"]{color-scheme:dark;--bg:#111110;--surface:#1a1a19;--border:#2e2d2a;--text:#f0efec;--text2:#c3c2b7;
 --muted:#8d8c85;--grid:#2a2927;--s1:#3987e5;--s2:#d95926;--s3:#199e70;--s4:#c98500;--s5:#d55181;--s6:#0ca30c;--s7:#9085e9;
 --s8:#e66767;--crit:#ef6b67;--good:#3ccf6e}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
header{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;padding:16px 20px}
h1{font-size:18px;margin:0}h2{font-size:14px;margin:0 0 2px}.sub{color:var(--text2);font-size:12px;margin:0 0 10px}
main{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:16px;padding:0 20px 24px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:14px 16px;min-width:0}
.wide{grid-column:1/-1}.chart{position:relative;height:240px}.chart.tall{height:340px}
.tiles{display:flex;flex-wrap:wrap;gap:12px}.tile{flex:1 1 140px;background:var(--surface);border:1px solid var(--border);
 border-radius:10px;padding:10px 14px}.tile b{display:block;font-size:22px;font-variant-numeric:tabular-nums}
.tile span{color:var(--text2);font-size:12px}
select,button{font:inherit;color:var(--text);background:var(--surface);border:1px solid var(--border);border-radius:6px;padding:4px 8px}
.controls{display:flex;gap:8px;align-items:center;color:var(--text2);font-size:12px;flex-wrap:wrap}
table{width:100%;border-collapse:collapse;font-size:12px;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:5px 6px;border-bottom:1px solid var(--border);vertical-align:top}th{color:var(--text2);font-weight:600}
.scroll{overflow-x:auto}.err{color:var(--crit)}.ok{color:var(--good)}.empty{color:var(--muted);padding:20px 0;text-align:center}
@media (max-width:520px){main{grid-template-columns:1fr;padding:0 16px 16px}header{padding:12px 16px}.chart{height:220px}}
</style></head>
<body>
<header>
  <div><h1>Asha observability</h1><div class="sub" id="status">loading…</div></div>
  <div class="controls">
    <label>Window <select id="win"><option>15m</option><option selected>1h</option><option>6h</option><option>24h</option><option>7d</option></select></label>
    <button id="theme" title="Toggle theme">Theme</button>
  </div>
</header>
<main>
  <section class="wide tiles" id="tiles"></section>
  <section class="card"><h2>Error rate over time</h2><p class="sub">% of events with status=error per bucket, by kind/provider (HTTP 4xx/5xx, exceptions, tool ok:false)</p><div class="chart"><canvas id="cErr"></canvas></div></section>
  <section class="card"><h2>Latency p50 / p95 by kind</h2><p class="sub">total_ms per event (ms)</p><div class="chart"><canvas id="cLat"></canvas></div></section>
  <section class="card"><h2>Where the time goes</h2><p class="sub">mean ms per successful op: network setup (dns, connect, tls), send, ttfb (server processing), download, app (SDK / retries / backoff)</p><div class="chart"><canvas id="cBreak"></canvas></div></section>
  <section class="card"><h2>Connection reuse (keep-alive)</h2><p class="sub">% of HTTP requests sent on an already-open connection, by provider</p><div class="chart" style="height:150px"><canvas id="cReuse"></canvas></div><div class="scroll"><table id="tReuse"></table></div></section>
  <section class="card wide"><h2>Call waterfall</h2>
    <div class="controls" style="margin-bottom:8px"><label>Call <select id="call"></select></label><span id="callInfo"></span></div>
    <div class="chart tall"><canvas id="cWater"></canvas></div></section>
  <section class="card wide"><h2>Recent errors</h2><p class="sub">newest first, digits masked</p><div class="scroll"><table id="tErr"></table></div></section>
</main>
<script>
const $ = id => document.getElementById(id);
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const S = () => [1,2,3,4,5,6,7,8].map(i => css('--s'+i));
const KIND = {turn:5, llm:1, tool:3, tts:2, stt:4, http:7};   // fixed series slot per kind
const PH = [['dns_ms','dns'],['connect_ms','connect'],['tls_ms','tls'],['send_ms','send'],['ttfb_ms','ttfb'],['download_ms','download'],['app_overhead_ms','app']];
const charts = {};
const fmt = (v, d=0) => v == null ? '–' : Number(v).toLocaleString(undefined, {maximumFractionDigits:d});
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const tclock = ts => new Date(ts*1000).toLocaleTimeString([], {hour:'2-digit', minute:'2-digit', second:'2-digit'});
let selectedCall = null, lastSummary = null;
try { const t = localStorage.getItem('asha-theme'); if (t) document.documentElement.dataset.theme = t; } catch (e) {}

function base(extra={}) {
  const grid = css('--grid'), tx = css('--text2');
  return Object.assign({responsive:true, maintainAspectRatio:false, animation:false,
    interaction:{mode:'nearest', intersect:false},
    plugins:{legend:{labels:{color:tx, boxWidth:10, boxHeight:10}}, tooltip:{}},
    scales:{x:{ticks:{color:tx}, grid:{color:grid}}, y:{ticks:{color:tx}, grid:{color:grid}, beginAtZero:true}}}, extra);
}
function draw(key, cfg) {
  if (charts[key]) charts[key].destroy();
  charts[key] = new Chart($(key), cfg);
}

function render(d) {
  lastSummary = d;
  const s = S();
  $('status').textContent = `${d.events} events in last ${d.window} · updated ${new Date().toLocaleTimeString()} · auto-refresh 10 s`;
  // tiles
  const l = d.latency, reuseAll = Object.values(d.reuse);
  const req = reuseAll.reduce((a,r)=>a+r.requests,0), reu = reuseAll.reduce((a,r)=>a+r.reused,0);
  $('tiles').innerHTML = [
    ['Calls', d.calls.length], ['Error rate', fmt(d.error_rate_pct,1)+'%'],
    ['Turn p50 / p95', `${fmt(l.turn.p50)} / ${fmt(l.turn.p95)} ms`], ['LLM p50', fmt(l.llm.p50)+' ms'],
    ['Connection reuse', req ? fmt(100*reu/req,1)+'%' : '–'], ['HTTP requests', req]
  ].map(([k,v]) => `<div class="tile"><span>${k}</span><b>${v}</b></div>`).join('');

  // error rate over time
  const keys = Object.keys(d.error_rate.series).sort();
  draw('cErr', {type:'line', data:{labels:d.error_rate.buckets.map(tclock), datasets:keys.map((k,i)=>({
      label:`${k} (${d.error_rate.totals[k].errors}/${d.error_rate.totals[k].n})`, data:d.error_rate.series[k],
      borderColor:s[i%8], backgroundColor:s[i%8], borderWidth:2, pointRadius:3, spanGaps:true}))},
    options:base({scales:{x:{ticks:{color:css('--text2'), maxTicksLimit:8}, grid:{color:css('--grid')}},
      y:{min:0, suggestedMax:10, ticks:{color:css('--text2'), callback:v=>v+'%'}, grid:{color:css('--grid')}}}})});

  // p50/p95
  const kinds = Object.keys(l).filter(k => l[k].n);
  draw('cLat', {type:'bar', data:{labels:kinds.map(k=>`${k} (n=${l[k].n})`), datasets:[
      {label:'p50', data:kinds.map(k=>l[k].p50), backgroundColor:s[0], borderRadius:4},
      {label:'p95', data:kinds.map(k=>l[k].p95), backgroundColor:s[1], borderRadius:4}]},
    options:base({plugins:{legend:{labels:{color:css('--text2'),boxWidth:10}}, tooltip:{callbacks:{label:c=>`${c.dataset.label}: ${fmt(c.raw)} ms`}}}})});

  // breakdown (stacked)
  const bk = Object.keys(d.breakdown);
  draw('cBreak', {type:'bar', data:{labels:bk.map(k=>`${k} (n=${d.breakdown[k].n})`), datasets:PH.map(([f,n],i)=>({
      label:n, data:bk.map(k=>d.breakdown[k][f]), backgroundColor:s[i], borderColor:css('--surface'), borderWidth:1}))},
    options:base({indexAxis:'y', plugins:{legend:{labels:{color:css('--text2'),boxWidth:10}},
      tooltip:{callbacks:{label:c=>`${c.dataset.label}: ${fmt(c.raw,1)} ms`}}},
      scales:{x:{stacked:true, ticks:{color:css('--text2'), callback:v=>v+' ms'}, grid:{color:css('--grid')}},
              y:{stacked:true, ticks:{color:css('--text2')}, grid:{display:false}}}})});

  // reuse
  const pv = Object.keys(d.reuse);
  draw('cReuse', {type:'bar', data:{labels:pv, datasets:[{label:'reused %', data:pv.map(p=>d.reuse[p].rate), backgroundColor:s[2], borderRadius:4}]},
    options:base({indexAxis:'y', plugins:{legend:{display:false}, tooltip:{callbacks:{label:c=>`${fmt(c.raw,1)}% reused (${d.reuse[pv[c.dataIndex]].reused}/${d.reuse[pv[c.dataIndex]].requests})`}}},
      scales:{x:{min:0, max:100, ticks:{color:css('--text2'), callback:v=>v+'%'}, grid:{color:css('--grid')}}, y:{ticks:{color:css('--text2')}, grid:{display:false}}}})});
  $('tReuse').innerHTML = pv.length ? '<tr><th>provider</th><th>requests</th><th>reused</th><th>new-conn setup p50<br>(dns+tcp+tls)</th><th>ttfb p50 new / reused</th></tr>' +
    pv.map(p=>{const r=d.reuse[p]; return `<tr><td>${esc(p)}</td><td>${r.requests}</td><td>${fmt(r.rate,1)}%</td><td>${fmt(r.new_conn_setup_ms_p50,1)} ms</td><td>${fmt(r.new_ttfb_ms_p50)} / ${fmt(r.reused_ttfb_ms_p50)} ms</td></tr>`}).join('')
    : '<tr><td class="empty">no HTTP requests in window</td></tr>';

  // errors
  $('tErr').innerHTML = d.recent_errors.length ? '<tr><th>time</th><th>call</th><th>turn</th><th>kind</th><th>provider</th><th>purpose</th><th>type</th><th>status</th><th>message</th></tr>' +
    d.recent_errors.map(e=>`<tr><td>${tclock(e.ts)}</td><td>${esc(e.call_id||'–')}</td><td>${e.turn??'–'}</td><td>${esc(e.kind)}</td><td>${esc(e.provider||'')}</td><td>${esc(e.purpose||'')}</td><td class="err">${esc(e.error_type)}</td><td>${e.http_status??''}</td><td>${esc(e.error_message)}</td></tr>`).join('')
    : '<tr><td class="empty">no errors in window</td></tr>';

  // call picker
  const sel = $('call');
  if (!selectedCall || !d.calls.some(c=>c.call_id===selectedCall)) selectedCall = d.calls[0]?.call_id || null;
  sel.innerHTML = d.calls.map(c=>`<option value="${esc(c.call_id)}" ${c.call_id===selectedCall?'selected':''}>${esc(c.call_id)} · ${tclock(c.started)} · ${c.turns??0} turns${c.errors?' · '+c.errors+' err':''}</option>`).join('');
  loadCall();
}

async function loadCall() {
  if (!selectedCall) { draw('cWater', {type:'bar', data:{labels:[], datasets:[]}, options:base()}); $('callInfo').textContent='no calls in window'; return; }
  const r = await fetch(`/metrics/calls/${encodeURIComponent(selectedCall)}`); const {events} = await r.json();
  if (!events.length) return;
  const t0 = Math.min(...events.map(e=>e.ts)), s = S();
  const rows = events.map(e => {
    const st = (e.ts - t0) * 1000, label = `T${e.turn??0} ${e.kind} ${e.purpose && e.purpose!==e.kind ? e.purpose : ''}`.trim();
    return {label, st, en: st + (e.total_ms||0.5), e};
  });
  const end = Math.max(...rows.map(r=>r.en));
  $('callInfo').textContent = `${events.length} events · ${fmt(end/1000,1)} s span · http bars: reused=solid, new connection=outlined`;
  draw('cWater', {type:'bar', data:{labels:rows.map(r=>r.label), datasets:[{label:'duration', data:rows.map(r=>[r.st, r.en]),
      backgroundColor:rows.map(r=> r.e.status==='error' ? css('--crit') : (r.e.kind==='http' && r.e.connection_reused===0 ? 'transparent' : s[(KIND[r.e.kind]||6)-1])),
      borderColor:rows.map(r=> r.e.status==='error' ? css('--crit') : s[(KIND[r.e.kind]||6)-1]), borderWidth:rows.map(r=>r.e.kind==='http'&&r.e.connection_reused===0?2:0),
      borderSkipped:false, borderRadius:3, barPercentage:0.8, categoryPercentage:1}]},
    options:base({indexAxis:'y', plugins:{legend:{display:false}, tooltip:{callbacks:{label:c=>{const e=rows[c.dataIndex].e;
        const parts=[`${fmt(e.total_ms)} ms`, e.provider||'', e.status];
        if(e.kind==='http') parts.push(e.connection_reused?'reused conn':`NEW conn dns ${fmt(e.dns_ms,1)} tcp ${fmt(e.connect_ms,1)} tls ${fmt(e.tls_ms,1)}`, `ttfb ${fmt(e.ttfb_ms)} ms`);
        if(e.http_status) parts.push('HTTP '+e.http_status); if(e.error_type) parts.push(e.error_type); return parts.filter(Boolean).join(' · ');}}}},
      scales:{x:{min:0, ticks:{color:css('--text2'), callback:v=>fmt(v/1000,1)+' s'}, grid:{color:css('--grid')}},
              y:{ticks:{color:css('--text2'), autoSkip:false, font:{size:10}}, grid:{display:false}}}})});
  const h = Math.max(340, rows.length * 16 + 60); $('cWater').parentElement.style.height = h + 'px';
}

async function refresh() {
  try {
    const r = await fetch(`/metrics/summary?window=${encodeURIComponent($('win').value)}`);
    if (!r.ok) throw new Error('HTTP ' + r.status);
    render(await r.json());
  } catch (e) { $('status').textContent = 'refresh failed: ' + e.message; }
}
$('win').onchange = refresh;
$('call').onchange = e => { selectedCall = e.target.value; loadCall(); };
$('theme').onclick = () => {
  const dark = document.documentElement.dataset.theme ? document.documentElement.dataset.theme === 'dark' : matchMedia('(prefers-color-scheme: dark)').matches;
  document.documentElement.dataset.theme = dark ? 'light' : 'dark';
  try { localStorage.setItem('asha-theme', document.documentElement.dataset.theme); } catch (e) {}
  if (lastSummary) render(lastSummary);
};
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => lastSummary && render(lastSummary));
refresh(); setInterval(refresh, 10000);
</script>
</body></html>
"""
