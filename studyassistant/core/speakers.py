"""Per-speaker talk-time statistics from a diarized transcript.

Given transcript segments that carry a ``speaker`` label, this computes how long
each speaker talked, their share of the conversation, and how many turns they
took. Used by the Review view, the export, and the LLM summary prompt.

If the transcript has no speaker labels (diarization disabled/unavailable),
everything collapses into a single "Unknown speaker" bucket whose talk time is
the total speech time — still informative, just not split per person.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass


@dataclass
class SpeakerStat:
    speaker: str
    seconds: float
    percent: float
    turns: int


def hms(seconds: float) -> str:
    s = int(round(seconds))
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def speaker_talk_time(transcript) -> list[SpeakerStat]:
    """Return per-speaker stats, longest talker first."""
    totals: dict[str, float] = defaultdict(float)
    turns: dict[str, int] = defaultdict(int)
    for seg in transcript:
        spk = seg.speaker or "Unknown speaker"
        totals[spk] += max(0.0, seg.end - seg.start)
        turns[spk] += 1

    grand = sum(totals.values()) or 1.0
    stats = [
        SpeakerStat(speaker=spk, seconds=secs,
                    percent=100.0 * secs / grand, turns=turns[spk])
        for spk, secs in totals.items()
    ]
    stats.sort(key=lambda s: s.seconds, reverse=True)
    return stats
