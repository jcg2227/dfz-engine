"""Facebook Page + Instagram Reels (Meta Graph API).

Facebook: the same full video as YouTube is uploaded right after the YouTube
upload, scheduled on the Page for the same publish time (no extra render).
Instagram: the 45 s vertical cut is saved to Drive (_engine/shorts) and posted
as a Reel by the first run after the video is public, then deleted from Drive.

Needs: GitHub secret META_PAGE_TOKEN (a never-expiring Page token) and
meta.page_id / meta.instagram_id in config.yaml. Without them this is skipped.
"""
from __future__ import annotations

import datetime as dt
import os
import time

import requests

API = "https://graph.facebook.com"


class Meta:
    def __init__(self, cfg: dict):
        m = cfg.get("meta", {})
        self.v = m.get("api_version", "v27.0")
        self.page = str(m.get("page_id") or "")
        self.ig = str(m.get("instagram_id") or "")
        self.token = os.environ.get("META_PAGE_TOKEN", "")

    @property
    def ready(self) -> bool:
        return bool(self.token and (self.page or self.ig))

    def _call(self, method: str, path: str, **params):
        r = requests.request(method, f"{API}/{self.v}/{path}", timeout=120,
                             data=params | {"access_token": self.token})
        if r.status_code >= 400:
            raise RuntimeError(f"Meta {path}: {r.status_code} {r.text[:300]}")
        return r.json()

    def _rupload(self, url: str, path: str):
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            r = requests.post(url, data=f, timeout=900, headers={
                "Authorization": f"OAuth {self.token}", "offset": "0", "file_size": str(size)})
        if r.status_code >= 400:
            raise RuntimeError(f"Meta upload: {r.status_code} {r.text[:300]}")

    def facebook_reel(self, path: str, caption: str) -> str:
        s = self._call("POST", f"{self.page}/video_reels", upload_phase="start")
        self._rupload(s["upload_url"], path)
        self._call("POST", f"{self.page}/video_reels", upload_phase="finish",
                   video_id=s["video_id"], video_state="PUBLISHED", description=caption)
        return s["video_id"]

    def facebook_video(self, path: str, title: str, description: str, publish_at: dt.datetime) -> str:
        """The full video on the Page, scheduled to go public with the YouTube video."""
        url = f"https://graph-video.facebook.com/{self.v}/{self.page}/videos"
        size = os.path.getsize(path)
        def call(**data):
            chunk = data.pop("_chunk", None)
            r = requests.post(url, data=data | {"access_token": self.token}, timeout=600,
                              files={"video_file_chunk": chunk} if chunk else None)
            if r.status_code >= 400:
                raise RuntimeError(f"Facebook video: {r.status_code} {r.text[:300]}")
            return r.json()
        s = call(upload_phase="start", file_size=str(size))
        sess, start, end = s["upload_session_id"], int(s["start_offset"]), int(s["end_offset"])
        with open(path, "rb") as f:
            while start < end:
                f.seek(start)
                chunk = f.read(end - start)
                for attempt in range(5):
                    try:
                        r = call(upload_phase="transfer", upload_session_id=sess, start_offset=str(start),
                                 _chunk=("chunk.mp4", chunk, "video/mp4"))
                        break
                    except Exception:
                        if attempt == 4:
                            raise
                        time.sleep(10 * (attempt + 1))
                start, end = int(r["start_offset"]), int(r["end_offset"])
        call(upload_phase="finish", upload_session_id=sess, title=title[:250], description=description,
             published="false", scheduled_publish_time=str(int(publish_at.timestamp())))
        return s["video_id"]

    def instagram_reel(self, path: str, caption: str) -> str:
        c = self._call("POST", f"{self.ig}/media", media_type="REELS", upload_type="resumable",
                       caption=caption, share_to_feed="true")
        self._rupload(c["uri"], path)
        for _ in range(60):                    # Instagram processes the video first
            st = requests.get(f"{API}/{self.v}/{c['id']}", timeout=60,
                              params={"fields": "status_code,status", "access_token": self.token}).json()
            if st.get("status_code") == "FINISHED":
                break
            if st.get("status_code") == "ERROR":
                raise RuntimeError(f"Instagram could not process the video: {st.get('status')}")
            time.sleep(10)
        return self._call("POST", f"{self.ig}/media_publish", creation_id=c["id"])["id"]


def caption(cfg: dict, meta: dict, theme: str, video_id: str | None) -> str:
    import re
    base = cfg.get("meta", {}).get("hashtags", {}).get(theme, "#gymmusic #workoutmusic #techno").split()
    picked = re.findall(r"#\w+", meta.get("description", "").splitlines()[-1] if meta.get("description") else "")
    tags = " ".join(list(dict.fromkeys([t.lower() for t in picked + base]))[:9])   # this video's tags first
    link = f"\n\nFull mix on YouTube 👉 youtu.be/{video_id}" if video_id else ""
    return f"{meta['title']}{link}\n\n{cfg['channel']['tagline'].capitalize()}.\n\n{tags}"


def run(cfg: dict, state: dict, drive, eng_id: str) -> list[str]:
    """Post every queued clip whose YouTube video is public now."""
    q = state.get("social_queue", [])
    meta = Meta(cfg)
    if not q or not meta.ready:
        return []
    now = dt.datetime.now(dt.timezone.utc)
    problems = []
    for item in q:
        if item.get("done") or dt.datetime.fromisoformat(item["post_after"]) > now:
            continue
        path = drive.download(item["file_id"], f"/tmp/{item['file_id']}.mp4")
        for plat in item.get("platforms", ["instagram"]):
            if item.get(plat) or (plat == "facebook" and not meta.page) or (plat == "instagram" and not meta.ig):
                continue
            try:
                item[plat] = (meta.facebook_reel if plat == "facebook" else meta.instagram_reel)(path, item["caption"])
                print(f"[social] posted to {plat}: {item['title']}")
            except Exception as e:
                item["tries"] = item.get("tries", 0) + 1
                print(f"[social] {plat} failed (try {item['tries']}): {e}")
                if item["tries"] >= 6:
                    problems.append(f"{plat}: {item['title']}: {e}")
        os.remove(path)
        need = [p for p in item.get("platforms", ["instagram"])
                if (p == "facebook" and meta.page) or (p == "instagram" and meta.ig)]
        if all(item.get(p) for p in need) or item.get("tries", 0) >= 6:
            item["done"] = True
            try:
                drive.delete(item["file_id"])
            except Exception:
                pass
    state["social_queue"] = [i for i in q if not i.get("done")][-30:]
    return problems
