"""Renders a Plan into a finished video with FFmpeg.

Three passes keep it fast and reliable on small cloud machines:
  1. every segment is cut, scaled to 1080p, color-graded  (many tiny encodes)
  2. segments are joined without re-encoding
  3. one final pass adds the overlays (timer, sections, track names,
     progress bar, intro/outro cards) and the crossfaded, loudness-matched mix
"""
from __future__ import annotations

import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

from .planner import Plan


def run(cmd: list[str]):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg failed:\n{' '.join(cmd)}\n{p.stderr[-3000:]}")
    return p


GRADE = (
    "eq=contrast=1.12:saturation=1.12:brightness=-0.035:gamma=0.97,"
    "curves=r='0/0 0.5/0.53 1/1':g='0/0 0.5/0.49 1/0.98':b='0/0.03 0.5/0.51 1/0.96',"
    "vignette=angle=PI/4.2"
)


def render_segments(plan: Plan, cfg: dict, workdir: str, threads: int = 2) -> str:
    W, H, fps = cfg["video"]["width"], cfg["video"]["height"], plan.fps
    segdir = os.path.join(workdir, "segments")
    os.makedirs(segdir, exist_ok=True)
    vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=bicubic,"
          f"crop={W}:{H},fps={fps},setsar=1,{GRADE},format=yuv420p")

    def one(i_seg):
        i, s = i_seg
        out = os.path.join(segdir, f"{i:05d}.mp4")
        if os.path.exists(out):
            return out
        run(["ffmpeg", "-v", "error", "-y", "-ss", f"{s.clip_in:.3f}", "-i", s.clip,
             "-frames:v", str(s.frames), "-vf", vf, "-an",
             "-c:v", "libx264", "-preset", cfg["video"]["preset"], "-crf", str(cfg["video"]["crf"] - 2),
             "-g", "60", "-threads", "1", out + ".tmp.mp4"])
        os.replace(out + ".tmp.mp4", out)
        return out

    with ThreadPoolExecutor(threads) as ex:
        outs = list(ex.map(one, enumerate(plan.segments)))

    listfile = os.path.join(workdir, "segments.txt")
    with open(listfile, "w") as f:
        for o in outs:
            f.write(f"file '{os.path.abspath(o)}'\n")
    body = os.path.join(workdir, "body.mp4")
    run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", listfile, "-c", "copy", body])
    return body


def render_audio(plan: Plan, cfg: dict, workdir: str) -> str:
    xf = cfg["video"]["crossfade_seconds"]
    out = os.path.join(workdir, "mix.wav")
    ins, chain = [], []
    for i, t in enumerate(plan.tracks):
        ins += ["-i", t["path"]]
    n = len(plan.tracks)
    if n == 1:
        chain.append("[0:a]anull[m]")
    else:
        prev = "[0:a]"
        for i in range(1, n):
            lab = f"[x{i}]" if i < n - 1 else "[m]"
            chain.append(f"{prev}[{i}:a]acrossfade=d={xf}:c1=tri:c2=tri{lab}")
            prev = lab
    T = plan.total
    pitch = (plan.extra or {}).get("pitch")
    if not pitch:
        chain.append(f"[m]atrim=0:{T:.3f},asetpts=N/SR/TB,afade=t=in:d=1.5,"
                     f"afade=t=out:st={max(T - 6, 0):.3f}:d=6,"
                     f"loudnorm=I=-14:TP=-1.2:LRA=11,aresample=48000[a]")
    else:
        # The spoken recommendation near the end: the music dips low underneath it, then comes back.
        s0, d = pitch["start"], pitch["dur"]
        a0, a1, b0, b1 = s0 - 1.5, s0, s0 + d + 0.4, s0 + d + 2.4     # ramp down / hold / ramp up
        low = 0.22
        duck = (f"if(lt(t,{a0:.2f}),1,if(lt(t,{a1:.2f}),1-(1-{low})*(t-{a0:.2f})/{a1 - a0:.2f},"
                f"if(lt(t,{b0:.2f}),{low},if(lt(t,{b1:.2f}),{low}+(1-{low})*(t-{b0:.2f})/{b1 - b0:.2f},1))))")
        ins += ["-i", pitch["wav"]]
        chain.append(f"[m]atrim=0:{T:.3f},asetpts=N/SR/TB,afade=t=in:d=1.5,"
                     f"afade=t=out:st={max(T - 6, 0):.3f}:d=6,"
                     f"loudnorm=I=-14:TP=-1.2:LRA=11,aresample=48000,volume='{duck}':eval=frame[mm]")
        ms = int(s0 * 1000)
        chain.append(f"[{n}:a]aresample=48000,adelay={ms}|{ms},volume=1.6[vv]")
        chain.append("[mm][vv]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]")
    run(["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", ";".join(chain),
         "-map", "[a]", "-ac", "2", out])
    return out


def _esc(text: str) -> str:
    """Escape text for an FFmpeg drawtext value inside a filter script."""
    return (text.replace("\\", "\\\\").replace("'", "’").replace(":", "\\:")
            .replace("%", "\\%").replace(",", "\\,"))


def overlay_filter(plan: Plan, cfg: dict, root: str) -> str:
    st = cfg["style"]
    fd = os.path.join(root, st["font_display"])
    fb = os.path.join(root, st["font_body"])
    red = st["accent"]
    T = plan.total
    ch = cfg["channel"]
    intro = cfg["video"]["intro_seconds"]
    f = []

    def dt(text, size, x, y, font=fd, color="white", alpha="1", enable=None, extra=""):
        s = (f"drawtext=fontfile='{font}':text='{_esc(text)}':fontsize={size}:fontcolor={color}"
             f":x={x}:y={y}:alpha='{alpha}':shadowcolor=black@0.6:shadowx=3:shadowy=3{extra}")
        if enable:
            s += f":enable='{enable}'"
        f.append(s)

    def fade_alpha(a, d, fin=0.35, fout=0.5):
        return (f"if(lt(t-{a:.3f}\\,{fin})\\,(t-{a:.3f})/{fin}\\,"
                f"if(gt(t-{a:.3f}\\,{d - fout})\\,({d}-(t-{a:.3f}))/{fout}\\,1))")

    # Brand mark (top-left)
    f.append(f"drawbox=x=56:y=52:w=10:h=86:color={red}@1:t=fill")
    dt(ch["short"], 64, 80, 44)
    dt(ch["name"].upper(), 22, 82, 116, font=fb, alpha="0.85")

    # Session timer + current section (top-right)
    dt("SESSION", 22, "w-tw-60", 52, font=fb, alpha="0.8")
    f.append(f"drawtext=fontfile='{fd}':text='%{{eif\\:floor(t/60)\\:d\\:2}}\\:%{{eif\\:mod(floor(t)\\,60)\\:d\\:2}}'"
             f":fontsize=72:fontcolor=white:x=w-tw-60:y=78:shadowcolor=black@0.6:shadowx=3:shadowy=3")
    for s in plan.sections:
        dt(s.label, 30, "w-tw-60", 168, color=red, enable=f"between(t,{s.start:.3f},{s.end:.3f})")

    # Big section card at each section start (skip the first: the intro covers it)
    for s in plan.sections[1:]:
        a, d = s.start, 3.2
        en = f"between(t,{a:.3f},{a + d:.3f})"
        f.append(f"drawbox=x=0:y=ih/2-130:w=iw:h=260:color=black@0.45:t=fill:enable='{en}'")
        dt(s.label, 170, "(w-tw)/2", "(h-th)/2-10", alpha=fade_alpha(a, d), enable=en)

    # Now playing (bottom-left), 9 s after each track begins
    for s in plan.sections:
        a = max(s.start, intro + 0.5) if s.start == 0 else s.start + 3.5
        d = 8.0
        en = f"between(t,{a:.3f},{a + d:.3f})"
        dt("NOW PLAYING", 22, 64, "h-150", font=fb, color=red, alpha=fade_alpha(a, d), enable=en)
        dt(s.track_title.upper(), 52, 64, "h-122", alpha=fade_alpha(a, d), enable=en)

    # Intro card
    total_min = round(T / 60)
    en = f"lt(t,{intro})"
    f.append(f"drawbox=x=0:y=0:w=iw:h=ih:color=black@0.55:t=fill:enable='{en}'")
    dt(f"{total_min} MIN {plan.theme_label}", 150, "(w-tw)/2", "(h-th)/2-60",
       alpha=fade_alpha(0, intro, 0.6, 0.6), enable=en)
    dt(ch["tagline"], 34, "(w-tw)/2", "(h)/2+70", font=fb, color=red,
       alpha=fade_alpha(0.4, intro - 0.4, 0.6, 0.6), enable=en)

    # Weight-loss program card while the outro recommendation is spoken
    pitch = (plan.extra or {}).get("pitch")
    if pitch:
        p0, p1 = pitch["start"], pitch["start"] + pitch["dur"] + 1.0
        en = f"between(t,{p0:.3f},{p1:.3f})"
        f.append(f"drawbox=x=0:y=ih/2-170:w=iw:h=340:color=black@0.6:t=fill:enable='{en}'")
        dt("STRUGGLING WITH WEIGHT LOSS?", 92, "(w-tw)/2", "h/2-140", alpha=fade_alpha(p0, p1 - p0, 0.6, 0.6), enable=en)
        dt("15 · 30 · 90-DAY AT-HOME PROGRAMS · NO EQUIPMENT", 34, "(w-tw)/2", "h/2-10", font=fb,
           alpha=fade_alpha(p0 + 0.4, p1 - p0 - 0.4, 0.6, 0.6), enable=en)
        dt("DISCIPLINEFREQUENCYZONE.COM", 58, "(w-tw)/2", "h/2+60", font=fb, color=red,
           alpha=fade_alpha(p0 + 0.8, p1 - p0 - 0.8, 0.6, 0.6), enable=en)

    # Outro card
    a = max(T - 10, intro + 1)
    en = f"gt(t,{a:.3f})"
    f.append(f"drawbox=x=0:y=ih/2-110:w=iw:h=220:color=black@0.5:t=fill:enable='{en}'")
    dt("SESSION COMPLETE", 120, "(w-tw)/2", "(h-th)/2-30", alpha=fade_alpha(a, T - a + 1, 0.6, 1.2), enable=en)
    dt("SUBSCRIBE FOR A NEW SESSION EVERY DAY", 30, "(w-tw)/2", "h/2+50", font=fb, color=red,
       alpha=fade_alpha(a + 0.5, T - a + 1, 0.6, 1.2), enable=en)

    # Progress bar (bottom)
    f.append("drawbox=x=0:y=ih-10:w=iw:h=10:color=white@0.15:t=fill")
    f.append(f"drawbox=x=0:y=ih-10:w='iw*t/{T:.3f}':h=10:color={red}@1:t=fill")

    # Fade in/out
    f.append(f"fade=t=in:d=1.0,fade=t=out:st={max(T - 2, 0):.3f}:d=2")
    return "[0:v]" + ",".join(f) + "[v]"


def render_final(plan: Plan, cfg: dict, body: str, mix: str, out: str, root: str,
                 preview: bool = False):
    script = out + ".filter.txt"
    flt = overlay_filter(plan, cfg, root)
    if preview:  # small file for phone review
        flt = flt[:-3] + ",scale=854:480[v]"
    with open(script, "w") as f:
        f.write(flt)
    v = cfg["video"]
    run(["ffmpeg", "-v", "error", "-y", "-i", body, "-i", mix,
         "-filter_complex_script", script, "-map", "[v]", "-map", "1:a",
         "-c:v", "libx264", "-preset", v["preset"], "-crf", str(v["crf"] + (6 if preview else 0)),
         "-pix_fmt", "yuv420p", "-r", str(plan.fps), "-g", str(plan.fps * 2),
         "-c:a", "aac", "-b:a", "128k" if preview else "320k",
         "-t", f"{plan.total:.3f}", "-movflags", "+faststart", out])
    os.remove(script)
    return out


def render(plan: Plan, cfg: dict, workdir: str, out: str, root: str, threads: int = 2,
           preview_out: str | None = None, keep_work: bool = False):
    os.makedirs(workdir, exist_ok=True)
    body = render_segments(plan, cfg, workdir, threads)
    mix = render_audio(plan, cfg, workdir)
    render_final(plan, cfg, body, mix, out, root)
    if preview_out:  # small copy for reviewing on a phone
        run(["ffmpeg", "-v", "error", "-y", "-i", out, "-vf", "scale=-2:480",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
             "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", preview_out])
    if not keep_work:
        shutil.rmtree(workdir, ignore_errors=True)
    return out
