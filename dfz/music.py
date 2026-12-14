"""Music analysis: tempo, beat grid and energy for each track.

Results are cached as JSON next to the library index so each track is
analyzed only once, no matter how many videos use it.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict

import numpy as np


@dataclass
class TrackInfo:
    path: str
    title: str
    duration: float
    bpm: float              # felt tempo, folded into 100-200
    beats: list[float]      # beat times in seconds
    energy: float           # 0-1, average loudness/density
    energy_curve: list[float]  # per-second energy, 0-1


def clean_title(filename: str) -> str:
    """'Run With Fire (3).wav' -> 'Run With Fire'"""
    base = os.path.splitext(os.path.basename(filename))[0]
    import re
    base = re.sub(r"\s*\(\d+\)\s*$", "", base)
    return base.strip()


def fold_bpm(bpm: float) -> float:
    while bpm < 100:
        bpm *= 2
    while bpm >= 200:
        bpm /= 2
    return bpm


def analyze(path: str, cache_dir: str | None = None) -> TrackInfo:
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        key = os.path.basename(path) + f".{os.path.getsize(path)}.json"
        cpath = os.path.join(cache_dir, key)
        if os.path.exists(cpath):
            with open(cpath) as f:
                return TrackInfo(**json.load(f))

    import librosa

    y, sr = librosa.load(path, sr=22050, mono=True)
    duration = len(y) / sr
    tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr, units="frames")
    tempo = float(np.atleast_1d(tempo)[0])
    beats = librosa.frames_to_time(beat_frames, sr=sr).tolist()
    # Electronic tracks keep a steady tempo: snap the detected beats to a straight
    # grid (least-squares fit) so cuts stay locked to the beat for the whole song.
    if len(beats) > 16:
        k = np.arange(len(beats))
        period, t0 = np.polyfit(k, beats, 1)
        resid = np.abs(np.array(beats) - (t0 + period * k))
        if np.median(resid) < 0.04:
            # Lock the grid's phase onto the kick drum (low-frequency onsets),
            # not hi-hats/off-beats.
            hop = 256
            low = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop, fmax=160, n_mels=12)
            env_t = librosa.frames_to_time(np.arange(len(low)), sr=sr, hop_length=hop)
            best, best_score = t0, -1.0
            for shift in np.linspace(-period / 2, period / 2, 49, endpoint=False):
                start = (t0 + shift) % period
                grid = start + period * np.arange(int((duration - start) / period))
                score = float(np.interp(grid, env_t, low).sum())
                if score > best_score:
                    best, best_score = start, score
            n = int((duration - best) / period) + 1
            beats = (best + period * np.arange(n)).tolist()
            tempo = 60.0 / period
    bpm = fold_bpm(tempo)
    # If the beat tracker locked onto half-time, double the grid density.
    if bpm > tempo * 1.5 and len(beats) > 1:
        mids = [(a + b) / 2 for a, b in zip(beats[:-1], beats[1:])]
        beats = sorted(beats + mids)

    rms = librosa.feature.rms(y=y, frame_length=2048, hop_length=512)[0]
    t = librosa.frames_to_time(np.arange(len(rms)), sr=sr, hop_length=512)
    per_sec = [float(rms[(t >= s) & (t < s + 1)].mean()) if np.any((t >= s) & (t < s + 1)) else 0.0
               for s in range(int(duration) + 1)]
    peak = max(per_sec) or 1.0
    curve = [round(v / peak, 3) for v in per_sec]
    energy = float(np.mean(curve))

    info = TrackInfo(path=path, title=clean_title(path), duration=round(duration, 3),
                     bpm=round(bpm, 1), beats=[round(b, 4) for b in beats],
                     energy=round(energy, 3), energy_curve=curve)
    if cache_dir:
        with open(cpath, "w") as f:
            json.dump(asdict(info), f)
    return info
