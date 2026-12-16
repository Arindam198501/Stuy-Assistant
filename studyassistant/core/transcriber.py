"""Speech-to-text, with a swappable engine behind one interface.

The app talks only to ``Transcriber`` / ``transcribe()``; the concrete engine
(Whisper local, Deepgram, AssemblyAI) is selected from config.yaml. Each engine
returns a uniform list[TranscriptSegment] so downstream code never branches on
the engine.

Optional speaker diarization is layered on top via pyannote when enabled.
"""
from __future__ import annotations

import os
from typing import Optional, Protocol

from .session import TranscriptSegment


class Transcriber(Protocol):
    def transcribe(self, audio_path: str, language: str = "en") -> list[TranscriptSegment]:
        ...


# --------------------------------------------------------------------------
# Whisper (local, default — no API key required)
# --------------------------------------------------------------------------
class WhisperTranscriber:
    def __init__(self, model_name: str = "base", english_output: bool = False) -> None:
        self.model_name = model_name
        self.english_output = english_output
        self.last_language: Optional[str] = None  # detected source language
        self._model = None  # lazy: loading the model is slow + heavy

    def _ensure_model(self):
        if self._model is None:
            import whisper  # imported lazily so the app starts without torch loaded
            self._model = whisper.load_model(self.model_name)
        return self._model

    def transcribe(self, audio_path: str, language: str = "en") -> list[TranscriptSegment]:
        model = self._ensure_model()
        if self.english_output:
            # Detect the language; Whisper's "translate" task outputs English
            # (English audio passes through as a normal transcription).
            kwargs = {"task": "translate"}
        else:
            kwargs = {} if language in ("", "auto") else {"language": language}
        result = model.transcribe(audio_path, **kwargs)
        self.last_language = result.get("language")
        return [
            TranscriptSegment(start=float(s["start"]), end=float(s["end"]),
                              text=s["text"].strip())
            for s in result.get("segments", [])
        ]


# --------------------------------------------------------------------------
# faster-whisper (local, CTranslate2 backend — ~5x faster than openai-whisper
# on CPU at the same accuracy, which is what makes live transcription viable)
# --------------------------------------------------------------------------
class FasterWhisperTranscriber:
    # Loaded models are cached for the app's lifetime and shared across
    # recordings: without this, every Start paid a fresh 10-20s model load
    # before the first live line could appear.
    _MODELS: dict = {}
    _LOCK = None  # created lazily; guards concurrent first loads

    def __init__(self, model_name: str = "base", english_output: bool = False) -> None:
        self.model_name = model_name
        self.english_output = english_output
        self.last_language: Optional[str] = None  # detected source language

    def _ensure_model(self):
        import threading
        cls = FasterWhisperTranscriber
        if cls._LOCK is None:
            cls._LOCK = threading.Lock()
        with cls._LOCK:
            if self.model_name not in cls._MODELS:
                from faster_whisper import WhisperModel
                cls._MODELS[self.model_name] = WhisperModel(
                    self.model_name, device="cpu", compute_type="int8")
            return cls._MODELS[self.model_name]

    def _english(self, model, audio_path: str, preferred: Optional[str]):
        """Always-English output. Detect the spoken language first (segments
        are lazy, so nothing is decoded yet): English is transcribed as-is,
        anything else is translated into English by Whisper itself."""
        segments, info = model.transcribe(audio_path, language=None,
                                          vad_filter=True)
        guessed = getattr(info, "language", None) or "en"
        detected = guessed
        prob = float(getattr(info, "language_probability", 1.0) or 0.0)
        # Short/quiet chunks get shaky guesses (accented English heard as
        # Hindi, say): trust the configured language when unsure.
        if prob < 0.5 and preferred:
            detected = preferred
        self.last_language = detected
        if detected == "en":
            if guessed != "en":  # first pass would decode in the wrong language
                segments, _ = model.transcribe(audio_path, language="en",
                                               vad_filter=True)
            return segments
        segments, _ = model.transcribe(audio_path, language=detected,
                                       task="translate", vad_filter=True)
        return segments

    def preload(self) -> None:
        """Load the model now (called in a background thread at app start)."""
        self._ensure_model()

    def transcribe(self, audio_path: str, language: str = "en") -> list[TranscriptSegment]:
        model = self._ensure_model()
        lang = None if language in ("", "auto") else language
        if self.english_output:
            segments = self._english(model, audio_path, preferred=lang)
        else:
            # vad_filter drops non-speech audio so silent chunks yield no text
            # instead of hallucinated filler ("Thanks for watching!" etc.).
            segments, info = model.transcribe(audio_path, language=lang,
                                              vad_filter=True)
            self.last_language = getattr(info, "language", lang)
        return [
            TranscriptSegment(start=float(s.start), end=float(s.end),
                              text=s.text.strip())
            for s in segments if s.text.strip()
        ]


# --------------------------------------------------------------------------
# Deepgram (API)
# --------------------------------------------------------------------------
class DeepgramTranscriber:
    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def transcribe(self, audio_path: str, language: str = "en") -> list[TranscriptSegment]:
        from deepgram import DeepgramClient, PrerecordedOptions, FileSource

        dg = DeepgramClient(self.api_key)
        with open(audio_path, "rb") as fh:
            source: FileSource = {"buffer": fh.read()}
        opts = PrerecordedOptions(
            model="nova-2", smart_format=True, diarize=True,
            language=None if language == "auto" else language,
        )
        resp = dg.listen.prerecorded.v("1").transcribe_file(source, opts)
        words = resp["results"]["channels"][0]["alternatives"][0].get("words", [])
        return _segments_from_words(words)


# --------------------------------------------------------------------------
# AssemblyAI (API)
# --------------------------------------------------------------------------
class AssemblyAITranscriber:
    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def transcribe(self, audio_path: str, language: str = "en") -> list[TranscriptSegment]:
        import assemblyai as aai

        aai.settings.api_key = self.api_key
        cfg = aai.TranscriptionConfig(speaker_labels=True,
                                      language_code=None if language == "auto" else language)
        transcript = aai.Transcriber().transcribe(audio_path, cfg)
        segs: list[TranscriptSegment] = []
        for utt in (transcript.utterances or []):
            segs.append(TranscriptSegment(
                start=utt.start / 1000.0, end=utt.end / 1000.0,
                text=utt.text.strip(), speaker=f"Speaker {utt.speaker}",
            ))
        return segs


def _segments_from_words(words: list[dict]) -> list[TranscriptSegment]:
    """Group Deepgram word objects into per-speaker utterance segments."""
    segs: list[TranscriptSegment] = []
    cur: Optional[dict] = None
    for w in words:
        spk = w.get("speaker")
        word = w.get("punctuated_word", w.get("word", ""))
        if cur is None or cur["speaker"] != spk:
            if cur:
                segs.append(_finish(cur))
            cur = {"speaker": spk, "start": w["start"], "end": w["end"], "words": [word]}
        else:
            cur["end"] = w["end"]
            cur["words"].append(word)
    if cur:
        segs.append(_finish(cur))
    return segs


def _finish(cur: dict) -> TranscriptSegment:
    spk = cur["speaker"]
    return TranscriptSegment(
        start=float(cur["start"]), end=float(cur["end"]),
        text=" ".join(cur["words"]).strip(),
        speaker=f"Speaker {spk}" if spk is not None else None,
    )


# --------------------------------------------------------------------------
# Optional diarization for engines that don't provide it (e.g. local Whisper)
# --------------------------------------------------------------------------
def apply_diarization(segments: list[TranscriptSegment], audio_path: str,
                      hf_token: str) -> list[TranscriptSegment]:
    """Assign speaker labels using pyannote, matched onto existing segments.

    Best-effort: if pyannote isn't installed or the model can't load, the
    original segments are returned unchanged so transcription still succeeds.
    """
    try:
        from pyannote.audio import Pipeline
    except Exception:
        return segments
    try:
        pipeline = Pipeline.from_pretrained(
            "pyannote/speaker-diarization-3.1", use_auth_token=hf_token)
        diary = pipeline(audio_path)
    except Exception:
        return segments

    # Map each transcript segment to the speaker whose turn overlaps its midpoint.
    turns = [(t.start, t.end, lbl) for t, _, lbl in diary.itertracks(yield_label=True)]
    for seg in segments:
        mid = (seg.start + seg.end) / 2
        for start, end, lbl in turns:
            if start <= mid <= end:
                seg.speaker = f"Speaker {lbl.split('_')[-1]}"
                break
    return segments


# --------------------------------------------------------------------------
# Factory
# --------------------------------------------------------------------------
def build_transcriber(config, model: str | None = None) -> Transcriber:
    """Construct the configured engine, reading keys from the environment."""
    engine = config.get("transcription.engine", "whisper")
    # Transcript + subtitles always in English: other languages are translated
    # (local Whisper engines only — Deepgram/AssemblyAI transcribe as spoken).
    english = bool(config.get("transcription.english_output", True))
    if engine == "deepgram":
        key = config.secret("DEEPGRAM_API_KEY")
        if not key:
            raise RuntimeError("DEEPGRAM_API_KEY missing in .env")
        return DeepgramTranscriber(key)
    if engine == "assemblyai":
        key = config.secret("ASSEMBLYAI_API_KEY")
        if not key:
            raise RuntimeError("ASSEMBLYAI_API_KEY missing in .env")
        return AssemblyAITranscriber(key)
    if engine == "openai_whisper":
        # the original torch-based implementation, kept as a fallback
        return WhisperTranscriber(model or config.get("transcription.whisper.model", "base"),
                                  english_output=english)
    # default: local whisper via the fast CTranslate2 backend
    return FasterWhisperTranscriber(model or config.get("transcription.whisper.model", "base"),
                                    english_output=english)


def live_model(config) -> str:
    """Model for the LIVE preview. Each 5-second chunk must be transcribed in
    under 5 seconds or the feed falls ever further behind; 'medium' takes
    8-15 s per chunk on a typical laptop CPU. So the live feed uses a fast
    model, while the final transcript keeps the accurate configured one."""
    return config.get("transcription.live_model", "base")
