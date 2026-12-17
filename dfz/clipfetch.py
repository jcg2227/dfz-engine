"""Monthly clip bot: fresh free workout footage (Pixabay, or Pexels) into the DFZ library.

- searches for GYM / WORKOUT / FITNESS footage only: Pixabay "sports" category, the clip's tags
  must contain a workout word and no off-topic word, then Gemini looks at 3 frames and must
  confirm it shows a workout (no animals, boats, landscapes, random people...)
- first, re-checks the clips already in Stock and moves any non-gym ones out
  (to DFZ Library/_engine/rejected clips) so they are never used
- keeps landscape, HD (1280+ wide), 5-30 s clips
- skips anything already in the library: by Pexels video ID (in file names) and by a
  picture fingerprint, so renamed copies of the same clip are caught too
- saves to "DFZ Library/clips/Stock"; past `max_in_folder`, the oldest bot clips go
Needs the PIXABAY_API_KEY (or PEXELS_API_KEY) GitHub secret; without one, it does nothing.
"""
from __future__ import annotations

import os
import random
import re
import subprocess
import tempfile
import time

import numpy as np
import requests
import yaml

from . import clipcheck

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VIDEO = (".mp4", ".mov", ".m4v", ".webm")

API = "https://api.pexels.com/videos/search"
PIXABAY = "https://pixabay.com/api/videos/"


def fingerprint(path: str) -> int | None:
    """64-bit difference hash of a frame 1 s in (grayscale 9x8)."""
    try:
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", "1", "-i", path, "-frames:v", "1",
                              "-vf", "scale=9:8,format=gray", "-f", "rawvideo", "-"],
                             capture_output=True, check=True, timeout=120).stdout
        px = np.frombuffer(raw, dtype=np.uint8)[:72].reshape(8, 9).astype(int)
    except Exception:
        return None
    bits = (px[:, 1:] > px[:, :-1]).flatten()
    return int("".join("1" if b else "0" for b in bits), 2)


def similar(a: int, b: int) -> bool:
    return bin(a ^ b).count("1") <= 8


def main():
    key = os.environ.get("PEXELS_API_KEY")
    pkey = os.environ.get("PIXABAY_API_KEY")
    if not key and not pkey:
        print("[clips] no PIXABAY_API_KEY / PEXELS_API_KEY secret yet - nothing to do")
        return
    cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml")))
    bc = cfg["clips_bot"]
    from .google_io import Drive
    drive = Drive()
    lib_id = drive.find_folder(cfg["drive"]["library_folder"])
    eng_id = drive.ensure_folder(cfg["drive"]["engine_folder"], lib_id)
    clips_id = drive.find_folder("clips", lib_id)
    pex_id = drive.ensure_folder("Stock", clips_id)
    st = drive.read_json(eng_id, "pexels.json", {"ids": [], "hashes": {}, "added": []})
    work = tempfile.mkdtemp(prefix="clips_")

    # 1) know the library: IDs from file names + a fingerprint of every clip (once per clip)
    lib = [f for f in drive.list_tree(clips_id) if f["name"].lower().endswith(VIDEO)]
    ids = set(st["ids"])
    for f in lib:
        ids |= {int(x) for x in re.findall(r"(\d{6,9})", f["name"])}
        if f["id"] not in st["hashes"]:
            p = drive.download(f["id"], os.path.join(work, "lib.mp4"))
            h = fingerprint(p)
            st["hashes"][f["id"]] = format(h, "x") if h is not None else ""
            os.remove(p)
            if len(st["hashes"]) % 50 == 0:    # keep progress if the run is cut short
                drive.write_json(eng_id, "pexels.json", st)
    hashes = [int(h, 16) for h in st["hashes"].values() if h]
    print(f"[clips] library: {len(lib)} clips, {len(ids)} known Pexels IDs")
    drive.write_json(eng_id, "pexels.json", st | {"ids": sorted(ids)})

    # 1b) re-check the bot's Stock clips once: anything that isn't gym/workout is moved out
    checked = st.setdefault("gym_checked", {})
    rej_id = None
    for f in drive.list_tree(pex_id):
        if not f["name"].lower().endswith(VIDEO) or f["id"] in checked:
            continue
        p = drive.download(f["id"], os.path.join(work, "chk.mp4"))
        ok, what = clipcheck.check(p, cfg["gemini"]["model"])
        os.remove(p)
        if ok is None:
            print("[clips] Gemini unavailable: the rest are re-checked next run")
            break                            # Gemini busy / daily limit: try again next time
        checked[f["id"]] = ok
        if not ok:
            rej_id = rej_id or drive.ensure_folder("rejected clips", eng_id)
            drive.move(f["id"], rej_id)
            if f["id"] in st["added"]:
                st["added"].remove(f["id"])
            print(f"[clips] moved out non-gym clip {f['name']}: {what}")
        if len(checked) % 10 == 0:           # keep progress if the run is cut short
            drive.write_json(eng_id, "pexels.json", st)
        time.sleep(4)                        # stay inside Gemini's free per-minute limit
    drive.write_json(eng_id, "pexels.json", st)

    # 2) fetch new clips (Pixabay; Pexels too if a key exists)
    rng = random.Random()
    searches = list(bc["searches"])
    rng.shuffle(searches)
    pb_ids = set(st.setdefault("pixabay_ids", []))
    added = 0

    def candidates(q):
        """Yield (source, id, user, duration, mp4_url) for one search."""
        if pkey:
            r = requests.get(PIXABAY, timeout=60, params={
                "key": pkey, "q": q, "video_type": "film", "safesearch": "true", "category": "sports",
                "per_page": 50, "page": rng.randint(1, 3)})
            if r.status_code == 200:
                for v in r.json().get("hits", []):
                    f = v["videos"].get("medium") or {}
                    if f.get("url") and (f.get("width") or 0) >= 1280 and clipcheck.tags_ok(v.get("tags", "")):
                        yield "pixabay", v["id"], v.get("user", "pixabay"), v.get("duration", 0), f["url"]
            else:
                print(f"[clips] Pixabay search '{q}' failed: {r.status_code}")
        if key:
            r = requests.get(API, headers={"Authorization": key}, timeout=60, params={
                "query": q, "orientation": "landscape", "size": "medium", "per_page": 40,
                "page": rng.randint(1, 3)})
            if r.status_code == 200:
                for v in r.json().get("videos", []):
                    files = [f for f in v.get("video_files", []) if f.get("file_type") == "video/mp4"
                             and 1280 <= (f.get("width") or 0) <= 1920]
                    if files:
                        best = max(files, key=lambda f: f["width"])
                        yield "pexels", v["id"], (v.get("user") or {}).get("name", "pexels"), v.get("duration", 0), best["link"]

    gemini_down = False
    for q in searches:
        if added >= bc["per_month"] or gemini_down:
            break
        for src, vid, user, dur, url in candidates(q):
            if added >= bc["per_month"]:
                break
            seen = pb_ids if src == "pixabay" else ids
            if vid in seen or not (bc["min_seconds"] <= dur <= bc["max_seconds"]):
                continue
            p = os.path.join(work, f"{src}-{vid}.mp4")
            with requests.get(url, stream=True, timeout=300) as d:
                d.raise_for_status()
                with open(p, "wb") as out:
                    for chunk in d.iter_content(1 << 20):
                        out.write(chunk)
            seen.add(vid)
            h = fingerprint(p)
            if h is None or any(similar(h, x) for x in hashes):
                os.remove(p)
                continue
            ok, what = clipcheck.check(p, cfg["gemini"]["model"])
            if ok is None:                   # can't verify today: stop, try again next month
                os.remove(p)
                print("[clips] Gemini unavailable: no more new clips this run")
                gemini_down = True
                break
            if not ok:                       # not clearly a workout: skip it
                print(f"[clips] skipped '{q}' clip {vid}: {what or 'not a workout'}")
                os.remove(p)
                continue
            who = re.sub(r"[^a-z0-9]+", "-", str(user).lower()).strip("-") or src
            name = os.path.join(work, f"{src}-{who}-{vid}.mp4")
            os.replace(p, name)
            fid = drive.upload_file(name, pex_id)
            os.remove(name)
            hashes.append(h)
            st["hashes"][fid] = format(h, "x")
            st["added"].append(fid)
            added += 1
            print(f"[clips] + {os.path.basename(name)} ({dur}s, '{q}')")
        time.sleep(1)   # gentle on the free APIs

    # 3) keep the bot folder from growing forever
    while len(st["added"]) > bc["max_in_folder"]:
        old = st["added"].pop(0)
        try:
            drive.delete(old)
        except Exception:
            pass
        st["hashes"].pop(old, None)
    st["ids"] = sorted(ids)
    st["pixabay_ids"] = sorted(pb_ids)
    drive.write_json(eng_id, "pexels.json", st)
    print(f"[clips] added {added} new clips")


if __name__ == "__main__":
    main()
