"""Session model + on-disk layout.

Each recording is a self-contained folder so the user can move/back-up/delete a
whole study session as one unit:

    sessions/2026-06-27_14-30/
        session.json     # metadata, markers, notes, summary (this model)
        recording.mp4     # raw screen+audio capture
        transcript.json   # full diarized transcript segments
        transcript.txt    # plain readable transcript
        ocr/              # captured slide frames + OCR text
        export/           # generated .md / .pdf
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional


@dataclass
class Marker:
    """A point-in-time bookmark on the session timeline."""
    timestamp: float                 # seconds from recording start
    label: str = "Marker"
    kind: str = "manual"             # manual | speaker | slide | highlight
    note: str = ""


@dataclass
class TranscriptSegment:
    start: float
    end: float
    text: str
    speaker: Optional[str] = None


@dataclass
class Notes:
    """Structured notes extracted from the transcript + OCR."""
    key_points: list[str] = field(default_factory=list)
    definitions: list[str] = field(default_factory=list)
    action_items: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    code_snippets: list[str] = field(default_factory=list)


@dataclass
class Summary:
    overview: str = ""
    sections: list[dict] = field(default_factory=list)   # {time,title,body}
    key_concepts: list[str] = field(default_factory=list)
    action_items: list[str] = field(default_factory=list)
    follow_up_questions: list[str] = field(default_factory=list)


@dataclass
class Session:
    """Everything we know about one recorded study session."""
    title: str
    created: str = field(default_factory=lambda: datetime.now().isoformat())
    duration: float = 0.0
    recording_path: str = ""
    language: str = "en"
    markers: list[Marker] = field(default_factory=list)
    transcript: list[TranscriptSegment] = field(default_factory=list)
    notes: Notes = field(default_factory=Notes)
    user_notes: str = ""  # free-form notes typed by the user in the Notes tab
    # [start, end] elapsed-seconds ranges where transcription was paused —
    # the final transcript excludes speech inside these ranges.
    paused_ranges: list = field(default_factory=list)
    summary: Summary = field(default_factory=Summary)

    # populated at runtime, not serialised:
    folder: Optional[Path] = field(default=None, compare=False, repr=False)

    # ---- folder helpers ---------------------------------------------
    @staticmethod
    def new(sessions_dir: Path, title: str = "") -> "Session":
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
        folder = sessions_dir / stamp
        # Avoid clobbering if two sessions start in the same minute.
        suffix = 1
        while folder.exists():
            suffix += 1
            folder = sessions_dir / f"{stamp}_{suffix}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "ocr").mkdir(exist_ok=True)
        (folder / "export").mkdir(exist_ok=True)
        s = Session(title=title or f"Study session {stamp}")
        s.folder = folder
        s.recording_path = str(folder / "recording.mp4")
        return s

    # ---- persistence -------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("folder", None)
        return d

    def save(self) -> None:
        if self.folder is None:
            raise ValueError("Session has no folder; create via Session.new().")
        with open(self.folder / "session.json", "w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh, indent=2, ensure_ascii=False)
        # Also drop a plain-text transcript for quick reading / grepping.
        if self.transcript:
            with open(self.folder / "transcript.txt", "w", encoding="utf-8") as fh:
                for seg in self.transcript:
                    who = f"[{seg.speaker}] " if seg.speaker else ""
                    fh.write(f"{_fmt(seg.start)} {who}{seg.text}\n")

    @staticmethod
    def load(folder: Path) -> "Session":
        with open(folder / "session.json", encoding="utf-8") as fh:
            data = json.load(fh)
        s = Session(
            title=data["title"],
            created=data.get("created", ""),
            duration=data.get("duration", 0.0),
            recording_path=data.get("recording_path", ""),
            language=data.get("language", "en"),
            markers=[Marker(**m) for m in data.get("markers", [])],
            transcript=[TranscriptSegment(**t) for t in data.get("transcript", [])],
            notes=Notes(**data.get("notes", {})),
            user_notes=data.get("user_notes", ""),
            paused_ranges=data.get("paused_ranges", []),
            summary=Summary(**data.get("summary", {})),
        )
        s.folder = folder
        return s


def _fmt(seconds: float) -> str:
    """Format seconds as [HH:MM:SS] for transcript lines."""
    s = int(seconds)
    return f"[{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}]"
