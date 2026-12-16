"""Daily comment replies for the channel.

Once a day:
  1. read comment threads on all the channel's videos, newest first
  2. keep the ones with no reply from the channel yet, back to `backlog_months`
  3. Gemini (free tier) sorts each one: reply / skip (spam, links, insults, unclear)
     / flag (business offers, complaints, copyright -> emailed to you, never answered)
  4. post short, natural replies in the viewer's language, up to `max_per_day`
New comments come first because the list is newest-first; the backlog is cleared
a little every day until it's done. Nothing here can stop a video from being made.
"""
from __future__ import annotations

import datetime as dt
import re

from .metadata import _gemini

PROMPT = """You manage YouTube comments for "{channel}": original dark techno / phonk workout
music for the gym, running and focus. The owner wants viewers to feel seen and to come back.

For each comment decide:
- "reply": a genuine viewer comment (praise, how they used the music, a question about the
  music, a song request, a feeling). Write the reply.
- "skip": spam, bots, links, self-promotion, insults, hate, nonsense, or anything you're unsure about.
- "flag": business/collab/sponsorship offers, complaints, copyright or licensing questions,
  anything the owner should handle personally. Do NOT reply to these.

Reply rules:
- Same language as the comment. Short: 4 to 20 words. One emoji at most.
- Sound like a real person who makes the music, warm and confident. No corporate tone.
- Answer what they said; ask a light question back only sometimes.
- Never include links, never ask them to subscribe, never mention AI.
- Never promise future changes or content ("I'll make it faster next time"); for feedback, thank them.
- Vary the openings: don't start most replies with "Appreciate", "Thanks" or "Glad".
- Every reply must be different from the others and from these recent ones: {recent}
- For questions you can't answer (track names, downloads), say the music is on Spotify and
  Apple Music under Discipline Frequency Zone.

Return JSON: {{"items": [{{"id": "...", "action": "reply|skip|flag", "reply": "...", "why": "..."}}]}}

COMMENTS:
{comments}
"""


def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def run(yt, cfg: dict, state: dict, dry_run: bool = False) -> dict:
    ccfg = cfg.get("comments", {})
    if not ccfg.get("enabled", True):
        return {}
    cs = state.setdefault("comments", {"handled": [], "recent_replies": []})
    tz = cfg["schedule"]["timezone"]
    today = dt.datetime.now(dt.timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo(tz)).date().isoformat()
    days = ccfg.get("days")              # e.g. ["Mon", "Thu"]; empty = every day
    now_local = dt.datetime.now(dt.timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo(tz))
    if days and now_local.strftime("%a") not in days and not dry_run:
        print(f"[comments] replies run on {', '.join(days)} only")
        return {}
    if cs.get("last_day") == today and not dry_run:
        print("[comments] already done today")
        return {}
    limit = int(ccfg.get("max_per_day", 50))
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30 * int(ccfg.get("backlog_months", 12)))
    handled = set(cs["handled"])

    me = yt.channel()["id"]
    todo, page, pages = [], None, 0
    while len(todo) < limit * 2 and pages < int(ccfg.get("max_pages", 40)):
        r = yt.comment_threads(me, page)
        pages += 1
        old = False
        for th in r.get("items", []):
            top = th["snippet"]["topLevelComment"]["snippet"]
            when = dt.datetime.fromisoformat(top["publishedAt"].replace("Z", "+00:00"))
            if when < cutoff:
                old = True
                break
            if th["id"] in handled or top.get("authorChannelId", {}).get("value") == me:
                continue
            replies = th.get("replies", {}).get("comments", [])
            if th["snippet"].get("totalReplyCount", 0) > len(replies):
                replies = yt.thread_replies(th["id"])
            if any(c["snippet"].get("authorChannelId", {}).get("value") == me for c in replies):
                handled.add(th["id"])      # already answered by the channel
                continue
            text = (top.get("textDisplay") or "").strip()
            if not text:
                continue
            todo.append({"id": th["id"], "video": th["snippet"].get("videoId", ""), "text": text[:500]})
        page = r.get("nextPageToken")
        if old or not page:
            break
    if not todo:
        print("[comments] nothing new to answer")
        cs["last_day"] = today
        return {}

    titles = yt.video_titles(sorted({t["video"] for t in todo if t["video"]}))
    replied, flagged, skipped = [], [], 0
    recent = cs["recent_replies"][-40:]
    for i in range(0, len(todo), 10):
        if len(replied) >= limit:
            break
        batch = todo[i:i + 10]
        listing = "\n".join(f'- id={c["id"]} | video="{titles.get(c["video"], "")}" | comment="{c["text"]}"'
                            for c in batch)
        out = _gemini(PROMPT.format(channel=cfg["channel"]["name"], recent=recent, comments=listing),
                      cfg["gemini"]["model"])
        if not out:
            print("[comments] Gemini unavailable today; trying again tomorrow")
            break
        by_id = {c["id"]: c for c in batch}
        for it in out.get("items", []):
            c = by_id.get(it.get("id"))
            if not c:
                continue
            act, text = it.get("action"), (it.get("reply") or "").strip()
            if act == "flag":
                flagged.append(c | {"why": it.get("why", ""), "title": titles.get(c["video"], "")})
                handled.add(c["id"])
                continue
            bad = (not text or len(text) > 300 or re.search(r"https?://|www\.|\.com\b", text, re.I)
                   or _norm(text) in {_norm(x) for x in cs["recent_replies"][-300:]})
            if act != "reply" or bad:
                skipped += 1
                handled.add(c["id"])
                continue
            if len(replied) >= limit:
                break
            if dry_run:
                print(f"[comments] would reply to: {c['text'][:70]!r} -> {text!r}")
            else:
                try:
                    yt.reply(c["id"], text)
                except Exception as e:
                    print(f"[comments] reply failed ({e}); will retry another day")
                    continue
            replied.append((c["text"], text))
            cs["recent_replies"].append(text)
            recent.append(text)
            handled.add(c["id"])

    if not dry_run:
        cs["handled"] = sorted(handled)[-20000:]
        cs["recent_replies"] = cs["recent_replies"][-300:]
        cs["last_day"] = today
    print(f"[comments] replied {len(replied)}, flagged {len(flagged)} for you, skipped {skipped}")
    return {"replied": replied, "flagged": flagged, "skipped": skipped}


def email_html(res: dict) -> str:
    if not res or not res.get("flagged"):
        return ""
    rows = "".join(
        f"<li><b>{c['title']}</b><br>“{c['text']}”<br><i>{c['why']}</i> — "
        f"<a href='https://www.youtube.com/watch?v={c['video']}&lc={c['id']}'>open</a></li>"
        for c in res["flagged"])
    return f"<p>These comments need you (the bot did not answer them):</p><ul>{rows}</ul>"
