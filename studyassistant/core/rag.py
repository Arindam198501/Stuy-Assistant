"""Local RAG over past recordings.

Every session's transcript (and your typed notes) is chunked and indexed so
the AI prompt and the summary generator can pull in relevant excerpts from
PAST recordings, not just the one on screen.

Retrieval is classic BM25 over words — no embedding model, no downloads, no
GPU: at personal scale (dozens to hundreds of sessions) lexical search is
fast (<50ms) and good enough for a 3B local LLM to work with. Chunks are
cached per session keyed by session.json's mtime, so repeat searches are
nearly free.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

_WORD = re.compile(r"[a-z0-9]+")
_CHUNK_CHARS = 500  # ~1 minute of speech per chunk


def _tokens(text: str) -> list[str]:
    return _WORD.findall(text.lower())


@dataclass
class Chunk:
    text: str
    title: str    # session title, cited in answers
    folder: str   # session folder path
    when: str     # YYYY-MM-DD
    t0: float     # start time of the chunk within the recording


class TranscriptIndex:
    def __init__(self, sessions_dir: Path) -> None:
        self.sessions_dir = Path(sessions_dir)
        # folder path -> (session.json mtime, chunks)
        self._cache: dict[str, tuple[float, list[Chunk]]] = {}

    # ---- corpus -------------------------------------------------------
    def _load_chunks(self, folder: Path) -> list[Chunk]:
        meta = folder / "session.json"
        try:
            mtime = meta.stat().st_mtime
        except OSError:
            return []
        cached = self._cache.get(str(folder))
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        title = data.get("title") or folder.name
        when = str(data.get("created", ""))[:10]

        chunks: list[Chunk] = []
        buf: list[str] = []
        size = 0
        t0 = 0.0
        for seg in data.get("transcript", []):
            text = (seg.get("text") or "").strip()
            if not text:
                continue
            if not buf:
                t0 = float(seg.get("start", 0.0))
            buf.append(text)
            size += len(text)
            if size >= _CHUNK_CHARS:
                chunks.append(Chunk(" ".join(buf), title, str(folder), when, t0))
                buf, size = [], 0
        if buf:
            chunks.append(Chunk(" ".join(buf), title, str(folder), when, t0))
        # The user's own notes are often the most valuable retrieval targets.
        notes = (data.get("user_notes") or "").strip()
        if notes:
            chunks.append(Chunk(f"[my notes] {notes[:800]}",
                                title, str(folder), when, 0.0))
        self._cache[str(folder)] = (mtime, chunks)
        return chunks

    def all_chunks(self, exclude: Optional[str] = None) -> list[Chunk]:
        out: list[Chunk] = []
        exclude_path = Path(exclude) if exclude else None

        def walk(d: Path) -> None:
            try:
                entries = list(d.iterdir())
            except OSError:
                return
            for p in entries:
                if not p.is_dir():
                    continue
                if (p / "session.json").exists():
                    if exclude_path is not None and p == exclude_path:
                        continue
                    out.extend(self._load_chunks(p))
                else:
                    walk(p)  # a user folder: recurse into it

        walk(self.sessions_dir)
        return out

    # ---- retrieval (BM25) ----------------------------------------------
    def search(self, query: str, k: int = 4,
               exclude: Optional[str] = None) -> list[Chunk]:
        chunks = self.all_chunks(exclude=exclude)
        if not chunks:
            return []
        q_terms = _tokens(query)
        docs = [_tokens(c.text) for c in chunks]
        n = len(docs)
        avg_len = sum(len(d) for d in docs) / max(n, 1)
        df: dict[str, int] = {}
        for d in docs:
            for w in set(d):
                df[w] = df.get(w, 0) + 1

        k1, b = 1.5, 0.75
        scored: list[tuple[float, Chunk]] = []
        for chunk, doc in zip(chunks, docs):
            tf: dict[str, int] = {}
            for w in doc:
                tf[w] = tf.get(w, 0) + 1
            score = 0.0
            for w in q_terms:
                f = tf.get(w)
                if not f:
                    continue
                idf = math.log((n - df[w] + 0.5) / (df[w] + 0.5) + 1)
                score += idf * f * (k1 + 1) / (
                    f + k1 * (1 - b + b * len(doc) / avg_len))
            if score > 0:
                scored.append((score, chunk))
        scored.sort(key=lambda x: -x[0])
        return [c for _, c in scored[:k]]


def format_chunks(chunks: list[Chunk], limit_each: int = 450) -> str:
    """Render retrieved chunks for an LLM prompt, citing their source."""
    lines = []
    for c in chunks:
        mm, ss = divmod(int(c.t0), 60)
        lines.append(f'--- from recording "{c.title}" ({c.when}, at '
                     f'{mm:02d}:{ss:02d}):\n{c.text[:limit_each]}')
    return "\n".join(lines)
