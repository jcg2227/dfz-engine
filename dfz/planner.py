"""Plans a video: which tracks, which clips, where every cut lands.

The plan is plain JSON, so it can be logged, reviewed, or re-rendered.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field, asdict

from .music import TrackInfo


@dataclass
class Clip:
    path: str
    duration: float
    name: str = ""


@dataclass
class Segment:
    clip: str
    clip_in: float
    start: float        # position in the video (s)
    frames: int


@dataclass
class Section:
    label: str
    start: float
    end: float
    track_title: str
    track_start: float


@dataclass
class Plan:
    theme: str
    theme_label: str
    minutes: int
    total: float
    tracks: list[dict]          # {path,title,offset,duration,bpm}
    sections: list[Section]
    segments: list[Segment]
    fps: int
    seed: int
    extra: dict = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)


def pick_tracks(theme_cfg: dict, tracks: list[TrackInfo], target: float, xfade: float,
                rng: random.Random, recently_used: set[str] = frozenset(),
                track_age: dict[str, int] | None = None) -> list[TrackInfo]:
    lo, hi = theme_cfg["bpm"]
    age = track_age or {}
    # Songs in the right tempo range; rested songs (not in the last few videos) first,
    # then the ones rested longest, so every song gets its turn.
    in_range = [t for t in tracks if lo <= t.bpm <= hi]
    rested = [t for t in in_range if t.title not in recently_used]
    fits = rested if len(rested) >= 3 else sorted(
        in_range, key=lambda t: -age.get(t.title, 10**6))[: max(3, len(in_range) // 2)]
    if not fits:  # nothing in range at all: closest tempos
        mid = (lo + hi) / 2
        fits = sorted(tracks, key=lambda t: abs(t.bpm - mid))[: max(3, len(tracks) // 2)]
    # One version per song title (the library has several takes of each song).
    by_title: dict[str, list[TrackInfo]] = {}
    for t in fits:
        by_title.setdefault(t.title, []).append(t)
    titles = list(by_title)
    rng.shuffle(titles)
    # never-used / longest-rested songs get picked first (pop() takes from the end)
    titles.sort(key=lambda ti: age.get(ti, 10**6))
    chosen, total = [], 0.0
    while total < target and titles:
        t = rng.choice(by_title[titles.pop()])
        chosen.append(t)
        total += t.duration - (xfade if len(chosen) > 1 else 0)
    # Not enough matching songs to fill the length: top up with the closest tempos.
    if total < target:
        mid = (lo + hi) / 2
        used = {t.title for t in chosen}
        extra = sorted((t for t in tracks if t.title not in used),
                       key=lambda t: (abs(t.bpm - mid) // 10, -age.get(t.title, 10**6)))
        for t in extra:
            if total >= target:
                break
            if t.title in used:
                continue
            chosen.append(t)
            used.add(t.title)
            total += t.duration - xfade
    # Session arc: calmest first (warm-up), strongest near the end, second-calmest last (cool down).
    if len(chosen) > 3:
        body = sorted(chosen, key=lambda t: t.energy)
        warm, cool, peak, middle = body[0], body[1], body[-1], body[2:-1]
        rng.shuffle(middle)
        chosen = [warm] + middle + [peak, cool]
    elif len(chosen) > 1:
        chosen = sorted(chosen, key=lambda t: t.energy)
    return chosen


def _section_labels(sections: list[str], n: int) -> list[str]:
    if n == 1:
        return [sections[1] if len(sections) > 1 else sections[0]]
    if n <= len(sections):
        idx = [round(i * (len(sections) - 1) / (n - 1)) for i in range(n)]
        return [sections[i] for i in idx]
    middle = sections[1:-1] or sections
    out = [sections[0]]
    for i in range(n - 2):
        out.append(middle[min(i * len(middle) // (n - 2), len(middle) - 1)])
    out.append(sections[-1])
    # number repeated labels: ROUND 2, ROUND 2 -> keep; WORK SET -> WORK SET 1/2
    counts: dict[str, int] = {}
    final = []
    for lab in out:
        counts[lab] = counts.get(lab, 0) + 1
        final.append(lab)
    seen: dict[str, int] = {}
    for i, lab in enumerate(final):
        if counts[lab] > 1:
            seen[lab] = seen.get(lab, 0) + 1
            final[i] = f"{lab} {seen[lab]}"
    return final


def make_plan(theme: str, cfg: dict, tracks: list[TrackInfo], clips: list[Clip],
              minutes: int, seed: int, recently_used_tracks=frozenset(),
              max_seconds: float | None = None, track_age: dict | None = None) -> Plan:
    rng = random.Random(seed)
    tcfg = cfg["themes"][theme]
    fps = cfg["video"]["fps"]
    xfade = cfg["video"]["crossfade_seconds"]
    target = minutes * 60.0

    chosen = pick_tracks(tcfg, tracks, target, xfade, rng, recently_used_tracks, track_age)

    # Lay tracks on the timeline with crossfades.
    placed, offset = [], 0.0
    for i, t in enumerate(chosen):
        if i > 0:
            offset -= xfade
        placed.append((t, offset))
        offset += t.duration
    total = min(offset, target + 30)  # allow a natural ending slightly past target
    if max_seconds:
        total = min(total, max_seconds)

    labels = _section_labels(tcfg["sections"], len(placed))
    sections: list[Section] = []
    for i, (t, off) in enumerate(placed):
        start = 0.0 if i == 0 else off + xfade / 2
        end = total if i == len(placed) - 1 else placed[i + 1][1] + xfade / 2
        if start >= total:
            break
        sections.append(Section(labels[i], round(start, 3), round(min(end, total), 3),
                                t.title, round(off, 3)))

    # Global beat grid: each section uses the beats of its own track.
    cut_times = [0.0]
    for s, (t, off) in zip(sections, placed):
        beats = [b + off for b in t.beats if s.start <= b + off < s.end]
        if not beats:
            continue
        # make sure the section boundary itself is a cut
        if s.start > 0:
            cut_times.append(s.start)
        i = 0
        while i < len(beats):
            local = beats[i] - off
            sec = int(local)
            energy = t.energy_curve[min(sec, len(t.energy_curve) - 1)] if t.energy_curve else 0.5
            options = tcfg["cut_beats"]
            n = min(options) if energy > 0.8 and rng.random() < 0.6 else rng.choice(options)
            i += n
            if i < len(beats):
                cut_times.append(beats[i])
    cut_times.append(total)
    cut_times = sorted({round(c, 4) for c in cut_times if 0 <= c <= total})

    # Convert to exact frame boundaries so cuts never drift off the beat.
    frames_at = [round(c * fps) for c in cut_times]
    segments: list[Segment] = []
    recent: list[str] = []
    pool = clips[:]
    for a, b in zip(frames_at[:-1], frames_at[1:]):
        n = b - a
        if n <= 0:
            continue
        dur = n / fps
        cands = [c for c in pool if c.duration >= dur + 0.2 and c.path not in recent[-3:]]
        if not cands:
            cands = [c for c in pool if c.path not in recent[-1:]] or pool
        clip = rng.choice(cands)
        if clip.duration >= dur + 0.2:
            clip_in = rng.uniform(0, clip.duration - dur - 0.1)
            segments.append(Segment(clip.path, round(clip_in, 3), a / fps, n))
        else:
            # clip shorter than the segment: chain several clips inside it
            pos = a
            while pos < b:
                c = rng.choice(pool)
                take = min(b - pos, int((c.duration - 0.2) * fps))
                if take <= 0:
                    continue
                segments.append(Segment(c.path, 0.0, pos / fps, take))
                pos += take
        recent.append(clip.path)

    return Plan(theme=theme, theme_label=tcfg["label"], minutes=minutes, total=round(total, 3),
                tracks=[{"path": t.path, "title": t.title, "offset": round(o, 3),
                         "duration": t.duration, "bpm": t.bpm} for t, o in placed],
                sections=sections, segments=segments, fps=fps, seed=seed)
