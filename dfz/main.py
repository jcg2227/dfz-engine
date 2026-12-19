"""DFZ Engine — weekly batch.

Cloud (normal):   python -m dfz.main
Local test:       python -m dfz.main --local /path/to/library --dry-run --count 1

A run: read library -> analyze new tracks -> for each video: plan, download,
render, write title/description, make thumbnail -> upload to YouTube as
PRIVATE with a scheduled publish time -> log -> delete local files -> email.

Review: every video sits private until its publish time (review_hours or
more). To reject one, delete it in YouTube Studio before then. Doing
nothing means it goes live on schedule.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import random
import shutil
import subprocess
import tempfile
import time
from zoneinfo import ZoneInfo

import yaml

from . import metadata, shorts, social, thumbnail
from .music import TrackInfo, analyze, clean_title
from .planner import Clip, make_plan
from .render import render

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUDIO = (".wav", ".mp3", ".m4a", ".flac", ".aac")
VIDEO = (".mp4", ".mov", ".m4v", ".webm")
IMAGE = (".jpg", ".jpeg", ".png", ".webp")
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def publish_slots(cfg: dict, count: int, taken: list[str]) -> list[tuple[dt.datetime, int]]:
    """Next free (publish time, minutes) slots, one per configured publish day."""
    s = cfg["schedule"]
    tz = ZoneInfo(s["timezone"])
    hh, mm = map(int, s["publish_time"].split(":"))
    earliest = dt.datetime.now(tz) + dt.timedelta(hours=s["review_hours"])
    taken_days = set()                       # one video per day: a day counts as taken whatever its time
    for iso in taken:                        # (so moving publish_time never doubles up a day)
        try:
            taken_days.add(dt.datetime.fromisoformat(iso).astimezone(tz).date())
        except Exception:
            pass
    slots, day = [], earliest.date()
    while len(slots) < count:
        name = DAYS[day.weekday()]
        if name in s["publish_days"]:
            t = dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
            if t >= earliest and t.date() not in taken_days:
                slots.append((t, int(s["publish_days"][name])))
        day += dt.timedelta(days=1)
    return slots


def forget_deleted(yt, state: dict):
    """Videos you deleted on YouTube no longer count: their publish slot opens up again,
    their clips / songs / thumbnails don't count as used, and their queued Reels are dropped."""
    hist = state.get("history", [])
    ids = [h["video_id"] for h in hist if h.get("video_id") and not h.get("deleted")]
    if not ids:
        return
    try:
        alive = set(yt.views(ids))
    except Exception as e:
        print(f"[history] could not check for deleted videos: {e}")
        return
    # A video counts as deleted only when it is missing in two checks in a row (two different
    # runs), so one bad answer from YouTube can never free a slot that is really taken.
    gone = []
    for h in hist:
        if h.get("video_id") not in set(ids):
            continue
        if h["video_id"] in alive:
            h.pop("missing", None)
        elif h.get("missing"):
            h["deleted"] = True
            gone.append(h)
        else:
            h["missing"] = 1
    if gone:
        titles = {h.get("title") for h in gone}
        vids = {h["video_id"] for h in gone}
        state["social_queue"] = [i for i in state.get("social_queue", [])
                                 if not (i.get("video_id") in vids or (not i.get("video_id") and i.get("title") in titles))]
        print(f"[history] {len(gone)} video(s) were deleted on YouTube: their slots and library uses are freed")


def is_own(f: dict, bot_folder: str) -> bool:
    """Jimmy's own files vs. the ones the bots added (Stock clips, AI songs)."""
    if "local" in f:
        return os.path.basename(os.path.dirname(f["local"])).lower() != bot_folder
    return f.get("folder", "").lower() != bot_folder


def probe_duration(p: str) -> float:
    return float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", p]))


class LocalLibrary:
    """A library folder on disk (for testing): clips/, music/, thumbnails/."""

    def __init__(self, path: str):
        self.path = path
        self.state_path = os.path.join(path, "_engine", "state.json")

    def files(self, sub, exts):
        return sorted(p for p in glob.glob(os.path.join(self.path, sub, "**", "*"), recursive=True)
                      if p.lower().endswith(exts))

    def load_state(self):
        return json.load(open(self.state_path)) if os.path.exists(self.state_path) else {"tracks": {}, "history": []}

    def save_state(self, st):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        json.dump(st, open(self.state_path, "w"), indent=1)


def check_youtube_channel(yt, cfg):
    """Refuse to upload anywhere but this channel (e.g. never to BookingGecko)."""
    try:
        title = yt.channel()["snippet"]["title"]
    except Exception as e:
        if "invalid_grant" in str(e):
            raise RuntimeError("YouTube login invalid_grant (DFZ_YT_REFRESH_TOKEN)") from e
        raise
    want = cfg["channel"]["name"]
    if title.strip().lower() != want.strip().lower():
        raise RuntimeError(f"YouTube login points at the channel '{title}', not '{want}'. "
                           "Redo the YouTube sign-in and pick the right channel.")
    print(f"[login] YouTube OK: {title}")
    return title


def check_logins(cfg):
    from .google_io import Drive, YouTube
    try:
        lib = Drive().find_folder(cfg["drive"]["library_folder"])
    except Exception as e:
        raise RuntimeError(f"Drive login failed invalid_grant (DFZ_DRIVE_REFRESH_TOKEN): {e}") from e
    if not lib:
        raise RuntimeError(f"Drive login works but the folder '{cfg['drive']['library_folder']}' was not found")
    print(f"[login] Drive OK: found {cfg['drive']['library_folder']}")
    check_youtube_channel(YouTube(), cfg)
    from .social import Meta
    import requests
    mt = Meta(cfg)
    if mt.token:
        me = requests.get(f"https://graph.facebook.com/{mt.v}/me", timeout=60,
                          params={"fields": "id,name", "access_token": mt.token}).json()
        if me.get("id") != mt.page:
            raise RuntimeError(f"META_PAGE_TOKEN is not the DFZ Page token: {me.get('error', me)}")
        ig = requests.get(f"https://graph.facebook.com/{mt.v}/{mt.ig}", timeout=60,
                          params={"fields": "username", "access_token": mt.token}).json()
        if "username" not in ig:
            raise RuntimeError(f"META_PAGE_TOKEN can't reach Instagram: {ig.get('error', ig)}")
        print(f"[login] Facebook OK: {me['name']} | Instagram OK: @{ig['username']}")
    else:
        print("[login] Facebook/Instagram: no META_PAGE_TOKEN secret yet")
    print("[login] all logins OK")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--local", help="local library folder instead of Google Drive")
    ap.add_argument("--dry-run", action="store_true", help="render only, no YouTube upload")
    ap.add_argument("--count", type=int)
    ap.add_argument("--theme")
    ap.add_argument("--minutes", type=int)
    ap.add_argument("--max-seconds", type=float, help="cap length (for quick tests)")
    ap.add_argument("--out", default="out")
    ap.add_argument("--threads", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--check", action="store_true", help="only test the Google logins, then stop")
    ap.add_argument("--comments-preview", action="store_true", help="show the replies it would post, post nothing")
    ap.add_argument("--review-hours", type=float, help="override the review window (e.g. 2 to fill tomorrow's slot)")
    ap.add_argument("--publish-at", help="one-off extra video today at HH:MM New York time (doesn't touch the schedule)")
    args = ap.parse_args()

    cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml")))
    if args.review_hours is not None:
        cfg["schedule"]["review_hours"] = args.review_hours
    if args.check:
        check_logins(cfg)
        return
    if args.comments_preview:
        from .google_io import YouTube
        from . import comments
        yt = YouTube()
        check_youtube_channel(yt, cfg)
        comments.run(yt, cfg, {}, dry_run=True)
        return
    sch = cfg["schedule"]
    # Default: make videos only for empty publish slots in the next few days,
    # at most `max_per_run` per run (keeps each GitHub run well under its time limit).
    count = args.count or sch.get("max_per_run", 1)
    work = tempfile.mkdtemp(prefix="dfz_")
    os.makedirs(args.out, exist_ok=True)
    rng = random.Random()

    # ---------------- library + state
    drive = yt = None
    if args.local:
        lib = LocalLibrary(args.local)
        state = lib.load_state()
        track_files = [{"id": p, "name": os.path.basename(p), "local": p} for p in lib.files("music", AUDIO)]
        clip_files = [{"id": p, "name": os.path.basename(p), "local": p} for p in lib.files("clips", VIDEO)]
        thumb_files = [{"id": p, "name": os.path.basename(p), "local": p} for p in lib.files("thumbnails", IMAGE)]
    else:
        from .google_io import Drive
        drive = Drive()
        lib_id = drive.find_folder(cfg["drive"]["library_folder"])
        eng_id = drive.ensure_folder(cfg["drive"]["engine_folder"], lib_id)
        state = drive.read_json(eng_id, "state.json", {"tracks": {}, "history": []})
        sub = {name: drive.find_folder(name, lib_id) for name in ("clips", "music", "thumbnails")}
        track_files = [f for f in drive.list_tree(sub["music"]) if f["name"].lower().endswith(AUDIO)]
        clip_files = [f for f in drive.list_tree(sub["clips"]) if f["name"].lower().endswith(VIDEO)]
        thumb_files = [f for f in drive.list_tree(sub["thumbnails"]) if f["name"].lower().endswith(IMAGE)] if sub["thumbnails"] else []

    def fetch(f, folder):
        if "local" in f:
            return f["local"]
        os.makedirs(os.path.join(work, folder), exist_ok=True)
        ext = os.path.splitext(f["name"])[1]
        return drive.download(f["id"], os.path.join(work, folder, f["id"] + ext))

    # ---------------- check the YouTube login first (fail fast, before the long work)
    example_titles = []
    if not args.dry_run:
        from .google_io import YouTube
        yt = YouTube()
        check_youtube_channel(yt, cfg)
        forget_deleted(yt, state)
        try:
            example_titles = yt.top_titles()
        except Exception as e:
            if "invalid_grant" in str(e):
                raise RuntimeError("YouTube login invalid_grant (DFZ_YT_REFRESH_TOKEN)") from e
            print(f"[youtube] could not read top titles: {e}")
        # Daily comment replies (never allowed to stop the video work)
        try:
            from . import comments
            cres = comments.run(yt, cfg, state)
            if drive:
                drive.write_json(eng_id, "state.json", state)
            note = comments.email_html(cres)
            if note and drive and cfg["notify"].get("email"):
                from .google_io import send_email
                send_email(cfg["notify"]["email"], f"DFZ: {len(cres['flagged'])} comments need you", note)
        except Exception as e:
            print(f"[comments] skipped today: {e}")
        # Facebook + Instagram Reels for videos that are public now
        if drive:
            try:
                probs = social.run(cfg, state, drive, eng_id)
                drive.write_json(eng_id, "state.json", state)
                if probs and cfg["notify"].get("email"):
                    from .google_io import send_email
                    send_email(cfg["notify"]["email"], "DFZ: a Reel could not be posted",
                               "<p>These Reels failed 6 times and were dropped:</p><ul>"
                               + "".join(f"<li>{p}</li>" for p in probs) + "</ul>")
            except Exception as e:
                print(f"[social] skipped this run: {e}")

    # ---------------- analyze any new tracks (once per track, cached in state)
    tracks: list[TrackInfo] = []
    for f in track_files:
        info = state["tracks"].get(f["id"])
        if not info:
            p = fetch(f, "music")
            ti = analyze(p)
            ti.title = clean_title(f["name"])
            info = ti.__dict__ | {"path": None}
            state["tracks"][f["id"]] = info
            if "local" not in f:
                os.remove(p)  # free disk; re-downloaded only if used
            print(f"[music] analyzed {ti.title}: {ti.bpm} BPM, energy {ti.energy}")
            newly = state.setdefault("_new", 0) + 1; state["_new"] = newly
            if drive and newly % 15 == 0:
                drive.write_json(eng_id, "state.json", {k: v for k, v in state.items() if k != "_new"})
        tracks.append(TrackInfo(**(info | {"path": f["id"]})))
    if state.pop("_new", 0) and drive:
        drive.write_json(eng_id, "state.json", state)
    if not tracks or not clip_files:
        raise RuntimeError(f"Library looks empty: {len(tracks)} tracks, {len(clip_files)} clips found. "
                           "Check the DFZ Library/music and DFZ Library/clips folders.")
    by_id = {f["id"]: f for f in track_files}
    good_ai = []
    if drive:   # AI songs made under the techno / EDM / phonk rule (they carry a "genre")
        songs = drive.read_json(eng_id, "songs.json", {"made": []})
        good_ai = [m["file_id"] for m in songs.get("made", []) if m.get("genre") and m.get("file_id")]
    cfg.setdefault("library_rules", {})["_good_ai_ids"] = good_ai


    hist_all = state["history"]
    hist = [h for h in hist_all if not h.get("deleted")]   # deleted videos don't count
    # Learning: record 7-day views for videos old enough, to steer future titles.
    if yt:
        due = [h for h in hist if h.get("video_id") and h.get("views_7d") is None and h.get("publish_at")
               and dt.datetime.fromisoformat(h["publish_at"]) <
               dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=cfg["seo"]["learn_after_days"])]
        if due:
            try:
                v = yt.views([h["video_id"] for h in due])
                for h in due:
                    h["views_7d"] = v.get(h["video_id"], 0)
                print(f"[learn] recorded views for {len(due)} videos")
            except Exception as e:
                print(f"[learn] skipped: {e}")
    slots = publish_slots(cfg, count, [h.get("publish_at", "") for h in hist])
    if args.publish_at:                      # one-off extra video, outside the normal schedule
        hh, mm = map(int, args.publish_at.split(":"))
        t = dt.datetime.now(ZoneInfo(sch["timezone"])).replace(hour=hh, minute=mm, second=0, microsecond=0)
        slots, count = [(t, args.minutes or 25)], 1
    if not args.count and not args.dry_run and not args.publish_at:
        # Space the work out: at most one new video per day (New York time).
        # The later daily tries only act if the earlier one failed.
        today = dt.datetime.now(ZoneInfo(sch["timezone"])).date()
        def made_day(h):
            try:
                made = dt.datetime.strptime(h["made"], "%Y%m%d_%H%M%S").replace(tzinfo=dt.timezone.utc)
                return made.astimezone(ZoneInfo(sch["timezone"])).date()
            except Exception:
                return None
        if any(h.get("video_id") and made_day(h) == today for h in hist):
            print("[schedule] a video was already made today — the next one waits for tomorrow")
            if not args.local:
                drive.write_json(eng_id, "state.json", state)
            return
        horizon = dt.datetime.now(ZoneInfo(sch["timezone"])) + dt.timedelta(days=sch.get("fill_ahead_days", 4))
        slots = [s for s in slots if s[0] <= horizon]
        if not slots:
            print("[schedule] every publish slot in the next days is already filled — nothing to do")
            if not args.local:
                drive.write_json(eng_id, "state.json", state)
            return
        count = len(slots)
    made = []
    for n in range(count):
        theme = args.theme or sch["theme_rotation"][len(hist) % len(sch["theme_rotation"])]
        when, slot_minutes = slots[n]
        minutes = args.minutes or slot_minutes
        seed = rng.randrange(10**9)
        # How long ago (in videos) each song / clip was last used. Never used = very old.
        def last_used(key):
            age = {}
            for i, h in enumerate(reversed(hist)):
                for x in h.get(key, []):
                    age.setdefault(x, i)
            return age
        track_age, clip_age = last_used("tracks"), last_used("clips")
        recent_tracks = {t for t, a in track_age.items() if a < cfg["rotation"]["track_cooldown_videos"]}

        rules = cfg.get("library_rules", {})
        max_uses = int(rules.get("max_uses", 3))
        def uses_of(key):
            n = {}
            for h in hist:
                for x in set(h.get(key, [])):
                    n[x] = n.get(x, 0) + 1
            return n
        clip_uses, track_uses = uses_of("clips"), uses_of("tracks")

        # ---- CLIPS: Jimmy's own clips first, each at most `max_uses` videos. Bot "Stock" clips
        # only top up once the own clips are used up. Every clip must be gym/workout footage
        # (checked once by Gemini and remembered); off-topic clips are never used.
        gym = state.setdefault("clip_gym", {})
        stock_name = rules.get("bot_clips_folder", "stock").lower()
        def rank(fs):
            return sorted(fs, key=lambda f: (clip_uses.get(f["id"], 0), -clip_age.get(f["id"], 10**6), rng.random()))
        own = [f for f in clip_files if is_own(f, stock_name) and gym.get(f["id"]) is not False]
        bot = [f for f in clip_files if not is_own(f, stock_name) and gym.get(f["id"]) is not False]
        own_fresh = rank([f for f in own if clip_uses.get(f["id"], 0) < max_uses])
        bot_fresh = rank([f for f in bot if clip_uses.get(f["id"], 0) < max_uses])
        want, min_own = int(rules.get("clips_per_video", 60)), int(rules.get("min_clips_per_video", 25))
        order = own_fresh if len(own_fresh) >= min_own else own_fresh + bot_fresh
        if len(order) < min_own:          # everything used 3x already: least-used first
            order += rank([f for f in own + bot if f not in order])
        clips, id_by_path, checks, rejected = [], {}, 0, []
        rej_folder = None
        for f in order:
            if len(clips) >= want:
                break
            p = fetch(f, "clips")
            if f["id"] not in gym and not args.local and checks < int(rules.get("gym_checks_per_run", 60)):
                from . import clipcheck
                ok, what = clipcheck.check(p, cfg["gemini"]["model"])
                checks += 1
                time.sleep(6)             # stay inside Gemini's free per-minute limit
                if ok is None:            # Gemini busy / daily limit: stop checking for this run
                    checks = 10**6
                    print("[clips] Gemini unavailable: remaining new clips will be checked next run")
                if ok is not None:
                    gym[f["id"]] = ok
                if ok is False:
                    rejected.append(f"{f['name']} ({what})")
                    if not is_own(f, stock_name) and drive:   # bot clip: move it out of the library
                        try:
                            rej_folder = rej_folder or drive.ensure_folder("rejected clips", eng_id)
                            drive.move(f["id"], rej_folder)
                        except Exception as e:
                            print(f"[clips] could not move {f['name']}: {e}")
                    continue
            if not is_own(f, stock_name) and gym.get(f["id"]) is not True and not args.local:
                continue                  # bot clips are used only once confirmed as gym footage
            id_by_path[p] = f["id"]
            d = (int(f.get("videoMediaMetadata", {}).get("durationMillis", 0)) / 1000) or probe_duration(p)
            clips.append(Clip(p, d, f["name"]))
        n_own = sum(1 for p in id_by_path.values() if is_own(next(x for x in clip_files if x["id"] == p), stock_name))
        print(f"[clips] {len(clips)} clips for this video: {n_own} yours, {len(clips) - n_own} bot stock"
              + (f"; skipped as not gym/workout: {rejected}" if rejected else ""))
        if drive and checks:
            drive.write_json(eng_id, "state.json", state)
        if not clips:
            raise RuntimeError("No gym/workout clips available - add clips to DFZ Library/clips")

        # ---- MUSIC: Jimmy's own songs first (each at most `max_uses` videos); the bot's AI songs
        # only when the own songs run short. Old AI songs from before the techno/EDM/phonk rule
        # are never used.
        ai_name = rules.get("bot_music_folder", "ai songs").lower()
        good_ai = set(rules.get("_good_ai_ids", []))
        def track_file(t):
            return by_id[t.path]
        own_t = [t for t in tracks if is_own(track_file(t), ai_name)]
        ai_t = [t for t in tracks if not is_own(track_file(t), ai_name) and t.path in good_ai]
        need = minutes * 60 * 1.3
        def total(ts):
            return sum(t.duration for t in ts)
        own_fresh_t = [t for t in own_t if track_uses.get(t.title, 0) < max_uses]
        ai_fresh_t = [t for t in ai_t if track_uses.get(t.title, 0) < max_uses]
        age = dict(track_age)
        if total(own_fresh_t) >= need:
            use_tracks = own_fresh_t
        elif total(own_fresh_t + ai_fresh_t) >= need:
            use_tracks = own_fresh_t + ai_fresh_t
            age |= {t.title: 0 for t in ai_fresh_t}      # own songs are still picked first
        else:
            use_tracks = own_t + ai_t
            age |= {t.title: 0 for t in ai_t}
        print(f"[music] choosing from {len(use_tracks)} songs "
              f"({sum(1 for t in use_tracks if t in own_t)} yours, {sum(1 for t in use_tracks if t in ai_t)} AI)")

        plan = make_plan(theme, cfg, use_tracks or tracks, clips, minutes, seed,
                         recently_used_tracks=recent_tracks, max_seconds=args.max_seconds,
                         track_age=age)
        for t in plan.tracks:  # swap track ids for downloaded paths
            t["id"] = t["path"]
            t["path"] = fetch(by_id[t["id"]], "music")

        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        base = os.path.join(args.out, f"dfz_{stamp}_{theme}")
        print(f"[render] for {when:%a %b %d}: {plan.total/60:.1f} min {theme}: {[t['title'] for t in plan.tracks]}")
        meta = metadata.write(plan, cfg, example_titles, [h['title'] for h in hist], rng, hist)
        # Spoken weight-loss program recommendation over the last part of the session (music low underneath)
        promo = cfg.get("promo") or {}
        if promo.get("url"):
            try:
                from . import voice
                text = meta.get("outro_pitch") or (
                    "If you're working hard to lose weight and it feels like nothing is moving, you're not alone. "
                    "D.F.Z. has at-home programs, no equipment, with a chair-supported version every day. "
                    "Visit discipline frequency zone dot com, find your daily calories for free, and pick your program.")
                pw = base + "_pitch.wav"
                d = voice.speak(text, pw, promo.get("voice", "am_michael"), float(promo.get("voice_speed", 1.0)))
                start = max(plan.total - 12 - d, plan.total * 0.5)       # ends just before "SESSION COMPLETE"
                plan.extra["pitch"] = {"wav": pw, "dur": d, "start": start}
                print(f"[voice] outro recommendation: {d:.1f} s at {start / 60:.1f} min")
            except Exception as e:
                print(f"[voice] outro recommendation skipped ({e}); the description still has the link")
        render(plan, cfg, os.path.join(work, f"render_{n}"), base + ".mp4", ROOT, threads=args.threads)
        # Thumbnails:
        #  - files in thumbnails/ (any subfolder) are FINISHED thumbnails, used as they are,
        #    at most `thumbnails.max_uses` times each, least recently used first
        #  - a subfolder named after a workout type (running, lifting, hiit, focus) is preferred
        #    for that type; a subfolder named "backgrounds" holds clean images (no text)
        #  - when nothing unused is left, the engine makes its own thumbnail: best clip frame
        #    (or a clean background) + focused wording, NO year (the year is in the title)
        st, tcfg_thumb = cfg["style"], cfg.get("thumbnails", {})
        def folder_of(f):
            if "local" in f:
                return os.path.basename(os.path.dirname(f["local"])).lower()
            return f.get("folder", "").lower()
        thumb_age = last_used("thumbs")
        thumb_uses: dict[str, int] = {}
        for h in hist:
            for x in h.get("thumbs", []):
                thumb_uses[x] = thumb_uses.get(x, 0) + 1
        max_uses = int(tcfg_thumb.get("max_uses", 3))
        finished = [f for f in thumb_files if folder_of(f) != "backgrounds"
                    and thumb_uses.get(f["id"], 0) < max_uses]
        backgrounds = [f for f in thumb_files if folder_of(f) == "backgrounds"]
        themed = [f for f in finished if folder_of(f) == theme]
        cands = themed or [f for f in finished if folder_of(f) not in cfg["themes"]]
        from PIL import Image
        used_thumb = None
        if cands:
            # fewest uses first, then the one rested longest
            pick = sorted(cands, key=lambda f: (thumb_uses.get(f["id"], 0),
                                                -thumb_age.get(f["id"], 10**6), rng.random()))[0]
            thumbnail.use_finished(Image.open(fetch(pick, "thumbs")), base + ".jpg")
            used_thumb = pick["id"]
            print(f"[thumbnail] using uploaded thumbnail {pick['name']} "
                  f"(use {thumb_uses.get(pick['id'], 0) + 1} of {max_uses})")
        else:
            if backgrounds:
                pick = sorted(backgrounds, key=lambda f: (-thumb_age.get(f["id"], 10**6), rng.random()))[0]
                bg = Image.open(fetch(pick, "thumbs")).convert("RGB")
                used_thumb = pick["id"]
            else:
                bg = thumbnail.best_frame([s.clip for s in plan.segments], work, rng)
            lines = tcfg_thumb.get("wording", {}).get(theme) or meta["thumb_lines"]
            sub = tcfg_thumb.get("subline", {}).get(theme) or meta["thumb_subline"]
            thumbnail.make_thumbnail(base + ".jpg", lines, "", bg,
                                     os.path.join(ROOT, st["font_display"]), os.path.join(ROOT, st["font_body"]),
                                     subline=sub, accent=tuple(st["accent_rgb"]))
            print("[thumbnail] every uploaded thumbnail has been used "
                  f"{max_uses}x: made one from the clips (no year)")
        json.dump({"meta": meta, "plan": plan.to_dict()}, open(base + ".json", "w"), indent=1, default=str)

        entry = {"made": stamp, "theme": theme, "title": meta["title"], "lead": meta.get("lead"),
                 "tracks": [t["title"] for t in plan.tracks],
                 "clips": sorted({id_by_path[s.clip] for s in plan.segments}),
                 "thumbs": [used_thumb] if used_thumb else []}

        if not args.dry_run:
            soonest = dt.datetime.now(when.tzinfo) + dt.timedelta(minutes=30)
            if when < soonest:                # render ran long: publish 30 min from now instead
                when = soonest.replace(second=0, microsecond=0)
            vid = yt.upload(base + ".mp4", meta, when.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
                            cfg["youtube"]["category_id"], cfg["youtube"]["ai_disclosure"])
            # The video is on YouTube now: record it right away, so a hiccup in any later
            # step can never make the engine upload a second video for the same slot.
            entry |= {"video_id": vid, "publish_at": when.isoformat()}
            hist_all.append(entry)
            hist.append(entry)
            if not args.local:
                drive.write_json(eng_id, "state.json", state)
            # Extras: a failure here is noted in the email but never stops the run.
            try:
                yt.set_thumbnail(vid, base + ".jpg")
            except Exception as e:
                entry["warning"] = f"thumbnail not set ({e}); add it in YouTube Studio"
                print(f"[youtube] {entry['warning']}")
            pl_name = cfg["youtube"].get("playlists", {}).get(theme)
            if pl_name:
                try:
                    pl = state.setdefault("playlists", {}).get(theme) or yt.ensure_playlist(
                        pl_name, f"{pl_name.split('|')[0].strip()} — original music by {cfg['channel']['name']}.")
                    state["playlists"][theme] = pl
                    yt.add_to_playlist(vid, pl)
                except Exception as e:
                    print(f"[youtube] playlist step skipped: {e}")
            # Vertical clip: YouTube Short (goes public with the video) + queued Facebook/Instagram Reels
            try:
                clip = shorts.make(base + ".mp4", plan, cfg, base + "_short.mp4", ROOT,
                                   length=float(cfg.get("shorts", {}).get("seconds", 150)))
                label = meta.get("lead") or (cfg["themes"][theme]["label"].title() + " Music")
                publish_iso = when.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
                try:
                    entry["short_id"] = yt.upload(clip, {
                        "title": f"{label[:88].strip()} 🔥 #Shorts",          # #Shorts always kept
                        "description": f"Full {plan.minutes}-min mix 👉 https://youtu.be/{vid}\n\n"
                                       f"💪 Struggling with weight loss? Find your daily calories (free) and an at-home "
                                       f"program 👉 {(cfg.get('promo') or {}).get('url', 'https://disciplinefrequencyzone.com/')}\n\n"
                                       f"{cfg['channel']['tagline'].capitalize()}.\n#Shorts #gymmusic #workoutmusic",
                        "tags": meta["tags"]}, publish_iso, cfg["youtube"]["category_id"],
                        cfg["youtube"]["ai_disclosure"], notify=False)
                    print(f"[short] YouTube Short {entry['short_id']} goes public with the video")
                except Exception as e:
                    print(f"[short] YouTube Short skipped: {e}")
                mt = social.Meta(cfg)
                if drive and mt.ready and mt.ig:
                    sfold = drive.ensure_folder("shorts", eng_id)
                    state.setdefault("social_queue", []).append({
                        "file_id": drive.upload_file(clip, sfold), "title": meta["title"], "video_id": vid,
                        "platforms": ["instagram"], "caption": social.caption(cfg, meta, theme, vid),
                        "post_after": (when + dt.timedelta(minutes=10)).astimezone(dt.timezone.utc).isoformat()})
                    print("[social] Instagram Reel queued for when the video is public")
                os.remove(clip)
            except Exception as e:
                print(f"[short] skipped: {e}")
            # Facebook Page: the same full video, scheduled for the same time (no extra render)
            mt = social.Meta(cfg)
            if mt.ready and mt.page:
                try:
                    entry["facebook_id"] = mt.facebook_video(
                        base + ".mp4", meta["title"], meta["description"], when)
                    print(f"[facebook] full video scheduled on the Page for {when:%a %I:%M %p}")
                except Exception as e:
                    entry["warning"] = (entry.get("warning", "") + f" Facebook upload failed: {e}").strip()
                    print(f"[facebook] {e}")
            if not args.local:
                drive.write_json(eng_id, "state.json", state)
            # Remove the big render once YouTube has it (it already confirmed the upload).
            os.remove(base + ".mp4")
            print(f"[youtube] uploaded {vid}, goes public {when:%a %b %d %I:%M %p}")
        else:
            hist_all.append(entry)
            hist.append(entry)
        made.append(entry)
        for t in plan.tracks:  # free disk between videos
            if t["path"].startswith(work):
                os.remove(t["path"])

    # ---------------- save state, notify, clean up
    if args.local:
        lib.save_state(state)
    elif not args.dry_run:   # test runs never touch the real history
        drive.write_json(eng_id, "state.json", state)
        if cfg["notify"].get("email"):
            from .google_io import send_email
            rows = "".join(
                f"<li><b>{e['title']}</b><br>Goes public {dt.datetime.fromisoformat(e['publish_at']):%A %b %d, %I:%M %p} — "
                f"<a href='https://studio.youtube.com/video/{e['video_id']}/edit'>review in Studio</a>"
                f"{'<br><i>' + e['warning'] + '</i>' if e.get('warning') else ''}</li>"
                for e in made)
            send_email(cfg["notify"]["email"], f"DFZ: {len(made)} new videos scheduled",
                       f"<p>This week's videos are uploaded as private and scheduled.</p><ul>{rows}</ul>"
                       f"<p>To cancel one, delete it in YouTube Studio before its time. Otherwise there's nothing to do.</p>")
    shutil.rmtree(work, ignore_errors=True)
    print(json.dumps(made, indent=1))


def run_safely():
    """Run, and email an alert if anything breaks (so a failure never goes unnoticed)."""
    try:
        main()
    except Exception as e:
        import traceback
        err = traceback.format_exc()
        print(err)
        hint = ""
        if type(e).__name__ == "RefreshError" or "invalid_grant" in err:
            which = ("YouTube (DFZ_YT_REFRESH_TOKEN)" if "DFZ_YT_REFRESH_TOKEN" in err or ("youtube" in err.lower() and "DFZ_DRIVE" not in err)
                     else "Drive (DFZ_DRIVE_REFRESH_TOKEN)")
            hint = (f"A Google login is no longer valid: {which}. Redo that sign-in in the "
                    "OAuth Playground and replace the GitHub secret.")
            print(f"\n*** {hint} ***\n")
        try:
            cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml")))
            if os.environ.get("DFZ_DRIVE_REFRESH_TOKEN") and cfg["notify"].get("email"):
                from .google_io import send_email
                send_email(cfg["notify"]["email"], "DFZ engine: today's run FAILED",
                           "<p>The run stopped with an error, so no new video was scheduled.</p>"
                           f"<p><b>{hint}</b></p><pre>{err[-3000:]}</pre>"
                           "<p>Forward this email to Claude to get it fixed.</p>")
        except Exception:
            pass   # if the Drive login itself is broken, GitHub's own failure email still arrives
        raise


if __name__ == "__main__":
    run_safely()
