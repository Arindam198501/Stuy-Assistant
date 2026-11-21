"""Export a session to Markdown and PDF.

Markdown is the source of truth (Notion/Obsidian friendly); the PDF is rendered
from the same content via fpdf2 (pure-python, no native deps). Both include the
title, date, timestamps, and a reference to the recording file path.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from .session import Session, minute_paragraphs


def _hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def _pretty_date(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------
def to_markdown(session: Session) -> str:
    s = session
    out: list[str] = []
    out.append(f"# {s.title}\n")
    out.append(f"*Date:* {_pretty_date(s.created)}  ")
    out.append(f"*Duration:* {_hms(s.duration)}  ")
    out.append(f"*Recording:* `{s.recording_path}`\n")

    if s.summary.overview:
        out.append("## Overview\n")
        out.append(s.summary.overview + "\n")

    if s.user_notes.strip():
        out.append("## My notes\n")
        out.append(s.user_notes.strip() + "\n")

    from .speakers import speaker_talk_time, hms
    stats = speaker_talk_time(s.transcript)
    if s.transcript:
        out.append("## Talk time by speaker\n")
        out.append("| Speaker | Time | Share | Turns |")
        out.append("|---|---|---|---|")
        for st in stats:
            out.append(f"| {st.speaker} | {hms(st.seconds)} | "
                       f"{st.percent:.0f}% | {st.turns} |")
        out.append("")

    if s.summary.sections:
        out.append("## Section-by-section\n")
        for sec in s.summary.sections:
            t = sec.get("time", "")
            out.append(f"### {('[' + t + '] ') if t else ''}{sec.get('title', '')}\n")
            out.append(sec.get("body", "") + "\n")

    if s.summary.key_concepts or s.notes.definitions:
        out.append("## Concepts to learn\n")
        for c in s.summary.key_concepts:
            out.append(f"- {c}")
        for d in s.notes.definitions:
            out.append(f"- {d}")
        out.append("")

    actions = s.summary.action_items or s.notes.action_items
    if actions:
        out.append("## Action items\n")
        out += [f"- [ ] {a}" for a in actions]
        out.append("")

    if s.notes.key_points:
        out.append("## Key points\n")
        out += [f"- {k}" for k in s.notes.key_points]
        out.append("")

    if s.summary.follow_up_questions or s.notes.questions:
        out.append("## Follow-up questions\n")
        for q in s.summary.follow_up_questions:
            out.append(f"- {q}")
        for q in s.notes.questions:
            out.append(f"- {q}")
        out.append("")

    if s.notes.code_snippets:
        out.append("## Captured code / formulas (OCR)\n")
        for block in s.notes.code_snippets:
            out.append("```\n" + block + "\n```\n")

    if s.markers:
        out.append("## Timeline markers\n")
        out += [f"- `{_hms(m.timestamp)}` **{m.label}** ({m.kind})"
                + (f" — {m.note}" if m.note else "")
                for m in s.markers]
        out.append("")

    if s.transcript:
        out.append("## Full transcript\n")
        for start, spk, text in minute_paragraphs(s.transcript):
            who = f"**{spk}:** " if spk else ""
            out.append(f"`{_hms(start)}` {who}{text}\n")
        out.append("")

    return "\n".join(out)


def export_markdown(session: Session, out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(to_markdown(session), encoding="utf-8")
    return out_path


# ---------------------------------------------------------------------------
# PDF (fpdf2)
# ---------------------------------------------------------------------------
def export_pdf(session: Session, out_path: Path) -> Path:
    from fpdf import FPDF
    from fpdf.enums import XPos, YPos

    s = session
    out_path.parent.mkdir(parents=True, exist_ok=True)

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    def text(txt: str) -> str:
        # fpdf2's core fonts are latin-1; drop characters they can't encode.
        return txt.encode("latin-1", "replace").decode("latin-1")

    def line(txt: str, h: float) -> None:
        # Always return the cursor to the left margin on the next line; the
        # multi_cell default leaves x at the right edge, which would starve the
        # following full-width cell of horizontal space.
        pdf.multi_cell(0, h, text(txt), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    def heading(txt: str, size: int = 14) -> None:
        pdf.set_font("Helvetica", "B", size)
        line(txt, 8)
        pdf.ln(1)

    def body(txt: str) -> None:
        pdf.set_font("Helvetica", "", 11)
        line(txt, 6)
        pdf.ln(1)

    # Title block
    pdf.set_font("Helvetica", "B", 18)
    line(s.title, 10)
    pdf.set_font("Helvetica", "I", 10)
    line(f"{_pretty_date(s.created)}  |  Duration {_hms(s.duration)}", 6)
    line(f"Recording: {s.recording_path}", 6)
    pdf.ln(3)

    if s.summary.overview:
        heading("Overview")
        body(s.summary.overview)

    if s.user_notes.strip():
        heading("My notes")
        body(s.user_notes.strip())

    from .speakers import speaker_talk_time, hms
    if s.transcript:
        heading("Talk time by speaker")
        for st in speaker_talk_time(s.transcript):
            body(f"{st.speaker}: {hms(st.seconds)}  ({st.percent:.0f}%, {st.turns} turns)")

    for sec in s.summary.sections:
        t = sec.get("time", "")
        heading(f"{('[' + t + '] ') if t else ''}{sec.get('title', '')}", 12)
        body(sec.get("body", ""))

    if s.summary.key_concepts or s.notes.definitions:
        heading("Concepts to learn")
        for c in s.summary.key_concepts:
            body(f"- {c}")
        for d in s.notes.definitions:
            body(f"- {d}")

    actions = s.summary.action_items or s.notes.action_items
    if actions:
        heading("Action items")
        for a in actions:
            body(f"[ ] {a}")

    if s.notes.key_points:
        heading("Key points")
        for k in s.notes.key_points:
            body(f"- {k}")

    if s.summary.follow_up_questions:
        heading("Follow-up questions")
        for q in s.summary.follow_up_questions:
            body(f"- {q}")

    if s.markers:
        heading("Timeline markers")
        for m in s.markers:
            body(f"{_hms(m.timestamp)}  {m.label} ({m.kind})")

    pdf.output(str(out_path))
    return out_path
