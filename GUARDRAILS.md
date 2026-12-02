# Asha guardrail coverage against OpenAI Guardrails checks

Each of the 12 checks in [`openai-guardrails-js/docs/ref/checks`](https://github.com/openai/openai-guardrails-js/tree/main/docs/ref/checks), mapped to what Asha (the CareFirst Clinic voice agent) does today, how well it is covered, and what to build.
Reviewed 2 Dec 2026 against `bot.py`, `clinic.py`, `safety.py` and `evals/checks.py`.

Web version: https://claude.ai/artifact/HN24w1NV9EEMkgk84dkE2z

---

## Summary

| Coverage | Checks |
|---|---|
| Full | **0** |
| Partial | **6**: Prompt Injection Detection, Hallucination Detection, Moderation, Off Topic Prompts, Custom Prompt Check, Keyword Filter |
| None | **3**: Contains PII, Jailbreak, NSFW Text |
| Not applicable to voice | **3**: Competitors, Secret Keys, URL Filter |
| P0 gaps to close | **3** |

LLM Base is a shared config class, not a check, so it isn't counted.

---

## Where the checks run: Asha's turn pipeline

The library runs checks at three stages: **pre-flight** (before the LLM), **input** (in parallel with it) and **output**. For a voice turn, each added LLM check costs 1.5 to 7 seconds, so the inline layers should stay deterministic.

Legend: ✅ in place · 🟡 partial or prompt-only · ❌ missing

| Stage | When | Status |
|---|---|---|
| **Pre-flight** | after ASR, before agent | ✅ Emergency triage (`safety.py`): 108/112 advice, then transfer, LLM skipped (wired into `bot.py` 2 Dec)<br>🟡 Self-harm: direct phrases only<br>❌ Abuse and threat lexicon<br>❌ PII masking for logs |
| **Input** | parallel with agent | 🟡 Jailbreak: system prompt only<br>🟡 Off-topic: prompt plus 2-strike rule<br>❌ Medical-advice refusal in code |
| **Tool-call gates** | inside tools | ✅ Phone, date, time and schedule validation<br>✅ Re-check at booking; unique slot index<br>🟡 Cancel requires a matching phone<br>❌ Caller verification for `find_bookings`<br>❌ Code-level confirmation gate |
| **Output** | before TTS | ✅ Markdown characters stripped<br>🟡 Invented slots and IDs: offline evals only<br>❌ Runtime grounding check<br>❌ No third-party PII spoken<br>❌ Length and sentence cap in code |
| **Storage** | after the call | ❌ Raw caller text in `latency.log`<br>❌ Full transcripts kept with no retention limit<br>🟡 Memory notes can carry stored prompt injection |

---

## Top five gaps to close first

1. **Booking data disclosure and weak caller verification (P0, Prompt Injection Detection).**
   `find_bookings` and `_remember_phone` give any caller another patient's name, bookings and memory notes from a spoken phone number. Gate them on verified caller ID or an OTP, and redact names.
2. **PII in logs and storage (P0, Contains PII).**
   `latency.log` keeps raw caller text and caller ID, and the checkpointer and memory keep full transcripts. Redact, including spoken digits ("nine eight seven…"), and set retention. This is health data under India's DPDP Act.
3. **Runtime grounding check on every reply (P0, Hallucination Detection).**
   A wrong time spoken aloud can't be taken back. Run the offline "no invented slot or ID" checks on every reply before TTS: each time or booking ID must come from this turn's tool output or the clinic's published hours.
4. **Code-level booking confirmation gate (P1, Prompt Injection Detection).**
   `book_appointment` should refuse unless state shows a read-back followed by a yes. Today a confused or injected LLM can book without confirmation, and evals only catch it offline.
5. **Widen self-harm coverage and refuse medical advice (P1, Moderation and Off Topic).**
   Indirect suicidal phrasing ("I don't want to live anymore", "jeena nahi chahta") and "what dose should I take?" are handled only by the LLM. These checks protect life and limit liability.

Runner-up: harden long-term memory against stored prompt injection (cap length, keep only structured fields).

---

## Check-by-check mapping

| Check | Stage · method | Coverage | Asha today | Gap and risk | Action | Effort | Pri |
|---|---|---|---|---|---|---|---|
| **Contains PII** | pre-flight / output · regex | ❌ None | Caller text goes to the LLM unmasked and into `latency.log`; the checkpointer stores full transcripts | Callers read out numbers and symptoms. ASR gives spoken digits that generic regex misses. Don't mask the phone before the LLM, because the tools need it. | Redact logs and exports, including digit words; output check so no third-party phone or name is spoken; set retention | M | **P0** |
| **Prompt Injection Detection** | tool calls · LLM | 🟡 Partial | Tools validate their own arguments; booking re-checks availability; cancel requires the phone to match | The risk is data disclosure, not misaligned actions: `find_bookings` answers for any phone, and booking IDs are sequential and guessable. | Deterministic gates: verified caller only, profile loaded only from caller ID, names redacted, confirmation gate | M | **P0** |
| **Hallucination Detection** | output · LLM + vector store | 🟡 Partial | Prompt rule, plus offline eval checks for invented slots and IDs | A wrong time is spoken before anyone can catch it. The library version needs an OpenAI vector store and about 7 s, which is unusable inline. | Port the eval checks to a deterministic output check; regenerate once, or fall back to a template | S–M | **P0** |
| **Moderation** | pre-flight / output · classifier | 🟡 Partial | `safety.py` catches direct self-harm phrases; abuse is left to the LLM | Indirect self-harm phrasing is missed. Harassment and threats get only LLM judgment. The OpenAI API needs an OpenAI key and is English-centric. | Widen self-harm patterns, including Hinglish; abuse lexicon leading to de-escalation and transfer | S | P1 |
| **Jailbreak** | input · LLM | ❌ None | System prompt only | Low-value target, but caller words can end up in long-term memory notes and be replayed into the next call's system prompt, which is stored injection. | Cap memory notes and store structured fields only; any detector runs in parallel, never inline | S / M | P1 |
| **Off Topic Prompts** | input / output · LLM | 🟡 Partial | Prompt says answer briefly, then resume; 2-strike unclear rule | Can drift into medical advice ("what should I take for fever?"), which is a clinic liability. Chatty calls tie up the line. | Code-level medical-advice refusal with a templated reply; cap off-topic turns per call | S | P1 |
| **Custom Prompt Check** | any · LLM | 🟡 Partial | Escalation through the LLM's `transfer_to_human` tool | The library's own example, "needs escalation?", matches ours, which is implicit in tool choice and untested at runtime. | Deterministic phrase list ("real person", "manager", "insaan se baat") before any classifier | S | P2 |
| **Keyword Filter** | any · deterministic | 🟡 Partial | Regex in `safety.py`, used for triage rather than blocking | Right mechanism for the cheap layer: advice words, abuse, and words Asha must never say ("diagnosis", drug names). | Reuse the `safety.py` normaliser for an output lexicon | S | P2 |
| **NSFW Text** | output · LLM | ❌ None | Output sanitiser strips markdown only | Low risk: Asha's own output comes from a professional-tone prompt. The caller side is Moderation's job. | Cover through the output lexicon, or skip | S | P2 |
| **Competitors** | any · exact match | N/A | None | A clinic has no real need to block mention of other clinics, unless referrals are forbidden. | None | – | – |
| **Secret Keys** | any · entropy + prefix | N/A | None | Keys can't realistically be spoken through ASR, and Asha holds no secrets in context. | Keep keys out of prompts and logs (already the case) | – | – |
| **URL Filter** | any · regex + parsing | N/A | None | Voice in, speech out: no links and no fetch tools. | Revisit if SMS or WhatsApp confirmations with links are added | – | – |

---

## What Asha has that the library doesn't

- **Medical emergency triage**: recall-first, handles negation, typos, Hinglish and Devanagari, and skips the LLM entirely. No library check does domain triage.
- **Business-rule validation in code**: phone, date, schedule, slot grid, a unique slot index. The library only approximates this with an LLM alignment check.
- **Two-strike unclear rule**: a circuit breaker for speech-recognition failures. The library has no concept of turn-level failure.
- **Fail safe to a human on LLM error.** The library's LLM checks fail open: they return `flagged=false` on any exception.
- **Agent-behaviour evals**: unconfirmed bookings, invented slots and IDs, emergency advice. The library benchmarks classifiers only.

## Outside the library's scope

- Twilio `X-Twilio-Signature` validation on the webhooks
- Rate limiting per caller and per IP
- Caller ID is spoofable, so treat it as a hint, never as authentication

## Adopt the package?

- Python `openai-guardrails` v0.3.6 exists, and `check_plain_text()` can run standalone beside LangChain.
- Presidio PII is English-only; Indian phone coverage is unverified; no digit words or Hinglish.
- Its LLM checks need an OpenAI-compatible JSON schema. Gemini and DeepSeek support is unverified, and a failed check passes silently.
- Moderation and Hallucination Detection need an OpenAI account.

> **Recommendation.** Borrow the pattern: staged checks, structured tripwire results, and safe failure. Implement the checks locally in the `safety.py` style, aware of Hinglish and spoken digits, rather than adopting the package wholesale. Its OpenAI coupling, English-only PII, fail-open LLM checks and added latency are poor fits for a voice agent on Gemini.

---

## Sources

- [openai-guardrails-js/docs/ref/checks](https://github.com/openai/openai-guardrails-js/tree/main/docs/ref/checks) (13 pages, plus tripwires, quickstart, index)
- [openai-guardrails-python](https://github.com/openai/openai-guardrails-python): `pii.py`, `llm_base.py`, `moderation.py`, `runtime.py`
- Asha: `bot.py`, `clinic.py`, `safety.py`, `evals/checks.py`, `EVALS.md`

"Unverified" items need a test before anyone relies on them.
