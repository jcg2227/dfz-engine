"""Gym check for footage: DFZ clips must show gym / workout / fitness / exercise.

`check(path)` grabs 3 frames from the clip and asks Gemini (free) what it shows.
Returns True (gym/workout), False (anything else: animals, boats, landscapes,
random people...), or None when Gemini can't be reached (caller decides).
"""
from __future__ import annotations

import os
import subprocess
import tempfile

from .metadata import _gemini

# Words for the free tag pre-filter (Pixabay tags) before the picture check.
GYM_WORDS = {"gym", "workout", "fitness", "exercise", "training", "weightlifting", "weights", "barbell",
             "dumbbell", "kettlebell", "bodybuilding", "bodybuilder", "crossfit", "athlete", "sport",
             "sports", "running", "runner", "jogging", "sprint", "treadmill", "boxing", "boxer",
             "punching", "push-ups", "pushups", "pull-ups", "squat", "deadlift", "cardio", "hiit",
             "muscle", "muscles", "strength", "jump rope", "battle ropes", "rowing machine", "stretching"}
BANNED_WORDS = {"animal", "animals", "bird", "birds", "seagull", "gull", "cow", "cattle", "fish", "dog", "cat",
                "horse", "boat", "boats", "ship", "harbor", "harbour", "port", "sea", "ocean", "beach",
                "nature", "landscape", "forest", "tree", "trees", "flower", "flowers", "sunset", "sunrise",
                "city", "traffic", "food", "cooking", "farm", "village", "old man", "elderly", "child",
                "children", "baby", "wedding", "aquarium", "underwater", "insect", "wildlife", "zoo"}

PROMPT = """These are 3 frames from one stock video clip. The clip is for a gym / workout music channel.
Answer in JSON: {"gym": true or false, "what": "a few words saying what the clip shows"}
"gym" is true ONLY if the clip clearly shows gym, workout, fitness, exercise or sports training:
a person lifting weights, running/sprinting, boxing, doing push-ups/pull-ups/squats, gym equipment
in use, an athlete training. Everything else is false: animals, fish, boats, harbors, landscapes,
nature, cities, food, people just sitting/standing/walking, objects with no workout in them."""


def tags_ok(tags: str) -> bool:
    """Cheap first filter on Pixabay tags: needs a workout word, no off-topic word."""
    t = {x.strip().lower() for x in (tags or "").split(",")}
    words = t | {w for x in t for w in x.split()}
    return bool(words & GYM_WORDS) and not (words & BANNED_WORDS)


def frames(path: str) -> list[bytes]:
    try:
        dur = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                             "-of", "csv=p=0", path], timeout=60))
    except Exception:
        dur = 10.0
    out = []
    with tempfile.TemporaryDirectory() as d:
        for i, f in enumerate((0.2, 0.5, 0.8)):
            jpg = os.path.join(d, f"{i}.jpg")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{dur * f:.2f}", "-i", path,
                            "-frames:v", "1", "-vf", "scale=512:-2", "-q:v", "5", jpg], timeout=120)
            if os.path.exists(jpg):
                out.append(open(jpg, "rb").read())
    return out


def check(path: str, model: str = "gemini-flash-latest") -> tuple[bool | None, str]:
    imgs = frames(path)
    if not imgs:
        return None, "no frames"
    r = _gemini(PROMPT, model, images=imgs)
    if not isinstance(r, dict) or "gym" not in r:
        return None, "Gemini unavailable"
    return bool(r["gym"]), str(r.get("what", ""))[:80]
