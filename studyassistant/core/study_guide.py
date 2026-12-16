"""📘 Study guide: turn a recording into a step-by-step how-to document (.docx).

Opt-in only — runs when the user clicks "Make study guide" on a recording.

How it works (the local LLM is text-only and has a small context window, so a
long class is handled in parts):
  1. The transcript is cut into ~8-minute parts.
  2. For each part the LLM writes a task title, goal, numbered steps — each
     tied to the transcript time where it's demonstrated — and tips. Parts
     without instructions (small talk, breaks) are skipped.
  3. Consecutive parts about the same task are merged.
  4. A screenshot is taken from the video just after each step; near-identical
     screens are skipped so the guide isn't ten copies of one slide.
  5. Everything is laid out as a Word document: overview, "before you start",
     contents, then each task with its steps, screenshots, tips and the
     time to rewatch in the recording.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from ..utils.platform_ffmpeg import NO_WINDOW, ffmpeg_path
from .summarizer import _parse_json, build_provider

Progress = Optional[Callable[[int, str], None]]   # (percent, message)

CHUNK_MINUTES = 8
MAX_SHOTS_PER_SECTION = 6
MAX_SHOTS = 80


class GuideCancelled(Exception):
    """The user pressed Cancel."""


@dataclass
class Step:
    text: str
    time: Optional[float] = None
    shot: Optional[Path] = None


@dataclass
class Section:
    title: str
    goal: str
    start: float
    end: float
    steps: list[Step] = field(default_factory=list)
    tips: list[str] = field(default_factory=list)


def hms(sec: float) -> str:
    s = int(sec)
    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def _parse_hms(text) -> Optional[float]:
    parts = str(text or "").strip().strip("[]").split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if not 1 <= len(nums) <= 3:
        return None
    sec = 0.0
    for n in nums:
        sec = sec * 60 + n
    return sec


# ---------------------------------------------------------------------------
# transcript → parts
# ---------------------------------------------------------------------------
def chunk_transcript(segments, minutes: float = CHUNK_MINUTES):
    """[(start, end, "[0:12:05] text\\n…"), …] in ~``minutes`` pieces."""
    chunks, cur, t0 = [], [], None
    span = minutes * 60
    for s in segments:
        text = (s.text or "").strip()
        if not text:
            continue
        if t0 is None:
            t0 = s.start
        if cur and s.start - t0 >= span:
            chunks.append((t0, s.start, "\n".join(cur)))
            cur, t0 = [], s.start
        cur.append(f"[{hms(s.start)}] {text}")
        last_end = s.end
    if cur:
        chunks.append((t0, last_end, "\n".join(cur)))
    return chunks


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------
def _llm_json(config, system: str, user: str, max_tokens: int = 900) -> dict:
    """Ask the configured LLM for a JSON object."""
    if config.get("llm.provider", "ollama") == "ollama":
        # Native API: lets us force valid JSON and raise the context window
        # (the OpenAI-compatible endpoint silently truncates long prompts).
        base = (config.secret("OLLAMA_BASE_URL") or "http://localhost:11434/v1")
        base = base.removesuffix("/v1").rstrip("/")
        body = {"model": config.get("llm.ollama.model", "llama3.2"),
                "stream": False, "format": "json",
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "options": {"num_ctx": 8192, "temperature": 0.2,
                            "num_predict": max_tokens}}
        req = urllib.request.Request(base + "/api/chat",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=900) as r:
                text = json.loads(r.read()).get("message", {}).get("content", "")
        except urllib.error.URLError as exc:
            raise RuntimeError(
                "Couldn't reach Ollama (the local AI). Make sure it's running "
                "and has the model: ollama pull "
                f"{config.get('llm.ollama.model', 'llama3.2')}") from exc
    else:
        text = build_provider(config).complete(
            system, user + "\n\nReturn ONLY the JSON object.",
            temperature=0.2, max_tokens=max_tokens)
    data = _parse_json(text)
    return data if isinstance(data, dict) else {}


_SECTION_SYSTEM = (
    "You turn part of a class or workshop recording into a practical how-to "
    "guide that a student can follow alone on their own computer. The "
    "transcript was made automatically, so some words are misheard — fix "
    "obvious mistakes from context (tool and product names especially). "
    "Describe only what the instructor actually shows or tells students to "
    "do. Never invent steps, settings or values that aren't in the transcript."
)

# Placeholders only — a small model copies realistic examples verbatim into
# its answer (sample steps, times AND titles), so never give it real content.
_SECTION_FORMAT = """Return a JSON object with exactly these keys:
{"relevant": true or false,
 "title": "<short name of the task taught in THIS part of the transcript>",
 "goal": "<one sentence: what the student will have achieved>",
 "steps": [{"time": "<h:mm:ss copied from the transcript line>", "text": "<one instruction>"}],
 "tips": ["<a tip or a mistake to avoid, as the instructor said it>"]}
Rules: steps are short imperative instructions, in order, using the exact names,
buttons, settings and values said in THIS transcript part; 3 to 12 steps; "time"
is copied from the [h:mm:ss] of the transcript line where that step is shown;
0 to 4 tips. If this part contains no instructions (small talk, a break, only
questions), return {"relevant": false}."""


def _clean(value) -> str:
    """Text from a model field; '' for placeholders echoed back or junk."""
    if isinstance(value, dict):  # e.g. {"text": "...", "tip": true}
        value = value.get("text") or next(
            (v for v in value.values() if isinstance(v, str)), "")
    text = str(value or "").strip()
    if not text or "<" in text and ">" in text:
        return ""
    return text


def _section_for(config, t0: float, t1: float, text: str) -> Optional[Section]:
    data = _llm_json(config, _SECTION_SYSTEM,
                     f"TRANSCRIPT PART ({hms(t0)} to {hms(t1)}):\n{text}\n\n"
                     + _SECTION_FORMAT)
    if not data or data.get("relevant") is False:
        return None
    steps, seen = [], set()
    for raw in data.get("steps") or []:
        if isinstance(raw, str):
            raw = {"text": raw}
        if not isinstance(raw, dict):
            continue
        text = _clean(raw.get("text"))
        if not text or text.lower() in seen:
            continue
        seen.add(text.lower())
        t = _parse_hms(raw.get("time"))
        if t is not None and not (t0 - 5 <= t <= t1 + 5):
            t = None  # a time outside this part is a model mistake
        steps.append(Step(text, t))
    if not steps:
        return None
    tips = [t for t in (_clean(x) for x in data.get("tips") or []) if t]
    return Section(title=_clean(data.get("title")) or "Untitled task",
                   goal=_clean(data.get("goal")),
                   start=t0, end=t1, steps=steps, tips=tips[:4])


_STOP = {"a", "an", "the", "and", "or", "to", "of", "in", "on", "for", "with",
         "your", "using", "how", "set", "up", "create", "part", "continued"}


def _similar(a: str, b: str) -> bool:
    wa = {w for w in re.findall(r"[a-z0-9]+", a.lower()) if w not in _STOP}
    wb = {w for w in re.findall(r"[a-z0-9]+", b.lower()) if w not in _STOP}
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.7


MAX_MERGED_STEPS = 16


def merge_sections(sections: list[Section]) -> list[Section]:
    """Join consecutive parts that clearly continue the same task.

    Deliberately strict: wrongly merging different workflows into one giant
    section is far worse for a reader than a task split in two."""
    out: list[Section] = []
    for s in sections:
        prev = out[-1] if out else None
        if (prev is not None and _similar(prev.title, s.title)
                and len(prev.steps) + len(s.steps) <= MAX_MERGED_STEPS):
            prev.end = s.end
            seen = {st.text.lower() for st in prev.steps}
            prev.steps += [st for st in s.steps if st.text.lower() not in seen]
            prev.tips = (prev.tips + [t for t in s.tips if t not in prev.tips])[:6]
        else:
            out.append(s)
    return out


def _overview(config, rec_title: str, sections: list[Section]) -> dict:
    listing = "\n".join(f"{i}. {s.title} — {s.goal}" for i, s in enumerate(sections, 1))
    data = _llm_json(
        config,
        "You write the opening of a study guide made from a class recording.",
        f"RECORDING: {rec_title}\nTASKS COVERED:\n{listing}\n\n"
        'Return a JSON object: {"title": "<guide title: what the class teaches>", '
        '"overview": "<2-3 sentences: what the student will learn and build>", '
        '"prerequisites": ["<an account, tool or file to set up before starting>"]}',
        max_tokens=500)
    return {"title": _clean(data.get("title")) or rec_title,
            "overview": _clean(data.get("overview")),
            "prerequisites": [p for p in (_clean(x) for x in data.get("prerequisites") or [])
                              if p][:10]}


# ---------------------------------------------------------------------------
# screenshots
# ---------------------------------------------------------------------------
def _grab_frame(video: Path, t: float, out: Path) -> bool:
    proc = subprocess.run(
        [ffmpeg_path(), "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video),
         "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", str(out)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        return False
    # ffmpeg's JPEGs lack the JFIF header Word's image reader (python-docx)
    # requires — re-save as a standard JPEG.
    try:
        from PIL import Image
        with Image.open(out) as im:
            im.convert("RGB").save(out.with_suffix(".tmp.jpg"), "JPEG", quality=85)
        out.with_suffix(".tmp.jpg").replace(out)
    except Exception:
        return False
    return True


def add_screenshots(video: Path, duration: float, sections: list[Section],
                    workdir: Path, on_tick=None, cancel=None) -> int:
    """Attach a frame to steps — the screen a few seconds after the step is
    described (instructors talk, then click). Skips repeats of the same screen."""
    try:
        import imagehash
        from PIL import Image
    except ImportError:  # no dedupe available: still works, just more images
        imagehash = None
    total, last_hash = 0, None
    for si, sec in enumerate(sections):
        kept = 0
        for step in sec.steps:
            if cancel is not None and cancel.is_set():
                raise GuideCancelled()
            if step.time is None or kept >= MAX_SHOTS_PER_SECTION or total >= MAX_SHOTS:
                continue
            t = min(step.time + 3, max(duration - 1, 0))
            out = workdir / f"s{si:02d}_{total:03d}.jpg"
            if not _grab_frame(video, t, out):
                continue
            if imagehash is not None:
                h = imagehash.phash(Image.open(out))
                if last_hash is not None and h - last_hash < 8:
                    out.unlink(missing_ok=True)   # same screen as before
                    continue
                last_hash = h
            step.shot = out
            kept += 1
            total += 1
            if on_tick:
                on_tick()
    return total


# ---------------------------------------------------------------------------
# Word document
# ---------------------------------------------------------------------------
def write_docx(path: Path, session, overview: dict, sections: list[Section]) -> Path:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Pt, RGBColor

    grey = RGBColor(0x6B, 0x72, 0x80)
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)

    def small(par, text, italic=False):
        r = par.add_run(text)
        r.font.size, r.font.color.rgb, r.italic = Pt(9), grey, italic
        return r

    doc.add_heading(overview["title"], 0)
    try:
        when = datetime.fromisoformat(session.created).strftime("%d %b %Y")
    except (ValueError, TypeError):
        when = ""
    small(doc.add_paragraph(),
          f"Study guide made from the recording “{session.title}”"
          f"{' · ' + when if when else ''} · {hms(session.duration)}. Written "
          "automatically by Study Assistant from the transcript — check steps "
          "against the video; the times show where to rewatch.", italic=True)

    if overview["overview"]:
        doc.add_heading("Overview", 1)
        doc.add_paragraph(overview["overview"])
    if overview["prerequisites"]:
        doc.add_heading("Before you start", 2)
        for p in overview["prerequisites"]:
            doc.add_paragraph(p, style="List Bullet")

    doc.add_heading("Contents", 1)
    for i, s in enumerate(sections, 1):
        par = doc.add_paragraph(f"{i}. {s.title}  ")
        small(par, f"({hms(s.start)} – {hms(s.end)})")

    for i, s in enumerate(sections, 1):
        doc.add_page_break()
        doc.add_heading(f"{i}. {s.title}", 1)
        if s.goal:
            par = doc.add_paragraph()
            par.add_run("Goal: ").bold = True
            par.add_run(s.goal)
        small(doc.add_paragraph(), f"▶ In the recording: {hms(s.start)} – {hms(s.end)}")
        doc.add_heading("Steps", 2)
        for n, step in enumerate(s.steps, 1):
            par = doc.add_paragraph()
            par.add_run(f"{n}. ").bold = True
            par.add_run(step.text)
            if step.time is not None:
                small(par, f"   ({hms(step.time)})")
            if step.shot is not None and step.shot.exists():
                doc.add_picture(str(step.shot), width=Inches(6.2))
                doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
                cap = doc.add_paragraph()
                cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
                small(cap, f"Screen at {hms(step.time)}", italic=True)
        if s.tips:
            doc.add_heading("Tips & common mistakes", 2)
            for t in s.tips:
                doc.add_paragraph(t, style="List Bullet")

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.stem + ".part.docx")
    doc.save(str(tmp))
    tmp.replace(path)
    return path


# ---------------------------------------------------------------------------
# the whole job
# ---------------------------------------------------------------------------
def default_path(session) -> Path:
    name = re.sub(r'[\\/:*?"<>|]+', "_", session.title or "").strip() or "Recording"
    return Path(session.folder) / "export" / f"{name} - Study guide.docx"


def estimate_minutes(config, session) -> int:
    """Rough run time, for the confirmation message."""
    parts = max(1, len(chunk_transcript(session.transcript)))
    # Measured: ~2.5 min per 8-minute part with llama3.2 on a laptop CPU.
    per_part = 2.5 if config.get("llm.provider", "ollama") == "ollama" else 0.3
    return max(1, round(parts * per_part + 1))


def make_study_guide(config, session, dest: Optional[Path] = None,
                     progress: Progress = None, cancel=None) -> Path:
    """Write the study guide for ``session`` and return its path."""
    if not session.transcript:
        raise RuntimeError("This recording has no transcript yet.")
    dest = Path(dest) if dest else default_path(session)

    def say(pct: int, msg: str) -> None:
        if progress:
            progress(max(0, min(99, pct)), msg)

    def check() -> None:
        if cancel is not None and cancel.is_set():
            raise GuideCancelled()

    chunks = chunk_transcript(session.transcript)
    sections: list[Section] = []
    started = time.monotonic()
    for i, (t0, t1, text) in enumerate(chunks):
        check()
        left = ""
        if i:
            per = (time.monotonic() - started) / i
            mins = round(per * (len(chunks) - i) / 60)
            left = f" — about {mins} min left" if mins >= 1 else " — almost done"
        say(int(i * 80 / len(chunks)),
            f"Writing part {i + 1} of {len(chunks)} ({hms(t0)}){left}")
        sec = _section_for(config, t0, t1, text)
        if sec:
            sections.append(sec)
    if not sections:
        raise RuntimeError("The AI found no step-by-step instructions in this "
                           "recording's transcript.")
    sections = merge_sections(sections)

    check()
    say(82, "Writing the overview…")
    overview = _overview(config, session.title, sections)

    workdir = Path(tempfile.mkdtemp(prefix="sa_guide_"))
    try:
        video = Path(session.recording_path)
        if not video.is_file():
            video = Path(session.folder) / "recording.mp4"
        if getattr(session, "has_video", True) and video.is_file():
            n_steps = sum(1 for s in sections for st in s.steps if st.time is not None)
            done = [0]

            def tick() -> None:
                done[0] += 1
                say(85 + int(12 * done[0] / max(1, min(n_steps, MAX_SHOTS))),
                    f"Taking screenshots… {done[0]}")
            say(85, "Taking screenshots…")
            add_screenshots(video, session.duration or 1e9, sections, workdir,
                            on_tick=tick, cancel=cancel)
        check()
        say(98, "Building the Word document…")
        return write_docx(dest, session, overview, sections)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
