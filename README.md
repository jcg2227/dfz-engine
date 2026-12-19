# DFZ Engine

Automatic videos for **Discipline Frequency Zone**, built from the `DFZ Library` folder in Google Drive and published to YouTube. Runs free on GitHub Actions.

## What happens every day (07:00 UTC, ~2 AM New York)
1. Looks at the publish schedule (every day; length per day in `config.yaml` — all 5 AM New York).
2. If the next slot in the coming 4 days is empty, it makes one video for it:
   - picks the workout type, and songs whose tempo fits it, ordered as a session
   - cuts your clips on the kick drum, 1080p, DFZ color grade
   - adds timer, section cards, now-playing, progress bar, intro/outro
   - YouTube loudness standard (-14 LUFS)
   - title / description / tags / thumbnail text (Gemini + scoring), chapters, tracklist, Spotify + Apple Music links
   - thumbnail
   - uploads to YouTube as **private, scheduled** (at least 36 h ahead), adds it to its playlist
3. Logs it in `DFZ Library/_engine/state.json` and emails jimmy@voralltech.com.
4. A week after each video goes public, records its views; title phrases that perform get preferred.
5. If anything fails, emails the error.

**To cancel a video:** delete it in YouTube Studio before it goes public. Otherwise there's nothing to do.

## Thumbnails (`DFZ Library/thumbnails`)
- Images here are **finished thumbnails** (your text, logo and year already on them). Used as they are, **at most 3 times each** (`thumbnails.max_uses`), fewest-used first, spread out.
- When all have been used 3 times, the engine makes its own from the best clip frame with focused wording (e.g. GYM MOTIVATION MUSIC) and **no year** — the year is only in the title.
- Optional subfolders `running`, `lifting`, `hiit`, `focus`: those thumbnails are used only for that workout type.
- Optional subfolder `backgrounds`: clean images with no text; the engine writes the wording on them instead of using a clip frame.

## Settings
Everything lives in `config.yaml` (edit it on GitHub, Save/Commit): days and lengths, publish time, themes, BPM ranges, keywords, links, colors, email.

## Manual run
GitHub → **Actions** → **DFZ Engine** → **Run workflow**. Leave blank to fill the next empty slot; tick *dry_run* to test without uploading.

## Secrets (GitHub → Settings → Secrets and variables → Actions)
| Name | What |
|---|---|
| `GOOGLE_CLIENT_ID` | "DFZ Engine" OAuth client (Vorall Google Cloud project `dfz-engine`) |
| `GOOGLE_CLIENT_SECRET` | same client |
| `DFZ_DRIVE_REFRESH_TOKEN` | jimmy@voralltech.com — Drive + Gmail send |
| `DFZ_YT_REFRESH_TOKEN` | signed in with the Discipline Frequency Zone channel selected |
| `GEMINI_API_KEY` | Gemini API key (free tier) |

Tokens were created with the OAuth Playground (developers.google.com/oauthplayground) using the DFZ Engine client. The OAuth app is *Internal* to voralltech.com, so tokens don't expire.

## Test on a computer
```
pip install -r requirements.txt   # needs ffmpeg
python -m dfz.main --local /path/to/library --dry-run --count 1 --max-seconds 120
```
