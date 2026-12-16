"""Vertical 9:16 clip (Shorts / Reels) cut from a finished video.

Takes ~45 s from the high-energy middle of the mix (starting on a section change),
puts the 16:9 video in the middle over a blurred, darkened copy of itself, adds a
top line (the workout type) and a bottom line ("FULL MIX ON YOUTUBE"), fades the
audio in and out.
"""
from __future__ import annotations

import os
import subprocess


def pick_start(plan, length: float) -> float:
    secs = sorted(s.start for s in plan.sections)
    mid = plan.total * 0.45
    start = min(secs, key=lambda s: abs(s - mid)) if secs else mid
    return max(0.0, min(start, plan.total - length - 1))


def _esc(t: str) -> str:
    return t.replace("\\", "\\\\").replace(":", "\\:").replace("'", "’").replace("%", "\\%")


def make(video: str, plan, cfg: dict, out: str, root: str, length: float = 45.0) -> str:
    st = cfg["style"]
    font = os.path.join(root, st["font_display"])
    accent = st["accent"]
    start = pick_start(plan, length)
    top = _esc(cfg["themes"][plan.theme]["label"] + " MUSIC")
    bottom = _esc("FULL MIX ON YOUTUBE")
    brand = _esc(cfg["channel"]["name"].upper())
    vf = (
        "[0:v]split[a][b];"
        "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
        "boxblur=24:2,eq=brightness=-0.18:saturation=0.8[bg];"
        "[b]scale=1080:-2[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2,"
        f"drawtext=fontfile='{font}':text='{top}':fontsize=92:fontcolor=white:"
        "x=(w-text_w)/2:y=300:borderw=5:bordercolor=black,"
        f"drawtext=fontfile='{font}':text='{brand}':fontsize=44:fontcolor={accent}:"
        "x=(w-text_w)/2:y=420:borderw=3:bordercolor=black,"
        f"drawtext=fontfile='{font}':text='{bottom}':fontsize=64:fontcolor=white:"
        "x=(w-text_w)/2:y=h-420:borderw=4:bordercolor=black[v]"
    )
    af = f"afade=t=in:d=1.5,afade=t=out:st={length - 2:.2f}:d=2"
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-t", f"{length:.2f}", "-i", video,
        "-filter_complex", vf, "-map", "[v]", "-map", "0:a", "-af", af,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-r", "30",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out,
    ], check=True)
    return out
