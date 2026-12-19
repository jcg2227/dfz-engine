"""Google Drive, YouTube and Gmail access.

Secrets (set once in GitHub -> Settings -> Secrets and variables -> Actions):
  GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET  - the "DFZ Engine" OAuth client (Vorall project)
  DFZ_DRIVE_REFRESH_TOKEN  - jimmy@voralltech.com: Drive library + email notice
  DFZ_YT_REFRESH_TOKEN     - signed in with the Discipline Frequency Zone channel selected
"""
from __future__ import annotations

import io
import json
import os
from email.mime.text import MIMEText
import base64

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload, MediaIoBaseUpload

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/gmail.send"]
YT_SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube",
             "https://www.googleapis.com/auth/youtube.force-ssl"]   # force-ssl = reply to comments
FOLDER = "application/vnd.google-apps.folder"


def _creds(env: str, scopes: list[str]) -> Credentials:
    missing = [k for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", env) if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"Missing secret(s): {', '.join(missing)}")
    return Credentials(None, refresh_token=os.environ[env].strip(),
                       client_id=os.environ["GOOGLE_CLIENT_ID"].strip(),
                       client_secret=os.environ["GOOGLE_CLIENT_SECRET"].strip(),
                       token_uri="https://oauth2.googleapis.com/token", scopes=scopes)


# ---------------------------------------------------------------- Drive
def _fresh(api: str, version: str, creds: Credentials):
    """A new API client with its own fresh network connection.

    Videos take an hour or more to render. A connection opened before the render
    goes stale while idle and then fails with 'Broken pipe' (that is what broke
    the Dec 16 run). Building the client fresh for every call avoids that for good;
    the login (credentials) is shared, so the token is only refreshed when needed."""
    return build(api, version, credentials=creds, cache_discovery=False, static_discovery=True)


class Drive:
    def __init__(self):
        self._creds = _creds("DFZ_DRIVE_REFRESH_TOKEN", DRIVE_SCOPES)

    @property
    def svc(self):
        return _fresh("drive", "v3", self._creds)

    def find_folder(self, name: str, parent: str | None = None) -> str | None:
        q = f"name = '{name}' and mimeType = '{FOLDER}' and trashed = false"
        if parent:
            q += f" and '{parent}' in parents"
        r = self.svc.files().list(q=q, fields="files(id)", supportsAllDrives=True,
                                  includeItemsFromAllDrives=True).execute(num_retries=3)
        return r["files"][0]["id"] if r["files"] else None

    def ensure_folder(self, name: str, parent: str) -> str:
        fid = self.find_folder(name, parent)
        if fid:
            return fid
        return self.svc.files().create(body={"name": name, "mimeType": FOLDER, "parents": [parent]},
                                       fields="id", supportsAllDrives=True).execute(num_retries=3)["id"]

    def list_tree(self, folder_id: str) -> list[dict]:
        """All files under a folder (recursive), with size and video duration."""
        out, stack = [], [(folder_id, "")]
        while stack:
            fid, fname = stack.pop()
            token = None
            while True:
                r = self.svc.files().list(
                    q=f"'{fid}' in parents and trashed = false", pageToken=token, pageSize=1000,
                    fields="nextPageToken, files(id,name,mimeType,size,createdTime,videoMediaMetadata(durationMillis))",
                    supportsAllDrives=True, includeItemsFromAllDrives=True).execute(num_retries=3)
                for f in r["files"]:
                    if f["mimeType"] == FOLDER:
                        stack.append((f["id"], f["name"]))
                    else:
                        f["folder"] = fname
                        out.append(f)
                token = r.get("nextPageToken")
                if not token:
                    break
        return out

    def download(self, file_id: str, dest: str) -> str:
        if os.path.exists(dest):
            return dest
        req = self.svc.files().get_media(fileId=file_id, supportsAllDrives=True)
        with open(dest + ".part", "wb") as fh:
            dl = MediaIoBaseDownload(fh, req, chunksize=32 * 1024 * 1024)
            done = False
            while not done:
                _, done = dl.next_chunk(num_retries=5)
        os.replace(dest + ".part", dest)
        return dest

    def read_json(self, folder_id: str, name: str, default):
        r = self.svc.files().list(q=f"name = '{name}' and '{folder_id}' in parents and trashed = false",
                                  fields="files(id)", supportsAllDrives=True,
                                  includeItemsFromAllDrives=True).execute(num_retries=3)
        if not r["files"]:
            return default
        data = self.svc.files().get_media(fileId=r["files"][0]["id"]).execute(num_retries=3)
        return json.loads(data)

    def upload_file(self, path: str, folder_id: str, mimetype: str = "video/mp4") -> str:
        media = MediaFileUpload(path, mimetype=mimetype, resumable=True, chunksize=32 * 1024 * 1024)
        req = self.svc.files().create(body={"name": os.path.basename(path), "parents": [folder_id]},
                                      media_body=media, fields="id", supportsAllDrives=True)
        resp = None
        while resp is None:
            _, resp = req.next_chunk(num_retries=5)
        return resp["id"]

    def move(self, file_id: str, folder_id: str):
        """Move a file into another folder (nothing is deleted)."""
        f = self.svc.files().get(fileId=file_id, fields="parents", supportsAllDrives=True).execute(num_retries=3)
        self.svc.files().update(fileId=file_id, addParents=folder_id, removeParents=",".join(f.get("parents", [])),
                                fields="id", supportsAllDrives=True).execute(num_retries=3)

    def delete(self, file_id: str):
        self.svc.files().delete(fileId=file_id, supportsAllDrives=True).execute(num_retries=3)

    def write_json(self, folder_id: str, name: str, obj):
        body = io.BytesIO(json.dumps(obj, indent=1).encode())
        media = MediaIoBaseUpload(body, mimetype="application/json", resumable=False)
        r = self.svc.files().list(q=f"name = '{name}' and '{folder_id}' in parents and trashed = false",
                                  fields="files(id)", supportsAllDrives=True,
                                  includeItemsFromAllDrives=True).execute(num_retries=3)
        if r["files"]:
            self.svc.files().update(fileId=r["files"][0]["id"], media_body=media,
                                    supportsAllDrives=True).execute(num_retries=3)
        else:
            self.svc.files().create(body={"name": name, "parents": [folder_id]}, media_body=media,
                                    supportsAllDrives=True).execute(num_retries=3)


def send_email(to: str, subject: str, html: str):
    svc = _fresh("gmail", "v1", _creds("DFZ_DRIVE_REFRESH_TOKEN", DRIVE_SCOPES))
    msg = MIMEText(html, "html")
    msg["to"], msg["subject"] = to, subject
    svc.users().messages().send(userId="me", body={"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}).execute(num_retries=3)


# ---------------------------------------------------------------- YouTube

def safe_meta(meta: dict) -> dict:
    """Title/description/tags YouTube will accept: no < or >, title 1-100 chars, description under 5000 bytes."""
    import re as _re
    def clean(t):
        t = _re.sub(r"</?[A-Za-z][^<>]*>", "", str(t or ""))
        return _re.sub(r"\s*>\s*", " over ", _re.sub(r"\s*<\s*", " under ", t))
    m = dict(meta)
    title = _re.sub(r"\s+", " ", clean(m.get("title"))).strip()[:100].strip()
    m["title"] = title or "New video"
    desc = clean(m.get("description"))
    while len(desc.encode("utf-8")) > 4900:
        desc = desc[:-200]
    m["description"] = desc
    tags, seen, total = [], set(), 0          # YouTube's own count: tag length, +2 for quotes if it has a space,
    for t in m.get("tags") or []:             # +1 for the comma; the whole list must stay under 500
        t = _re.sub(r"[^\w\s'&.+-]", " ", clean(t), flags=_re.UNICODE)
        t = _re.sub(r"\s+", " ", t).strip()[:30].strip()
        cost = len(t) + (2 if " " in t else 0) + 1
        if t and t.lower() not in seen and total + cost <= 450:
            tags.append(t)
            seen.add(t.lower())
            total += cost
    m["tags"] = tags
    return m

class YouTube:
    def __init__(self):
        self._creds = _creds("DFZ_YT_REFRESH_TOKEN", YT_SCOPES)

    @property
    def svc(self):
        return _fresh("youtube", "v3", self._creds)

    def channel(self) -> dict:
        r = self.svc.channels().list(part="snippet,contentDetails", mine=True).execute(num_retries=3)
        return r["items"][0]

    def comment_threads(self, channel_id: str, page_token: str | None = None) -> dict:
        """One page (up to 100) of comment threads on all the channel's videos, newest first."""
        return self.svc.commentThreads().list(
            part="snippet,replies", allThreadsRelatedToChannelId=channel_id, maxResults=100,
            order="time", textFormat="plainText", pageToken=page_token).execute(num_retries=3)

    def thread_replies(self, parent_id: str) -> list[dict]:
        r = self.svc.comments().list(part="snippet", parentId=parent_id, maxResults=100,
                                     textFormat="plainText").execute(num_retries=3)
        return r.get("items", [])

    def reply(self, parent_id: str, text: str) -> str:
        r = self.svc.comments().insert(part="snippet", body={
            "snippet": {"parentId": parent_id, "textOriginal": text}}).execute(num_retries=2)
        return r["id"]

    def video_titles(self, ids: list[str]) -> dict[str, str]:
        out = {}
        for i in range(0, len(ids), 50):
            r = self.svc.videos().list(part="snippet", id=",".join(ids[i:i + 50])).execute(num_retries=3)
            out |= {v["id"]: v["snippet"]["title"] for v in r.get("items", [])}
        return out

    def top_titles(self, n: int = 12, scan: int = 150) -> list[str]:
        """Titles of the channel's most-viewed recent uploads (style examples for Gemini)."""
        uploads = self.channel()["contentDetails"]["relatedPlaylists"]["uploads"]
        ids, token = [], None
        while len(ids) < scan:
            r = self.svc.playlistItems().list(part="contentDetails", playlistId=uploads,
                                              maxResults=50, pageToken=token).execute(num_retries=3)
            ids += [i["contentDetails"]["videoId"] for i in r["items"]]
            token = r.get("nextPageToken")
            if not token:
                break
        vids = []
        for i in range(0, len(ids), 50):
            r = self.svc.videos().list(part="snippet,statistics", id=",".join(ids[i:i + 50])).execute(num_retries=3)
            vids += r["items"]
        vids.sort(key=lambda v: int(v["statistics"].get("viewCount", 0)), reverse=True)
        return [v["snippet"]["title"] for v in vids[:n]]

    def upload(self, path: str, meta: dict, publish_at_iso: str, category_id: str = "10",
               ai_disclosure: bool = False, notify: bool = True) -> str:
        meta = safe_meta(meta)                     # YouTube rejects < > and over-long titles
        body = {
            "snippet": {"title": meta["title"], "description": meta["description"],
                        "tags": meta["tags"], "categoryId": category_id},
            "status": {"privacyStatus": "private", "publishAt": publish_at_iso,
                       "selfDeclaredMadeForKids": False, "containsSyntheticMedia": ai_disclosure},
        }
        media = MediaFileUpload(path, chunksize=64 * 1024 * 1024, resumable=True, mimetype="video/mp4")
        req = self.svc.videos().insert(part="snippet,status", body=body, media_body=media,
                                       notifySubscribers=notify)
        resp = None
        while resp is None:
            _, resp = req.next_chunk(num_retries=5)
        return resp["id"]

    def set_thumbnail(self, video_id: str, jpg: str):
        self.svc.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(jpg, mimetype="image/jpeg")).execute(num_retries=3)

    def add_to_playlist(self, video_id: str, playlist_id: str):
        try:
            self.svc.playlistItems().insert(part="snippet", body={"snippet": {
                "playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}}).execute(num_retries=3)
        except Exception as e:
            if "alreadyExists" not in str(e):     # a retried request that already went through
                raise

    def views(self, video_ids: list[str]) -> dict[str, int]:
        out = {}
        for i in range(0, len(video_ids), 50):
            r = self.svc.videos().list(part="statistics", id=",".join(video_ids[i:i + 50])).execute(num_retries=3)
            out |= {v["id"]: int(v["statistics"].get("viewCount", 0)) for v in r["items"]}
        return out

    def ensure_playlist(self, title: str, description: str = "") -> str:
        """Find a playlist on the channel by title, or create it (public)."""
        token = None
        while True:
            r = self.svc.playlists().list(part="snippet", mine=True, maxResults=50, pageToken=token).execute(num_retries=3)
            for pl in r["items"]:
                if pl["snippet"]["title"].strip().lower() == title.strip().lower():
                    return pl["id"]
            token = r.get("nextPageToken")
            if not token:
                break
        return self.svc.playlists().insert(part="snippet,status", body={
            "snippet": {"title": title, "description": description},
            "status": {"privacyStatus": "public"}}).execute(num_retries=3)["id"]

    def processing_status(self, video_id: str) -> str:
        r = self.svc.videos().list(part="processingDetails,status", id=video_id).execute(num_retries=3)
        if not r["items"]:
            return "missing"
        return r["items"][0].get("processingDetails", {}).get("processingStatus", "unknown")
