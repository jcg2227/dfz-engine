"""Thumbnail maker: background image + bold stacked text in the DFZ style.

Background comes from the `thumbnails` library folder when available,
otherwise the sharpest, most vivid frame from the clips used in the video.
"""
from __future__ import annotations

import os
import random
import subprocess

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 1280, 720


def best_frame(clip_paths: list[str], tmpdir: str, rng: random.Random, tries: int = 12) -> Image.Image:
    best, best_score = None, -1.0
    for i in range(tries):
        p = rng.choice(clip_paths)
        out = os.path.join(tmpdir, f"cand_{i}.jpg")
        dur = float(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", p]))
        t = rng.uniform(0.2, max(dur - 0.5, 0.3))
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", p, "-frames:v", "1",
                        "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}", out])
        if not os.path.exists(out):
            continue
        img = cv2.imread(out)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        sharp = cv2.Laplacian(gray, cv2.CV_64F).var()
        sat = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)[..., 1].mean()
        bright = gray.mean()
        score = np.log1p(sharp) * (sat + 30) * (1 - abs(bright - 115) / 160)
        if score > best_score:
            best, best_score = out, score
    return Image.open(best).convert("RGB")


def _fit_font(draw, text, path, max_w, start, min_size=40):
    size = start
    while size > min_size:
        f = ImageFont.truetype(path, size)
        if draw.textlength(text, font=f) <= max_w:
            return f
        size -= 4
    return ImageFont.truetype(path, min_size)


def _gradient_text(base: Image.Image, xy, text, font, top_rgb, bottom_rgb, stroke=10, glow_rgb=None):
    x, y = xy
    mask = Image.new("L", base.size, 0)
    md = ImageDraw.Draw(mask)
    md.text((x, y), text, font=font, fill=255)
    bbox = mask.getbbox() or (0, 0, 1, 1)
    # glow
    if glow_rgb:
        g = Image.new("L", base.size, 0)
        ImageDraw.Draw(g).text((x, y), text, font=font, fill=255, stroke_width=stroke + 6, stroke_fill=255)
        g = g.filter(ImageFilter.GaussianBlur(18))
        base.paste(Image.new("RGB", base.size, glow_rgb), (0, 0), g.point(lambda v: int(v * 0.85)))
    # outline
    outline = Image.new("L", base.size, 0)
    ImageDraw.Draw(outline).text((x, y), text, font=font, fill=255, stroke_width=stroke, stroke_fill=255)
    base.paste((10, 10, 12), (0, 0), outline)
    # gradient fill
    grad = Image.new("RGB", base.size)
    top, bot = bbox[1], bbox[3]
    arr = np.zeros((base.size[1], base.size[0], 3), np.uint8)
    for c in range(3):
        col = np.clip(np.interp(np.arange(base.size[1]), [top, bot], [top_rgb[c], bottom_rgb[c]]), 0, 255)
        arr[..., c] = col[:, None]
    grad = Image.fromarray(arr)
    base.paste(grad, (0, 0), mask)


def make_thumbnail(out_path: str, lines: list[str], badge: str, background: Image.Image,
                   font_display: str, font_body: str, subline: str = "",
                   accent=(227, 36, 43)) -> str:
    """lines: 2-3 short words/phrases, e.g. ["GYM", "MOTIVATION", "MUSIC"]."""
    bg = background.resize((W, H))
    # cinematic grade + darken the left side where the text sits
    arr = np.asarray(bg).astype(np.float32)
    xs = np.linspace(0, 1, W)[None, :, None]
    shade = 0.35 + 0.65 * np.clip((xs - 0.15) / 0.55, 0, 1)
    # punchy contrast, warm/fiery tint, dark vignette (matches DFZ thumbnails)
    arr = np.clip((arr - 128) * 1.25 + 118, 0, 255)
    arr = arr * shade
    arr[..., 0] *= 1.10
    arr[..., 1] *= 0.94
    arr[..., 2] *= 0.86
    yy, xx = np.mgrid[0:H, 0:W]
    v = 1 - 0.55 * (((xx - W * 0.62) / (W * 0.75)) ** 2 + ((yy - H * 0.5) / (H * 0.8)) ** 2)
    arr = arr * np.clip(v, 0.25, 1)[..., None]
    glow = np.exp(-(((xx - W) / (W * 0.35)) ** 2 + ((yy - H) / (H * 0.5)) ** 2))[..., None]
    arr = arr + glow * np.array([255, 70, 10]) * 0.45
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))
    d = ImageDraw.Draw(img)

    max_w = int(W * 0.56)
    # measure the text block first so it can sit centered when there's no year badge
    est = 0
    for i, line in enumerate(lines[:3]):
        est += int(_fit_font(d, line, font_display, max_w, 190 if len(lines) <= 2 else 150).size * 1.02)
    if subline:
        est += 80
    y = 40 if badge else max(40, (H - est) // 2 - 10)
    palette = [((255, 255, 255), (225, 225, 230)),
               ((255, 214, 64), (255, 120, 20)),
               ((255, 214, 64), (255, 120, 20))]
    for i, line in enumerate(lines[:3]):
        f = _fit_font(d, line, font_display, max_w, 190 if len(lines) <= 2 else 150)
        top, bot = palette[min(i, 2)]
        _gradient_text(img, (48, y), line, f, top, bot, stroke=9, glow_rgb=accent if i > 0 else None)
        y += int(f.size * 1.02)

    if subline:
        f = _fit_font(d, subline, font_body, max_w, 40, 24)
        tw = d.textlength(subline, font=f)
        y += 22
        d.rectangle([44, y + 8, 44 + tw + 28, y + 8 + f.size + 22], fill=accent)
        d.text((58, y + 16), subline, font=f, fill="white")
        y += f.size + 40

    if badge:
        f = ImageFont.truetype(font_display, 120)
        _gradient_text(img, (48, min(y + 6, H - 168)), badge, f, (255, 214, 64), (255, 110, 20),
                       stroke=9, glow_rgb=accent)

    # thin accent frame
    d.rectangle([0, H - 12, W, H], fill=accent)
    q = 92
    while True:  # YouTube refuses thumbnails over 2 MB
        img.save(out_path, quality=q)
        if os.path.getsize(out_path) < 1_900_000 or q <= 60:
            return out_path
        q -= 8


def use_finished(src: Image.Image, out_path: str) -> str:
    """A ready-made thumbnail (text already on it): fit to 1280x720 and save under 2 MB."""
    img = src.convert("RGB")
    r = max(W / img.width, H / img.height)
    img = img.resize((round(img.width * r), round(img.height * r)), Image.LANCZOS)
    x, y = (img.width - W) // 2, (img.height - H) // 2
    img = img.crop((x, y, x + W, y + H))
    q = 92
    while True:
        img.save(out_path, quality=q)
        if os.path.getsize(out_path) < 1_900_000 or q <= 60:
            return out_path
        q -= 8
