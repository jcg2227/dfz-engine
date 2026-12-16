"""Weekly song bot: one new original DFZ track, made for free on GitHub.

Gemini (free) picks a style, tempo and title that fit the channel and differ from
recent songs; ACE-Step (open-source, MIT license, runs on the CPU) makes the audio;
the MP3 goes into "DFZ Library/music/AI songs" on Drive, where the engine picks it
up like any other song.

Usage (inside the GitHub workflow, after ACE-Step is built in ./ace):
    python -m dfz.songmaker --ace ace
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import subprocess
import time

import yaml

from .metadata import _gemini

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

STYLES = [  # (theme, bpm range, sound) – rotated so the library stays balanced
    ("lifting", (126, 140), "dark heavy techno, distorted rumbling kick, menacing industrial synths, aggressive and powerful"),
    ("lifting", (128, 145), "drift phonk, cowbell melody, heavy 808 bass, dark aggressive gym energy"),
    ("running", (150, 172), "fast driving techno, relentless four-on-the-floor kick, rolling bassline, hypnotic arps, high energy"),
    ("hiit", (140, 160), "hard techno, pounding kick, acid bassline, intense build-ups and drops"),
    ("focus", (110, 124), "dark minimal techno, deep hypnotic groove, steady pulse, no drops, focused and cinematic"),
]

PROMPT = """You name and describe one new instrumental track for "Discipline Frequency Zone" (DFZ),
a dark workout-music channel. Sound: {sound}. Tempo: {bpm} BPM.
Recent titles (don't reuse or closely copy): {recent}

Return JSON: {{"title": "...", "caption": "..."}}
- title: 1 to 3 powerful words, like a gym anthem (e.g. "Iron Oath", "No Retreat", "Cold Discipline").
  No numbers, no "DFZ", no quotes.
- caption: one line, 15-35 words, describing the music for an AI music generator: genre, instruments,
  energy, mood, tempo "{bpm} BPM", "instrumental". It MUST say the beat is continuous and driving
  from start to finish, with no breaks, no breakdowns, no silence. No artist names.
"""


def check_song(mp3: str, seconds: int) -> str | None:
    """Reject songs that are too short, too quiet, or where the beat drops out."""
    dur = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                         "-of", "csv=p=0", mp3]))
    if dur < seconds * 0.8:
        return f"too short ({dur:.0f}s)"
    vol = subprocess.run(["ffmpeg", "-i", mp3, "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    mean = float(re.search(r"mean_volume: (-?[\d.]+)", vol).group(1))
    if mean < -40:
        return f"too quiet ({mean} dB)"
    # Gaps: the low end (kick + bass) going quiet for over a second, away from intro/outro
    sil = subprocess.run(["ffmpeg", "-i", mp3, "-af", "lowpass=f=150,silencedetect=noise=-38dB:d=1.0",
                          "-f", "null", "-"], capture_output=True, text=True).stderr
    for start in re.findall(r"silence_start: ([\d.]+)", sil):
        if 8 < float(start) < dur - 10:
            return f"beat drops out at {float(start):.0f}s"
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ace", default="ace")
    ap.add_argument("--seconds", type=int, default=180)
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()
    cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml")))
    rng = random.Random()

    drive = eng_id = None
    state = {}
    if not args.no_upload:
        from .google_io import Drive
        drive = Drive()
        lib_id = drive.find_folder(cfg["drive"]["library_folder"])
        eng_id = drive.ensure_folder(cfg["drive"]["engine_folder"], lib_id)
        state = drive.read_json(eng_id, "songs.json", {"made": []})
    made = state.setdefault("made", [])

    theme, (lo, hi), sound = STYLES[len(made) % len(STYLES)]
    bpm = rng.randint(lo, hi)
    recent = [m["title"] for m in made[-30:]]
    out = _gemini(PROMPT.format(sound=sound, bpm=bpm, recent=recent), cfg["gemini"]["model"]) or {}
    title = re.sub(r"[^A-Za-z' ]", "", out.get("title", "")).strip().title()[:40]
    if not title or title in recent:
        title = rng.choice(["Iron", "Steel", "Cold", "Silent", "Night", "Last", "Inner", "Hard"]) + " " + \
                rng.choice(["Oath", "Pressure", "Grind", "Resolve", "Engine", "Frequency", "Discipline", "March"])
    caption = out.get("caption") or f"{sound}, {bpm} BPM, instrumental, workout music"
    caption += ", continuous driving beat from start to finish, no breakdowns, no silence"
    print(f"[song] {title} | {theme} | {bpm} BPM | {caption}")

    req = {
        "lm_model": "acestep-5Hz-lm-1.7B-Q8_0.gguf",
        "synth_model": "acestep-v15-turbo-Q8_0.gguf",
        "caption": caption, "lyrics": "[Instrumental]",
        "duration": args.seconds, "inference_steps": 8, "guidance_scale": 1.0, "shift": 3.0,
        "output_format": "mp3",
    }
    os.makedirs("/tmp/song", exist_ok=True)
    mp3 = None
    for attempt in (1, 2):
        req["seed"] = rng.randrange(2**31)
        json.dump(req, open("/tmp/song/req.json", "w"))
        t0 = time.time()
        subprocess.run([f"{args.ace}/build/ace-lm", "--models", f"{args.ace}/models", "--request", "/tmp/song/req.json"], check=True)
        subprocess.run([f"{args.ace}/build/ace-synth", "--models", f"{args.ace}/models", "--request", "/tmp/song/req0.json"], check=True)
        cand = "/tmp/song/req00.mp3"
        print(f"[song] attempt {attempt} made in {(time.time() - t0) / 60:.0f} min")
        problem = check_song(cand, args.seconds)
        if not problem:
            mp3 = cand
            break
        print(f"[song] rejected: {problem}")
    if not mp3:
        raise RuntimeError(f"both attempts failed the quality check ({problem})")

    final = f"/tmp/song/{title}.mp3"
    os.replace(mp3, final)
    if drive:
        music = drive.find_folder("music", lib_id)
        folder = drive.ensure_folder("AI songs", music)
        fid = drive.upload_file(final, folder, mimetype="audio/mpeg")
        made.append({"title": title, "theme": theme, "bpm": bpm, "caption": caption, "file_id": fid,
                     "date": time.strftime("%Y-%m-%d")})
        drive.write_json(eng_id, "songs.json", state)
        print(f"[song] saved to Drive: DFZ Library/music/AI songs/{title}.mp3")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback
        err = traceback.format_exc()
        print(err)
        try:
            cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml")))
            from .google_io import send_email
            send_email(cfg["notify"]["email"], "DFZ song bot: this week's song FAILED",
                       f"<p>No new song this week. It will try again next week.</p><pre>{err[-2500:]}</pre>")
        except Exception:
            pass
        raise
