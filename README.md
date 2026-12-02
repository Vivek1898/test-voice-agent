# Asha: CareFirst Clinic AI calling bot
Setup: `pip install -r requirements.txt`, then put `LLM_GEMINI`, `LLM_DEEPSEEK` and `TTS_ELEVEN_LABS` in `.env` plus `GEMINI_MODEL` (e.g. gemini-3.8-flash); optional: `LLM_PROVIDER`, `ELEVENLABS_VOICE_ID`.
Terminal call: `python bot.py [-v] [--provider deepseek] [--phone 9876543210] [--tts]`. Each `Caller:` line is one spoken turn and the JSON summary prints at hang-up.
Voice API: `uvicorn server:app --reload`, then `POST /calls` and `POST /calls/{id}/turn` (JSON text or an `audio` file for ElevenLabs STT). Replies include an ElevenLabs TTS `audio_url`.
Design: tools and all validation live in `clinic.py` (SQLite). `bot.py` holds the LangChain agent with slot state, summarized short-term memory, long-term caller memory, an emergency check before the LLM, and a two-strike transfer.
