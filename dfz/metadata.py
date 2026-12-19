"""Titles, descriptions, tags and thumbnail text — built for discovery.

How a title is chosen:
  1. Gemini writes 6 candidate titles, using the channel's proven formula,
     the theme's search keywords, and the live top-performing titles.
     (Without Gemini, the built-in formula generator writes the candidates.)
  2. Every candidate is scored: search phrase in the first ~45 characters
     (what phones show), the year, a good length, 1-2 emoji, and not too
     similar to anything posted recently.
  3. The highest score wins.
Chapter timestamps and the tracklist are computed from the video itself.
"""
from __future__ import annotations

import datetime as dt
import difflib
import base64
import json
import os
import random
import re
import time

import requests

from .planner import Plan

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF☀-➿]")


def ts(seconds: float) -> str:
    s = int(seconds)
    h, m, s = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def year_tag() -> str:
    # Workout-music titles use next year's number from October on.
    today = dt.date.today()
    return str(today.year + 1 if today.month >= 10 else today.year)


# ------------------------------------------------------------------ scoring
def score_title(title: str, primaries: list[str], year: str, recent: list[str],
                bonus: dict[str, float] | None = None) -> float:
    t = title.lower()
    s = 0.0
    # Repeated words look spammy ("...RUNNING 2027 152 BPM RUNNING"): push those down hard.
    words = [w for w in re.findall(r"[a-z]+", t) if len(w) > 3 and w not in ("music", "mix")]
    if len(words) != len(set(words)):
        s -= 6
    for phrase, b in (bonus or {}).items():   # learned from this channel's results
        if phrase.lower() in t[:45]:
            s += b
            break
    head = t[:45]
    # primaries are listed biggest search volume first: earlier phrase = more points
    for rank, p in enumerate(primaries):
        if p.lower() in head:
            s += 4 + max(0, 2 - 0.5 * rank)     # main search phrase visible on phones
            break
        if p.lower() in t:
            s += 2
            break
    if year in title:
        s += 2
    n = len(title)
    s += 2 if 45 <= n <= 75 else (1 if 35 <= n <= 90 else -2)
    e = len(EMOJI_RE.findall(title))
    s += 1 if 1 <= e <= 2 else (-1 if e > 3 else 0)
    if recent:                                  # avoid looking like a copy
        sim = max(difflib.SequenceMatcher(None, t, r.lower()).ratio() for r in recent)
        s -= max(0.0, sim - 0.55) * 12
    if n > 100:
        s -= 10
    return round(s, 2)


# ------------------------------------------------------------------ formula fallback
def formula_titles(theme: str, plan: Plan, cfg: dict, rng: random.Random, k: int = 8) -> list[str]:
    kw = cfg["seo"]["keywords"][theme]
    em = cfg["seo"]["emoji"].get(theme, ["⚡", "🔥"]) if isinstance(cfg["seo"]["emoji"], dict) else cfg["seo"]["emoji"]
    y = year_tag()
    out = []
    patterns = [
        "{P} {y} {e} {S}",
        "{PU} {y} {e} {S2}",
        "{P} {y} - Best {P2} | {S}",
        "{P} | {S} | {m} Min {e}",
        "{m} Min {P} {y} {e} {S}",
        "{P} {y} {e} {S} {e2}",
    ]
    for _ in range(k):
        p, p2 = rng.sample(kw["primary"], 2)
        s, s2 = rng.sample(kw["secondary"], 2)
        e, e2 = rng.sample(em, 2)
        pat = rng.choice(patterns)
        bpm = round(sum(t["bpm"] for t in plan.tracks) / len(plan.tracks))
        s, s2 = s.replace("{bpm}", str(bpm)), s2.replace("{bpm}", str(bpm))
        out.append(pat.format(P=p, PU=p.upper(), P2=p2, S=s, S2=s2.upper(), e=e, e2=e2, y=y, m=plan.minutes))
    return out


PROMPT = """You write YouTube titles and descriptions for "Discipline Frequency Zone" (DFZ):
original dark techno / phonk workout music made by the channel owner, over gym footage.
Titles are the #1 driver of search and suggested views, so follow the channel's proven formula.

THE VIDEO
- Workout type: {theme} ({hint})
- Length: {minutes} minutes | Tempo: about {bpm} BPM
- Tracks: {tracks}
- Year to use: {year}

THE AUDIENCE: people who are struggling with weight loss and use this music to get through their workouts
(plus regular gym-goers). Keep the channel's music-title formula, but where it reads naturally, lean the wording,
tags and hashtags toward what weight-loss viewers search (fat burning, weight loss workout music, cardio).

PROVEN TITLES ON THIS CHANNEL (highest views first) — learn the pattern, never copy:
{proven}

RECENT DFZ TITLES — the new title must read clearly different from these:
{recent}

SEARCH PHRASES FOR THIS TYPE (people type these into YouTube):
- lead phrases: {primary}
- supporting phrases: {secondary}

TITLE RULES
- Start with one lead phrase, then the year, then 1 emoji, then a supporting phrase.
  Separators like "|" or "-" are fine. Example shape: "Running Music {year} ⚡ Fast Techno for Running".
- 45-75 characters. The lead phrase must be inside the first 45 characters.
- 1-2 emoji max, from: {emoji}. No clickbait claims, no fake artist names.
- Mixing ALL CAPS and Title Case is fine (the channel's top video is all caps).

Return JSON only:
{{"titles": [6 different candidate titles],
  "hook": "first description line, max 150 characters, includes the lead phrase naturally",
  "about": "2 short energetic sentences about this session, natural language, no keyword lists",
  "tags": [30-40 search tags people type on YouTube to find exactly this kind of session: the workout type,
           the music style, weight-loss / fat-burning workout searches that fit it. Strictly about this video,
           no random or unrelated words, no brand names except Discipline Frequency Zone],
  "hashtags": [3 hashtags, first one #workoutmusic or #gymmusic or #runningmusic, all about this video],
  "outro_pitch": "45-60 words the narrator says at the very end while the music plays low. Speak warmly to someone
                  struggling with weight loss, in your own words (never a fixed script, different every video):
                  DFZ has at-home, no-equipment programs (15, 30 or 90 days, with a chair-supported version) and
                  invite them to visit disciplinefrequencyzone.com to find their daily calorie intake with the free
                  calculator and pick a program. Say the site as 'discipline frequency zone dot com'. No prices,
                  no promises of results, no medical claims.",
  "thumb_lines": [2-3 very short UPPERCASE lines, 1-2 words each, e.g. "GYM","MOTIVATION","MUSIC"],
  "thumb_subline": "2-5 UPPERCASE words, e.g. DARK TECHNO GYM MIX"}}"""


def _gemini(prompt: str, model: str, images: list[bytes] | None = None) -> dict | None:
    """Ask Gemini for JSON. If a model name is retired (404), fall back to Google's
    always-current 'latest' aliases so titles keep working without code changes."""
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None
    last, errors = None, []
    for m in dict.fromkeys([model, "gemini-flash-latest", "gemini-flash-lite-latest", "gemini-pro-latest"]):
        for attempt in range(4):              # busy servers (429/500/503) usually clear in a minute
            try:
                r = requests.post(GEMINI_URL.format(model=m), params={"key": key}, timeout=300, json={
                    "contents": [{"parts": [{"text": prompt}] + [
                        {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(b).decode()}}
                        for b in (images or [])]}],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": 1.0},
                })
                if r.status_code == 404:
                    last = f"{m}: 404 not found"
                    break
                if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                    last = f"{m}: {r.status_code}"
                    time.sleep(20 * (attempt + 1))
                    continue
                r.raise_for_status()
                return json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
            except requests.exceptions.RequestException as e:   # timeout: wait, retry same model
                last = f"{m}: {e}".replace(key, "***")
                if attempt < 3:
                    time.sleep(20 * (attempt + 1))
                    continue
                break
            except Exception as e:  # never block a video on the title writer
                last = f"{m}: {e}".replace(key, "***")
                break
        errors.append(last)
    last = " | ".join(e for e in errors if e)
    print(f"[metadata] Gemini failed, using built-in formula: {last}")
    return None


def lead_phrase(title: str, primaries: list[str]) -> str | None:
    t = title.lower()
    hits = [(t.find(p.lower()), p) for p in primaries if p.lower() in t]
    return min(hits)[1] if hits else None


def phrase_bonus(history: list[dict], theme: str) -> dict[str, float]:
    """Compare each lead phrase's average views with the theme's average (-2..+2 points)."""
    rows = [h for h in history if h.get("theme") == theme and h.get("views_7d") is not None and h.get("lead")]
    if len(rows) < 4:
        return {}
    avg = sum(h["views_7d"] for h in rows) / len(rows) or 1
    by: dict[str, list[int]] = {}
    for h in rows:
        by.setdefault(h["lead"], []).append(h["views_7d"])
    return {p: max(-2.0, min(2.0, 2.0 * (sum(v) / len(v) / avg - 1))) for p, v in by.items()}


def write(plan: Plan, cfg: dict, live_top_titles: list[str], recent_titles: list[str],
          rng: random.Random, history: list[dict] | None = None) -> dict:
    theme = plan.theme
    tcfg = cfg["themes"][theme]
    seo = cfg["seo"]
    kw = {k: [p.replace("{bpm}", str(round(sum(t["bpm"] for t in plan.tracks) / len(plan.tracks))))
              for p in v] for k, v in seo["keywords"][theme].items()}
    emoji = seo["emoji"].get(theme, ["⚡", "🔥"]) if isinstance(seo["emoji"], dict) else seo["emoji"]
    y = year_tag()
    proven = live_top_titles[:10] or seo["proven_titles"]
    bpm = round(sum(t["bpm"] for t in plan.tracks) / len(plan.tracks))

    g = _gemini(PROMPT.format(
        theme=plan.theme_label.title(), hint=tcfg["title_hint"], minutes=plan.minutes, bpm=bpm,
        tracks=", ".join(t["title"] for t in plan.tracks), year=y,
        proven="\n".join(f"- {t}" for t in proven),
        recent="\n".join(f"- {t}" for t in recent_titles[-12:]) or "- (none yet)",
        primary=", ".join(kw["primary"]), secondary=", ".join(kw["secondary"]),
        emoji=" ".join(emoji)), cfg.get("gemini", {}).get("model", "gemini-flash-latest")) or {}

    candidates = [re.sub(r"\s+", " ", t).strip() for t in g.get("titles", []) if t.strip()]
    candidates += [c.replace("{bpm}", str(bpm)) for c in formula_titles(theme, plan, cfg, rng)]   # always in the running as a safety net
    bonus = phrase_bonus(history or [], theme)
    ranked = sorted(candidates, key=lambda t: score_title(t, kw["primary"], y, recent_titles, bonus), reverse=True)
    title = ranked[0][:100]

    lead = next((p for p in kw["primary"] if p.lower() in title.lower()), kw["primary"][0])
    built_for = {"lifting": "heavy lifting and gym sessions", "running": "running and cardio",
                 "hiit": "HIIT and circuit training", "focus": "focus and deep work"}[theme]
    hook = g.get("hook") or f"{lead} {y} — {plan.minutes} minutes of original dark techno and phonk built for {built_for}."
    about = g.get("about") or "No talking, no breaks — just the frequency. Press play, lock in, and finish what you started."

    chapters = "\n".join(f"{ts(s.start)} {s.label.title()} — {s.track_title}" for s in plan.sections)
    tracklist = "\n".join(f"{i}. {t['title']}" for i, t in enumerate(plan.tracks, 1))
    perfect_for = {
        "lifting": "gym sessions, heavy lifting, bodybuilding, powerlifting, pre-workout",
        "running": "running, treadmill, jogging, cardio, cycling",
        "hiit": "HIIT, circuit training, fat burning, cardio, CrossFit",
        "focus": "deep work, studying, early mornings, night drives, discipline",
    }[theme]
    links = seo.get("links", {})
    hashtags = g.get("hashtags") or {"running": ["#runningmusic", "#workoutmusic", "#darktechno"]}.get(
        theme, ["#gymmusic", "#workoutmusic", "#darktechno"])

    parts = [
        hook.strip()[:150],
        about.strip(),
        f"⏱ SESSION ({plan.minutes} MIN · ~{bpm} BPM)\n{chapters}",
        f"🎧 TRACKLIST\n{tracklist}",
        f"💪 Perfect for: {perfect_for}.",
        "All music is original, produced by Discipline Frequency Zone.",
    ]
    stream = []
    if links.get("spotify"):
        stream.append(f"Spotify: {links['spotify']}")
    if links.get("apple_music"):
        stream.append(f"Apple Music: {links['apple_music']}")
    if stream:
        parts.insert(2, "🎵 STREAM THIS MUSIC\n" + "\n".join(stream))
    if links.get("subscribe"):
        parts.append(f"🔔 A new session every day: {links['subscribe']}")
    promo = cfg.get("promo") or {}
    if promo.get("description_block"):                 # after the normal description, before credits/hashtags
        parts.append(promo["description_block"].strip().format(url=promo.get("url", "")))
    if cfg["seo"].get("footage_credit"):
        parts.append(cfg["seo"]["footage_credit"])
    parts.append(" ".join(hashtags[:3]))
    description = "\n\n".join(parts)[:4900]

    tag_pool = g.get("tags") or []
    tag_pool += kw["primary"] + kw["secondary"] + [f"{p} {y}" for p in kw["primary"][:3]] + [
        "workout music", "gym music", "dark techno", "phonk", "discipline frequency zone", "DFZ"]
    tags, seen, total = [], set(), 0
    for t in tag_pool:  # YouTube caps tags at 500 characters, counting quotes around multi-word tags
        t = str(t).replace("{bpm}", "").replace("#", "").replace(",", " ").replace("<", "").replace(">", "")
        t = " ".join(t.split())
        cost = len(t) + (2 if " " in t else 0) + 1
        if t and t.lower() not in seen and total + cost <= 490:
            tags.append(t)
            seen.add(t.lower())
            total += cost

    words = plan.theme_label.split()
    return {
        "title": title,
        "title_candidates": [(t, score_title(t, kw["primary"], y, recent_titles, bonus)) for t in ranked[:6]],
        "lead": lead_phrase(title, kw["primary"]),
        "description": description,
        "tags": tags,
        "thumb_lines": [l.upper() for l in g.get("thumb_lines", [])][:3] or ((words + ["MUSIC"])[:3]),
        "thumb_subline": (g.get("thumb_subline") or "DARK TECHNO GYM MIX").upper(),
        "outro_pitch": (g.get("outro_pitch") or "").strip(),
        "year": y,
    }
