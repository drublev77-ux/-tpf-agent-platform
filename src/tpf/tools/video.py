"""What a worker can get out of a client's video without watching it: still frames across its length and
the words spoken in it. ffmpeg cuts the frames; the speech is recognised in a child process. A photo is the same
kind of evidence with one frame and no speech: `look` makes it small enough for the model."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from tpf.tools import speech

log = logging.getLogger("tpf.video")

MAX_SECONDS = 300          # only the first five minutes are looked at
MAX_FRAMES = 16
PHOTO_SIDE = 2000          # the longer side of a photo shown to the model; documents stay readable at this size
SPEECH_CMD = [sys.executable, "-m", "tpf.tools.speech"]


class VideoError(RuntimeError):
    pass


@dataclass
class Watched:
    seconds: float
    frames: list[tuple[float, bytes]] = field(default_factory=list)    # (second, jpeg)
    speech: str = ""
    speech_note: str = ""       # why there is no transcript, when there is none


async def _run(*cmd: str, timeout: int = 180) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError as e:
        proc.kill()
        raise VideoError(f"{cmd[0]} took too long") from e
    return proc.returncode or 0, out, err


async def _transcribe(wav: str, language: str | None = None, timeout: int = 900) -> tuple[str, str]:
    """(words, why there are none). The recogniser runs as a separate process (see tpf.tools.speech): if it
    runs out of memory, only it dies, not the worker."""
    cmd = [*SPEECH_CMD, wav] + ([language] if language else [])
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return "", "speech recognition took too long"
    if proc.returncode == speech.NOT_INSTALLED:
        return "", "speech recognition is not installed on this worker"
    if proc.returncode != 0:
        log.warning("speech recognition exited with %s: %s", proc.returncode, err.decode("utf-8", "replace")[-500:])
        if proc.returncode < 0:
            return "", f"speech recognition was stopped by signal {-proc.returncode} (likely out of memory)"
        return "", f"speech recognition failed (exit {proc.returncode})"
    return out.decode("utf-8", "replace").strip(), ""


async def watch(path: Path, workdir: Path, language: str | None = None) -> Watched:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise VideoError("ffmpeg is not installed on this worker")
    code, out, err = await _run("ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path), timeout=60)
    if code != 0:
        raise VideoError("the file is not a video ffmpeg can read: " + err.decode("utf-8", "replace")[-200:])
    info = json.loads(out or b"{}")
    streams = info.get("streams", [])
    if not any(s.get("codec_type") == "video" for s in streams):
        raise VideoError("the file has no video track")
    seconds = min(float(info.get("format", {}).get("duration") or 0) or MAX_SECONDS, MAX_SECONDS)
    watched = Watched(seconds)

    step = max(seconds / MAX_FRAMES, 1.0)
    frames_dir = workdir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    code, _, err = await _run(
        "ffmpeg", "-v", "error", "-y", "-t", str(MAX_SECONDS), "-i", str(path),
        "-vf", f"fps=1/{step:.3f},scale='min(1280,iw)':-2", "-frames:v", str(MAX_FRAMES), "-q:v", "5",
        str(frames_dir / "f%03d.jpg"))
    if code != 0:
        raise VideoError("could not take frames: " + err.decode("utf-8", "replace")[-200:])
    for i, f in enumerate(sorted(frames_dir.glob("f*.jpg"))):
        watched.frames.append((round(i * step + step / 2, 1), f.read_bytes()))
    if not watched.frames:
        raise VideoError("the video has no frames")

    if not any(s.get("codec_type") == "audio" for s in streams):
        watched.speech_note = "the video has no sound"
        return watched
    wav = workdir / "speech.wav"
    code, _, _ = await _run("ffmpeg", "-v", "error", "-y", "-t", str(MAX_SECONDS), "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav))
    if code != 0 or not wav.exists():
        watched.speech_note = "the sound could not be read"
        return watched
    text, note = await _transcribe(str(wav), language)     # frames alone still tell a lot when this fails
    watched.speech = text[:12000]
    watched.speech_note = note or ("" if watched.speech else "nobody speaks in the video")
    return watched


def photo_type(data: bytes) -> str | None:
    """The media type of a JPEG, PNG or WebP photo, judged by its first bytes, not by the file name."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


async def look(path: Path, workdir: Path) -> Watched:
    """A photo as one JPEG frame, its longer side at most PHOTO_SIDE pixels."""
    if photo_type(path.read_bytes()[:16]) is None:
        raise VideoError("the file is not a JPEG, PNG or WebP photo")
    if not shutil.which("ffmpeg"):
        raise VideoError("ffmpeg is not installed on this worker")
    out = workdir / "photo.jpg"
    code, _, err = await _run(
        "ffmpeg", "-v", "error", "-y", "-i", str(path),
        "-vf", f"scale=w='min({PHOTO_SIDE},iw)':h='min({PHOTO_SIDE},ih)':force_original_aspect_ratio=decrease",
        "-frames:v", "1", "-q:v", "2", str(out), timeout=60)
    if code != 0 or not out.exists():
        raise VideoError("could not read the photo: " + err.decode("utf-8", "replace")[-200:])
    return Watched(0.0, frames=[(0.0, out.read_bytes())], speech_note="a photo has no sound")
