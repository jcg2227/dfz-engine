"""Spoken outro for DFZ videos (Kokoro, free, runs on the CPU).

Kokoro is installed the first time it's needed (the daily workflow doesn't have to change),
so a run without a pitch costs nothing extra.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import wave

import numpy as np

SR = 24000
_PIPE = None


def _ensure():
    try:
        import kokoro  # noqa: F401
        return
    except Exception:
        pass
    print("[voice] installing the free Kokoro voice (first use this run)")
    subprocess.run("sudo apt-get install -y -qq espeak-ng > /dev/null 2>&1 || true", shell=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "torch<2.10",
                    "--index-url", "https://download.pytorch.org/whl/cpu"], check=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "kokoro>=0.9", "soundfile"], check=True)


def _clean(text: str) -> str:
    t = re.sub(r"https?://(www\.)?", "", text)
    t = re.sub(r"disciplinefrequencyzone\.com/?", "discipline frequency zone dot com", t, flags=re.I)
    t = t.replace("DFZ", "D.F.Z.")
    t = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def speak(text: str, out_wav: str, voice: str = "am_michael", speed: float = 1.0) -> float:
    """Write the narration to out_wav (48 kHz stereo, about -16 LUFS). Returns its length in seconds."""
    global _PIPE
    _ensure()
    from kokoro import KPipeline
    if _PIPE is None:
        _PIPE = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M")
    chunks = []
    for r in _PIPE(_clean(text), voice=voice, speed=speed, split_pattern=r"\n+"):
        if r.audio is not None:
            chunks.append(r.audio.numpy() if hasattr(r.audio, "numpy") else np.asarray(r.audio))
    if not chunks:
        raise RuntimeError("the voice produced no audio")
    a = np.concatenate(chunks).astype(np.float32)
    raw = out_wav + ".raw.wav"
    with wave.open(raw, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(a, -1, 1) * 32767).astype(np.int16).tobytes())
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", raw, "-af", "loudnorm=I=-16:TP=-1.5:LRA=7",
                    "-ar", "48000", "-ac", "2", out_wav], check=True)
    os.remove(raw)
    return len(a) / SR
