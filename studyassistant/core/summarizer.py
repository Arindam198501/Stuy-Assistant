"""LLM-backed study summary, with a provider behind one interface.

Providers: OpenAI, Anthropic, or a local Ollama endpoint (OpenAI-compatible).
All three are asked for the *same* strict JSON shape so we can deserialize into
the Summary dataclass regardless of provider. The provider is chosen in
config.yaml -> llm.provider and keys come from .env.
"""
from __future__ import annotations

import json
import re
from typing import Protocol

from .session import Marker, Summary, TranscriptSegment

_SYSTEM = (
    "You are a meticulous study assistant. You read a transcript of a lecture or "
    "meeting (with timestamps and any on-screen text) and produce structured study "
    "notes. Be accurate and concise; never invent facts that aren't supported by "
    "the transcript — EXCEPT in key_concepts, where you should TEACH: identify "
    "the terms, techniques and ideas mentioned in the session that are worth "
    "learning, and explain each one in plain language using your general "
    "knowledge, so the reader actually learns the concept rather than just "
    "recalling that it came up."
)

# We ask for a fixed JSON schema so parsing is provider-independent.
_SCHEMA_HINT = """Return ONLY valid JSON (no markdown fences) with this shape:
{
  "overview": "3-5 sentence overview",
  "sections": [{"time": "HH:MM:SS", "title": "...", "body": "2-4 sentences"}],
  "key_concepts": ["Term name: two or three plain-language sentences that teach this concept from general knowledge, plus how it came up in the session.", ...],
  "action_items": ["...", ...],
  "follow_up_questions": ["...", ...]
}
key_concepts entries are plain STRINGS (not objects): the term's name, a colon, then the teaching explanation. Pick the 4-8 most learning-worthy terms that actually appeared in the transcript (technical terms, named methods, jargon — even mentioned only in passing). Only terms from the transcript — never invent or import terms from elsewhere."""


class LLMProvider(Protocol):
    def complete(self, system: str, user: str, *, temperature: float,
                 max_tokens: int | None = None) -> str: ...


# ---------------------------------------------------------------------------
class OpenAIProvider:
    def __init__(self, api_key: str, model: str) -> None:
        from openai import OpenAI
        self._client = OpenAI(api_key=api_key)
        self.model = model

    def complete(self, system: str, user: str, *, temperature: float,
                 max_tokens: int | None = None) -> str:
        kwargs = {"max_tokens": max_tokens} if max_tokens else {}
        resp = self._client.chat.completions.create(
            model=self.model, temperature=temperature,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            **kwargs,
        )
        return resp.choices[0].message.content or ""

    def stream_complete(self, system: str, user: str, *, temperature: float,
                        max_tokens: int | None = None,
                        on_delta=None) -> str:
        """Like complete() but streams; on_delta receives the text SO FAR
        after each chunk, so slow local models feel responsive."""
        kwargs = {"max_tokens": max_tokens} if max_tokens else {}
        stream = self._client.chat.completions.create(
            model=self.model, temperature=temperature, stream=True,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            **kwargs,
        )
        parts: list[str] = []
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content or ""
            if delta:
                parts.append(delta)
                if on_delta:
                    on_delta("".join(parts))
        return "".join(parts)


class OllamaProvider(OpenAIProvider):
    """Ollama exposes an OpenAI-compatible API, so we reuse that client."""
    def __init__(self, base_url: str, model: str) -> None:
        from openai import OpenAI
        # Ollama ignores the key but the SDK requires a non-empty string.
        self._client = OpenAI(base_url=base_url, api_key="ollama")
        self.model = model


class AnthropicProvider:
    def __init__(self, api_key: str, model: str) -> None:
        import anthropic
        self._client = anthropic.Anthropic(api_key=api_key)
        self.model = model

    def complete(self, system: str, user: str, *, temperature: float,
                 max_tokens: int | None = None) -> str:
        resp = self._client.messages.create(
            model=self.model, max_tokens=max_tokens or 2000,
            temperature=temperature,
            system=system, messages=[{"role": "user", "content": user}],
        )
        return "".join(block.text for block in resp.content if block.type == "text")


# ---------------------------------------------------------------------------
def build_provider(config) -> LLMProvider:
    provider = config.get("llm.provider", "openai")
    if provider == "anthropic":
        key = config.secret("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY missing in .env")
        return AnthropicProvider(key, config.get("llm.anthropic.model", "claude-opus-4-8"))
    if provider == "ollama":
        base = config.secret("OLLAMA_BASE_URL") or "http://localhost:11434/v1"
        return OllamaProvider(base, config.get("llm.ollama.model", "llama3.1"))
    key = config.secret("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("OPENAI_API_KEY missing in .env")
    return OpenAIProvider(key, config.get("llm.openai.model", "gpt-4o"))


def _build_prompt(title: str, transcript: list[TranscriptSegment],
                  markers: list[Marker], ocr_text: str,
                  past_context: str = "") -> str:
    lines = [f"SESSION TITLE: {title}", "", "TRANSCRIPT (timestamped):"]
    for seg in transcript:
        who = f"{seg.speaker}: " if seg.speaker else ""
        lines.append(f"[{_hms(seg.start)}] {who}{seg.text}")
    from .speakers import speaker_talk_time, hms
    stats = speaker_talk_time(transcript)
    if transcript and any(s.speaker != "Unknown speaker" for s in stats):
        lines += ["", "TALK TIME BY SPEAKER:"]
        lines += [f"- {s.speaker}: {hms(s.seconds)} ({s.percent:.0f}%, {s.turns} turns)"
                  for s in stats]

    if markers:
        lines += ["", "USER MARKERS:"]
        lines += [f"[{_hms(m.timestamp)}] {m.label} ({m.kind})" for m in markers]
    if ocr_text.strip():
        lines += ["", "ON-SCREEN TEXT (OCR, may be noisy):", ocr_text[:4000]]
    if past_context.strip():
        lines += ["", "RELATED EXCERPTS FROM THE USER'S PAST RECORDINGS "
                      "(for continuity — if clearly related, mention the "
                      "connection in the overview, citing the recording "
                      "title; otherwise ignore):", past_context[:2500]]
    lines += ["", _SCHEMA_HINT]
    return "\n".join(lines)


def _normalize_concepts(items, transcript_text: str) -> list[str]:
    """Coerce key_concepts into 'Term: explanation' strings and drop entries
    whose term never occurs in the transcript (small local models sometimes
    return objects instead of strings, or import terms from the prompt's own
    example rather than the session)."""
    out: list[str] = []
    for item in items or []:
        if isinstance(item, dict):
            out.extend(f"{k}: {v}" for k, v in item.items())
        elif isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif item is not None:
            out.append(str(item))
    low = transcript_text.lower()
    if low:
        def mentioned(entry: str) -> bool:
            term = entry.split(":", 1)[0]
            words = [w for w in re.findall(r"[A-Za-z0-9]+", term) if len(w) >= 3]
            return any(w.lower() in low for w in words) if words else True
        kept = [e for e in out if mentioned(e)]
        if kept:  # never filter down to nothing over a heuristic
            out = kept
    return out


def generate_summary(config, title: str, transcript: list[TranscriptSegment],
                     markers: list[Marker], ocr_text: str = "",
                     past_context: str = "") -> Summary:
    """Run the configured LLM and parse its JSON into a Summary."""
    provider = build_provider(config)
    user = _build_prompt(title, transcript, markers, ocr_text, past_context)
    raw = provider.complete(_SYSTEM, user,
                            temperature=float(config.get("llm.temperature", 0.3)))
    data = _parse_json(raw)
    transcript_text = " ".join(seg.text for seg in transcript)
    return Summary(
        overview=data.get("overview", ""),
        sections=data.get("sections", []),
        key_concepts=_normalize_concepts(data.get("key_concepts", []),
                                         transcript_text),
        action_items=[str(a) for a in data.get("action_items", []) or []],
        follow_up_questions=[str(q) for q
                             in data.get("follow_up_questions", []) or []],
    )


_QA_SYSTEM = (
    "You are a helpful assistant for someone attending a meeting or lecture. "
    "Between the <transcript> tags you get the session transcript so far "
    "(live speech-to-text — expect recognition errors; it may be empty).\n"
    "- If the question is about the session ('what did they say about…', "
    "'when is the exam', 'summarize so far'), answer from the transcript and "
    "never invent things that were not said.\n"
    "- A PAST RECORDINGS section may contain excerpts retrieved from the "
    "user's earlier recorded sessions. Use them when they answer the "
    "question, and say which recording the information came from (by its "
    "title). Do not confuse past recordings with the current session.\n"
    "- Any other question ('what is a token?', 'explain X') answer directly "
    "from your general knowledge, like a normal assistant. Use the session "
    "as context when it helps (e.g. explain a term the way it was used in "
    "the session).\n"
    "- Be brief: 1-3 sentences, unless the user explicitly asks for detail."
)


def answer_question(config, question: str, transcript_text: str,
                    title: str = "", on_delta=None,
                    past_chunks=None) -> str:
    """Answer a user question, with the session transcript as context.

    ``past_chunks`` (from rag.TranscriptIndex.search) adds retrieved excerpts
    of earlier recordings, so questions can span the whole session history.

    Used mid-recording, so it must feel fast: the transcript is capped (on
    CPU, prompt processing dominates latency), answers are token-capped, and
    when the provider supports it the reply is STREAMED — ``on_delta`` gets
    the text so far after every chunk.
    """
    provider = build_provider(config)
    context = transcript_text[-4000:]
    past = ""
    if past_chunks:
        from .rag import format_chunks
        past = ("\n\nPAST RECORDINGS (retrieved excerpts from the user's "
                "earlier sessions):\n" + format_chunks(past_chunks))
    user = (f"SESSION TITLE: {title}\n\n"
            f"<transcript>\n{context}\n</transcript>"
            f"{past}\n\n"
            f"QUESTION: {question}")
    temp = float(config.get("llm.temperature", 0.3))
    if on_delta is not None and hasattr(provider, "stream_complete"):
        return provider.stream_complete(
            _QA_SYSTEM, user, temperature=temp, max_tokens=250,
            on_delta=on_delta).strip()
    return provider.complete(
        _QA_SYSTEM, user, temperature=temp, max_tokens=250).strip()


def start_ollama_keepalive(config) -> None:
    """Keep the local Ollama model loaded so questions never pay a cold start.

    Ollama unloads a model after ~5 idle minutes; reloading costs ~30s on a
    laptop CPU. A tiny no-prompt request loads the model and pins it for 30
    minutes; repeating every 10 minutes keeps it resident while the app runs.
    No-op for cloud providers.
    """
    if config.get("llm.provider") != "ollama":
        return
    import json as _json
    import threading
    import time as _time
    import urllib.request

    base = (config.secret("OLLAMA_BASE_URL") or "http://localhost:11434/v1")
    base = base.removesuffix("/v1").rstrip("/")
    model = config.get("llm.ollama.model", "llama3.2")

    def ping_forever() -> None:
        while True:
            try:
                req = urllib.request.Request(
                    base + "/api/generate",
                    data=_json.dumps({"model": model,
                                      "keep_alive": "30m"}).encode(),
                    headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=180).read()
            except Exception:
                pass  # Ollama not running — the next ping will retry
            _time.sleep(600)

    threading.Thread(target=ping_forever, daemon=True).start()


def _parse_json(raw: str) -> dict:
    """Tolerant JSON extraction — strips code fences / surrounding prose."""
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.S)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                pass
    # Last resort: surface the raw text as the overview so nothing is lost.
    return {"overview": raw}


def _hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"
