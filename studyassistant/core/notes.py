"""Lightweight note extraction from transcript + OCR text.

This is a fast, offline first pass (heuristics + regex) so the Review view shows
useful notes immediately, even before the user runs the LLM summary. The LLM
summary (summarizer.py) produces the richer, polished output.
"""
from __future__ import annotations

import re

from .ocr import OCRResult
from .session import Notes, TranscriptSegment

# Phrases that tend to introduce the interesting bits of a lecture/meeting.
_ACTION_CUES = re.compile(
    r"\b(todo|to-do|action item|let's|we need to|you should|make sure|"
    r"don't forget|remember to|assign(ed)?|deadline|due|by (monday|tuesday|"
    r"wednesday|thursday|friday|next week|tomorrow))\b", re.I)
_DEFINITION_CUES = re.compile(
    r"\b(is defined as|means that|refers to|is called|in other words|"
    r"is known as|definition of)\b", re.I)
_KEYPOINT_CUES = re.compile(
    r"\b(the key|importantly|the main|note that|crucially|remember that|"
    r"the takeaway|in summary|to summarize|the point is)\b", re.I)
# Heuristics for "this looks like code" lines pulled from OCR.
_CODE_CUES = re.compile(
    r"(def |class |import |function |=>|;\s*$|\{\s*$|</?\w+>|"
    r"public |private |const |let |var |#include|println|console\.)", re.M)


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    return [p.strip() for p in parts if len(p.strip()) > 3]


def extract_notes(transcript: list[TranscriptSegment],
                  ocr: OCRResult | None = None) -> Notes:
    notes = Notes()
    seen: set[str] = set()

    for seg in transcript:
        for sent in _split_sentences(seg.text):
            low = sent.lower()
            if low in seen:
                continue
            if _ACTION_CUES.search(sent):
                notes.action_items.append(sent)
                seen.add(low)
            if _DEFINITION_CUES.search(sent):
                notes.definitions.append(sent)
                seen.add(low)
            if _KEYPOINT_CUES.search(sent):
                notes.key_points.append(sent)
                seen.add(low)
            if sent.endswith("?"):
                notes.questions.append(sent)
                seen.add(low)

    # Pull code / formulas / structured data out of the OCR text.
    if ocr:
        for cap in ocr.captures:
            for block in _code_blocks(cap.text):
                if block not in notes.code_snippets:
                    notes.code_snippets.append(block)

    # If nothing matched a cue, fall back to the longest sentences as key points
    # so the panel is never empty.
    if not notes.key_points and transcript:
        longest = sorted(
            (s for seg in transcript for s in _split_sentences(seg.text)),
            key=len, reverse=True)[:5]
        notes.key_points = longest

    return notes


def _code_blocks(ocr_text: str) -> list[str]:
    """Return contiguous line groups from OCR text that look like code."""
    blocks: list[str] = []
    buf: list[str] = []
    for line in ocr_text.splitlines():
        if _CODE_CUES.search(line):
            buf.append(line.rstrip())
        elif buf:
            blocks.append("\n".join(buf))
            buf = []
    if buf:
        blocks.append("\n".join(buf))
    return blocks
