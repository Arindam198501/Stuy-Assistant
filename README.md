# Study Assistant

A local-first desktop app that records your screen + audio during live video
calls (Zoom, Google Meet, Microsoft Teams), then transcribes the session and
turns it into structured study notes and an AI summary you can export to
Markdown or PDF.

Everything stays on your machine: recordings, transcripts, notes and summaries
are written to per-session folders under `sessions/`. The only data that ever
leaves your computer is the transcript text you choose to send to a cloud LLM
for the summary — and you can avoid even that by using a local model via Ollama.

---

## Features

- **Screen + audio recording** — full desktop, a fixed region, or **one app window** (pick it from the *Record* list above Start), mic + system audio, to MP4 (via ffmpeg). Window mode records that window's area of the screen, so it works with Chrome/Zoom/Teams (no black frames); keep the window in place and on top while recording. Live transcript, slide OCR, notes and summary work the same in every mode.
- **Screen video on/off** — the *🖥 Screen video* switch next to Mic. On: records the whole screen (or the window picked in *Record*) as video. Off: audio only; transcript, notes and summary work the same (slide OCR is skipped).
- **App hidden from the recording** — Study Assistant and its red-dot indicator stay visible to you but never appear in the video or the slide OCR (Windows 10 2004+; turn off with `app.hide_from_recording: false`).
- **Play / save the video** — in a session's review screen: *▶ Play recording*, *📂 Show in folder*, *⬇ Save video as…* (copy it anywhere).
- **Transcript-only sessions** — sessions recorded with *Screen video* off show *Transcript only*; Play / Save video are disabled for them.
- **Record only (no transcript)** — untick *📝 Transcript* next to Mic/Screen video to record just the video + audio: no live transcript, slide OCR, notes or summary.
- **Subtitles** — *CC Make subtitles* on a recording's page writes `recording.srt` next to the video (VLC / Windows Media Player load it automatically) and builds it into the MP4 as a CC track (`subtitles.embed_in_video`). Video-only recordings are transcribed first. *Save video as…* copies the .srt too.
- **Burn in subtitles** — *🔥 Burn in subtitles…* on a recording's page saves a COPY of the video with the subtitles drawn into the picture, so they show in every player (classic Windows Media Player, phones, WhatsApp). The original is kept; progress % and Cancel are shown. Only for finished recordings — never during recording. Takes roughly 5–15 min per hour of video. Needs an ffmpeg build with libass (the Gyan full/essentials builds have it).
- **Always-English transcript & subtitles** — with *Settings → Output language: Always English* (on by default, `transcription.english_output`), English speech is transcribed as normal and any other language (Japanese, Hindi…) is detected and **translated into English** by Whisper — live feed, transcript, notes, summary and subtitles alike. The session page shows e.g. *translated from Japanese*. Local Whisper engines only; use the `small`/`medium` model for good translation.
- **🎞 Subtitle a video file…** (left panel) — pick ANY video on your computer (mp4, wmv, mkv, mov, avi, webm…), and a copy — MP4 or WMV — is saved with **English subtitles burned in** (speech in other languages is translated), plus an English .srt beside it. The original is untouched; progress and Cancel are on the button.
- **Floating recording indicator** — a small draggable always-on-top red-dot + timer pill.
- **Transcription** — local **Whisper** by default; **Deepgram** / **AssemblyAI** swappable in `config.yaml`. Optional **live (streaming) transcription** shows the transcript in the feed while the call is still running.
- **Speaker diarization** — built-in for Deepgram/AssemblyAI; optional **pyannote** for Whisper.
- **Timestamp markers** — global hotkey (default `Ctrl+M`) drops a marker without leaving the call; slide changes are auto-detected and marked.
- **Auto note-taking** — key points, definitions, action items, questions, and on-screen code/formulas (via Tesseract OCR).
- **AI summary** — overview, section-by-section breakdown tied to timestamps, key concepts, action items, follow-up questions. Editable and re-generatable.
- **Export** — styled PDF and clean Markdown (Notion/Obsidian-friendly), including the recording file path.
- **📘 Study guide (optional)** — *Make study guide…* on a recording's page turns a class or workshop into a step-by-step how-to **Word document**: each task with a goal, numbered steps, a screenshot from the video at each step, tips, and the time to rewatch. Only runs when you ask; background with progress + Cancel. With the local llama3.2 it takes ~2.5 min per 8 minutes of recording (a cloud LLM is much faster); check steps against the video.
- **⏸ Pause recording** — stops capturing screen, mic and system audio until Resume; paused stretches are left out of the video and transcript.
- **🎬 Edit videos** — delete or keep portions, split, merge (MP4 / WMV and more); results can go into your recordings with the transcript carried over.
- **Dark mode** + Settings panel for engines, providers, hotkeys and export folder.

---

## Tech stack

Python 3.10+ · PyQt6 · ffmpeg · OpenAI Whisper · Tesseract OCR (pytesseract) ·
OpenAI / Anthropic / Ollama for summaries · pynput · fpdf2.

```
study-assistant/
├── run.py                    # entry point
├── config.yaml               # swappable engines/providers + hotkeys
├── config.example.env        # all required env vars (copy to .env)
├── requirements.txt
└── studyassistant/
    ├── config.py             # loads .env + config.yaml
    ├── core/                 # recorder, transcriber, ocr, notes, summarizer, exporter, session, pipeline
    ├── ui/                   # main window, recording/review views, settings, floating indicator, theme
    └── utils/                # hotkeys, platform-specific ffmpeg command building
```

---

## Install on another computer (Windows 10/11, 64-bit)

1. Copy `StudyAssistant-Setup-<version>.msi` to the other PC (USB stick, OneDrive, email…)
   and double-click it. If Windows SmartScreen says *"Windows protected your PC"*, click
   **More info → Run anyway** (the installer isn't code-signed).
2. Click **Install** and approve the Windows admin prompt. You get a Start-menu entry and a
   desktop icon. ffmpeg is included — nothing else is needed to record and transcribe.
3. Leave **Launch Study Assistant** ticked and click Finish. On first launch the app offers to
   **download and install the local AI** (Ollama + the llama3.2 model, about 4 GB) — only if
   you agree; it checks the download is signed by Ollama Inc. before running it, and needs no
   admin rights. Skip it and do it later from **⚙ Settings → 🤖 Set up local AI**.
4. Open **⚙ Settings** → check the microphone (it's auto-picked on first run) and press
   **Test** next to it and next to system audio. If the chosen microphone can't be opened when
   you record, the app switches to one that works (or records without your voice) and tells
   you — the screen is always recorded. ffmpeg's messages go to `ffmpeg.log` in the
   recording's folder.

Notes: the first transcription downloads the speech model once (internet needed that one
time). Recordings, notes and settings live in `%LOCALAPPDATA%\StudyAssistant` — uninstalling
(Settings → Apps) or installing a newer MSI never deletes them. Slide OCR additionally needs
Tesseract (see below).

**Building the installer** (on the development PC):
`powershell -ExecutionPolicy Bypass -File installer\build_installer.ps1 -Version 1.2.0`
→ `dist\StudyAssistant-Setup-1.2.0.msi`

---

## Prerequisites (external binaries)

Two native tools are **not** installed by pip and must be on your `PATH`
(or pointed to via `.env`):

### 1. ffmpeg (required — used for capture)
- **Windows:** `winget install Gyan.FFmpeg` (or download from gyan.dev), then reopen your terminal.
- **macOS:** `brew install ffmpeg`
- **Linux:** `sudo apt install ffmpeg`

### 2. Tesseract OCR (required only if `ocr.enabled: true`)
- **Windows:** install the UB-Mannheim build, then set `TESSERACT_CMD` in `.env` to e.g. `C:\Program Files\Tesseract-OCR\tesseract.exe`.
- **macOS:** `brew install tesseract`
- **Linux:** `sudo apt install tesseract-ocr`

---

## Setup

```bash
# 1. From the study-assistant/ folder, create a virtual env
python -m venv .venv
# Windows:  .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate

# 2. Install Python dependencies
pip install -r requirements.txt
#   (openai-whisper pulls in torch — this is the large download.
#    Skip it and switch transcription.engine to deepgram/assemblyai
#    in config.yaml if you'd rather not install torch.)

# 3. Configure secrets
cp config.example.env .env       # Windows: copy config.example.env .env
#   then edit .env and add only the keys you need.

# 4. Run
python run.py
```

---

## Capturing system audio (important)

ffmpeg can record your **microphone** out of the box, but capturing the **other
participants' audio** (system/loopback) needs a loopback device, because OSes
don't expose "what's playing" as a normal input:

- **Windows:** enable **Stereo Mix** (Sound settings → Recording), or install a
  virtual cable (e.g. VB-CABLE). Then set `system_audio_device` in `config.yaml`
  to the exact device name. List names with:
  ```
  ffmpeg -list_devices true -f dshow -i dummy
  ```
- **macOS:** install **BlackHole** (or Loopback) and route call audio to it; set
  it as the audio index for avfoundation.
- **Linux:** use a PulseAudio `.monitor` source as `system_audio_device`.

If you leave the audio device names blank, recording still works — you'll just
capture whatever single source ffmpeg defaults to (often the mic only).

---

## Configuration

- **`config.yaml`** — non-secret settings: capture region/fps, transcription
  engine + Whisper model, OCR options, LLM provider + model, hotkeys, theme,
  export folder. The Settings panel in-app edits this file.
- **`.env`** — API keys and binary-path overrides only. Never committed.

### Swapping engines / providers

```yaml
transcription:
  engine: "whisper"      # -> "deepgram" | "assemblyai"
llm:
  provider: "openai"     # -> "anthropic" | "ollama"
```

For **Ollama** (fully local summaries): install Ollama, `ollama pull llama3.1`,
set `llm.provider: ollama`. No API key required.

### Live transcription

Set `transcription.live_enabled: true` (or tick it in Settings) to transcribe
while recording. The *same* ffmpeg process writes a second audio-only output
split into `live_segment_seconds`-long chunks under the session's `live/`
folder; each finished chunk is transcribed and streamed to the feed. This reuses
the one capture process, so it never opens the audio device twice (which fails
on Windows). It needs your audio devices configured (otherwise there's no audio
to stream) and costs CPU (Whisper) or one API call per chunk (Deepgram/AssemblyAI).

---

## How it works (flow)

1. **Record** view → enter a title → **Start**. ffmpeg captures to
   `sessions/YYYY-MM-DD_HH-MM/recording.mp4`; the floating indicator appears; a
   background sampler watches for slide changes and OCRs them.
2. Press **Ctrl+M** any time to drop a marker (works while the call is focused).
3. **Stop** → audio is extracted, transcribed, and a first pass of notes is
   generated automatically; you land in the **Review** view.
4. In Review, click **Generate summary** to run the LLM, edit it if you like,
   then **Export** to Markdown or PDF.

Each session folder ends up with: `recording.mp4`, `audio.wav`,
`transcript.txt`, `session.json`, an `ocr/` folder of captured slides, and your
`export/` files.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| "ffmpeg was not found" | Install ffmpeg and reopen the terminal, or set `FFMPEG_CMD` in `.env`. |
| Recording has no/garbled audio | Set the correct `mic_device` / `system_audio_device` names (see above). |
| Empty/poor OCR | Install Tesseract and set `TESSERACT_CMD`; raise `ocr.sample_interval` if CPU-bound. |
| Whisper is very slow | Use a smaller `transcription.whisper.model` (`tiny`/`base`), or switch to an API engine. |
| Summary errors about a missing key | Add the relevant key to `.env`, or switch `llm.provider` to `ollama`. |

---

## Privacy & consent

Recording a call may require the consent of all participants depending on your
jurisdiction and the platform's terms. You are responsible for obtaining it.
This tool stores everything locally and sends nothing anywhere except the
transcript you explicitly submit to your chosen LLM provider.
