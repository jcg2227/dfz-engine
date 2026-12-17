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

# DFZ MUSIC IS ONLY TECHNO, EDM OR PHONK. Every style below is one of those three; the
# caption sent to the music AI always starts with the locked genre tags, and any other
# genre word Gemini might write (pop, rock, rap, jazz, country, ballad...) is removed.
STYLES = [  # (theme, bpm range, locked genre tags, sound) - rotated so the library stays balanced
    ("lifting", (126, 140), "dark techno, industrial techno", "distorted rumbling kick, menacing industrial synths, aggressive and powerful"),
    ("lifting", (128, 145), "phonk, drift phonk", "cowbell melody, heavy distorted 808 bass, dark aggressive gym energy"),
    ("running", (150, 172), "techno, fast driving techno", "relentless four-on-the-floor kick, rolling bassline, hypnotic arps, high energy"),
    ("hiit", (140, 160), "hard techno, EDM", "pounding kick, acid bassline, intense build-ups and big drops"),
    ("lifting", (125, 132), "EDM, big room EDM", "huge festival kick, aggressive lead synth drops, powerful build-ups, gym anthem energy"),
    ("hiit", (130, 150), "phonk, gym phonk", "hard cowbell, punchy 808 kicks, dark distorted bass, aggressive workout energy"),
    ("focus", (110, 124), "minimal techno, dark techno", "deep hypnotic groove, steady pulse, no drops, focused and cinematic"),
]
ALLOWED = ("techno", "edm", "phonk")
BANNED_GENRES = re.compile(
    r"\b(pop|k-pop|rock|metal|punk|rap|hip[- ]?hop|r&b|rnb|soul|jazz|blues|country|folk|acoustic|"
    r"ballad|reggae|reggaeton|latin|classical|orchestral|piano ballad|gospel|lo-?fi|ambient|"
    r"singer[- ]songwriter|indie|funk|disco|afrobeats?|dancehall|trap|drill|r ?& ?b|"
    r"guitars?|banjo|violins?|saxophone|ukulele|harmonica|strings? section)\b", re.I)


def lock_genre(caption: str, genre: str, bpm: int) -> str:
    """Caption always starts with the DFZ genre; other genres are removed."""
    cleaned = BANNED_GENRES.sub("", caption or "")
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = re.sub(r"\s*,\s*(,\s*)+", ", ", cleaned).strip(" ,")
    return (f"{genre}, workout {genre.split(',')[0]}, {bpm} BPM, " + cleaned).strip(" ,")


PROMPT = """You write one new song for "Discipline Frequency Zone" (DFZ), a dark workout-music channel.
All DFZ songs have vocals: hard, motivational lyrics about discipline, pain, grind, pushing past limits
(past titles: "Mind Says Quit", "Beast Mode Never Breaks", "Burn the Floor", "Pulse Road", "Discipline").
Genre: {genre} ONLY (DFZ only makes techno, EDM or phonk - never pop, rock, rap, ballads or any
other genre). Sound: {sound}. Tempo: {bpm} BPM.
Recent titles (don't reuse or closely copy): {recent}

Return JSON: {{"title": "...", "caption": "...", "lyrics": "..."}}
- title: 1 to 4 powerful words, like a gym anthem. No numbers, no "DFZ", no quotes.
- caption: one line, 15-35 words, for an AI music generator: genre, instruments, vocal style
  (e.g. "deep aggressive male vocals, chant hooks"), energy, mood, "{bpm} BPM". The genre words must
  be only {genre}. It MUST say the beat is
  continuous and driving from start to finish with no breakdowns or silence. No artist names.
- lyrics: original English lyrics in this structure, each section on its own lines with these tags:
  [intro] (2 short lines), [verse] (4 lines), [chorus] (4 lines, the title in it), [verse] (4 lines),
  [chorus] (repeat), [bridge] (2-4 lines, chant-like), [chorus] (repeat), [outro] (2 lines).
  Short punchy lines (3-8 words). Gym, discipline, early mornings, no excuses, rise again.
  Nothing violent, sexual, hateful or profane. No real names or brands.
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

    theme, (lo, hi), genre, sound = STYLES[len(made) % len(STYLES)]
    bpm = rng.randint(lo, hi)
    recent = [m["title"] for m in made[-30:]]
    out = _gemini(PROMPT.format(sound=sound, genre=genre, bpm=bpm, recent=recent), cfg["gemini"]["model"]) or {}
    title = re.sub(r"[^A-Za-z' ]", "", out.get("title", "")).strip().title()[:40]
    if not title or title in recent:
        title = rng.choice(["Iron", "Steel", "Cold", "Silent", "Night", "Last", "Inner", "Hard"]) + " " + \
                rng.choice(["Oath", "Pressure", "Grind", "Resolve", "Engine", "Frequency", "Discipline", "March"])
    caption = out.get("caption") or f"{sound}, deep aggressive male vocals, workout anthem"
    caption = lock_genre(caption, genre, bpm)
    caption += ", continuous driving beat from start to finish, no breakdowns, no silence"
    assert any(g in caption.lower() for g in ALLOWED)
    lyrics = (out.get("lyrics") or "").strip()
    if lyrics.count("[") < 4:          # Gemini unavailable or bad lyrics: keep the song instrumental
        lyrics = "[Instrumental]"
    print(f"[song] {title} | {theme} | {bpm} BPM | {caption}")
    print("[song] lyrics:\n" + lyrics)

    req = {
        "lm_model": "acestep-5Hz-lm-1.7B-Q8_0.gguf",
        "synth_model": "acestep-v15-turbo-Q8_0.gguf",
        "caption": caption, "lyrics": lyrics,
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
        made.append({"title": title, "theme": theme, "genre": genre, "bpm": bpm, "caption": caption, "file_id": fid,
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
