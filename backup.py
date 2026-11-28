import copy
import io
import json
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import requests
import yt_dlp
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import (
    MediaFileUpload,
    MediaIoBaseDownload,
    MediaIoBaseUpload,
)


# ==========================================================
# CONFIGURATION
# ==========================================================

CLIENT_ID = os.environ["YT_CLIENT_ID"]
CLIENT_SECRET = os.environ["YT_CLIENT_SECRET"]
REFRESH_TOKEN = os.environ["YT_REFRESH_TOKEN"]

# The ID of your Google Drive backup folder (the part of the
# folder's URL after /folders/). Set it in Render's Environment.
ROOT_FOLDER_ID = os.environ["GOOGLE_DRIVE_FOLDER_ID"]

# Used only the first time, when channels.json doesn't exist yet.
# After that, edit channels.json in your Drive folder instead.
# Only list accounts that you own.
DEFAULT_CHANNELS = {"channels": ["@prosper.ricch"]}

CHANNELS_FILE = "channels.json"
STATE_FILE = "backup_state.json"
LOGS_FILE = "logs.json"

YOUTUBE_PRIVACY = "public"  # "public", "unlisted" or "private"

# ---- Pause rules (change these numbers to taste) ----------
# The script never posts sooner than MIN_GAP_HOURS after your last
# video, and never waits longer than MAX_GAP_HOURS between videos.
# In between, Gemini decides whether to post or wait.
MIN_GAP_HOURS = 20
MAX_GAP_HOURS = 72  # 3 days
# Scheduled runs don't start at the exact same minute every day, so the
# maximum gap is treated as reached this many hours early.
SCHEDULE_SLACK_HOURS = 3

# How many recent videos to analyse, and how many log entries to keep.
RECENT_VIDEOS = 15
MAX_LOG_ENTRIES = 365

# Gemini. Set GEMINI_API_KEY in Render. GEMINI_MODEL is optional; if it
# isn't set or fails, the models below are tried in order.
GEMINI_FALLBACK_MODELS = [
    "gemini-2.5-flash",
    "gemini-flash-latest",  # always points at the current flash model
    "gemini-3.5-flash",
]

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"

DEFAULT_STATE = {
    "next_channel_index": 0,
    "processed": {},    # account -> newest video ID backed up to Drive
    "youtube": {},      # TikTok video ID -> YouTube video ID
    "drive_files": {},  # TikTok video ID -> Drive file + caption info
    "last_post_at": None,
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

drive = None
youtube = None


class QuotaReached(Exception):
    """YouTube's daily upload limit has been reached."""


# ==========================================================
# SMALL HELPERS
# ==========================================================

def now_utc():
    return datetime.now(timezone.utc)


def to_iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def from_iso(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


# ==========================================================
# GOOGLE CONNECTION
# ==========================================================

def connect_google():
    """Connect to Drive and YouTube with one refresh token.

    No scopes are requested here on purpose. Google then issues a token
    with every permission you approved in the OAuth Playground, so adding
    more permissions later never breaks the login.
    """
    credentials = Credentials(
        token=None,
        refresh_token=REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
    )
    credentials.refresh(Request())

    drive_service = build(
        "drive", "v3", credentials=credentials, cache_discovery=False
    )
    youtube_service = build(
        "youtube", "v3", credentials=credentials, cache_discovery=False
    )
    return drive_service, youtube_service


# ==========================================================
# GOOGLE DRIVE FILE MANAGEMENT
# ==========================================================

def escape_query(value):
    """Escape a value for use inside a Drive query string."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def find_file(name, parent_id):
    """Find files with an exact name inside a Drive folder."""
    query = (
        f"name = '{escape_query(name)}' "
        f"and '{parent_id}' in parents "
        "and trashed = false"
    )
    results = drive.files().list(
        q=query,
        fields="files(id, name, mimeType)",
        pageSize=100,
    ).execute()
    return results.get("files", [])


def download_json(file_id):
    """Download a JSON file from Google Drive."""
    request = drive.files().get_media(fileId=file_id)
    buffer = io.BytesIO()
    downloader = MediaIoBaseDownload(buffer, request)

    done = False
    while not done:
        _, done = downloader.next_chunk()

    buffer.seek(0)
    return json.loads(buffer.read().decode("utf-8"))


def download_drive_file(file_id, dest_path):
    """Download any file from Google Drive to a local path."""
    request = drive.files().get_media(fileId=file_id)
    with open(dest_path, "wb") as f:
        downloader = MediaIoBaseDownload(
            f, request, chunksize=8 * 1024 * 1024
        )
        done = False
        while not done:
            _, done = downloader.next_chunk()


def upload_json(name, data, parent_id, existing_id=None):
    """Create or update a JSON file in Google Drive. Returns its ID."""
    content = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
    media = MediaIoBaseUpload(
        io.BytesIO(content), mimetype="application/json", resumable=False
    )

    if existing_id:
        drive.files().update(fileId=existing_id, media_body=media).execute()
        logging.info("Updated %s", name)
        return existing_id

    result = drive.files().create(
        body={"name": name, "parents": [parent_id]},
        media_body=media,
        fields="id",
    ).execute()
    logging.info("Created %s", name)
    return result["id"]


def load_or_create_json(name, default_data):
    """Load a JSON file from the root folder, or create it if missing."""
    files = find_file(name, ROOT_FOLDER_ID)

    if files:
        return download_json(files[0]["id"]), files[0]["id"]

    file_id = upload_json(name, default_data, ROOT_FOLDER_ID)
    return copy.deepcopy(default_data), file_id


def get_or_create_folder(name, parent_id):
    """Find an existing folder or create it."""
    for item in find_file(name, parent_id):
        if item["mimeType"] == "application/vnd.google-apps.folder":
            return item["id"]

    result = drive.files().create(
        body={
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        },
        fields="id",
    ).execute()

    logging.info("Created Drive folder: %s", name)
    return result["id"]


# ==========================================================
# CHANNEL MANAGEMENT
# ==========================================================

def normalize_username(username):
    """Convert a TikTok URL or username into @username."""
    username = username.strip()

    if "tiktok.com/@" in username:
        username = username.split("tiktok.com/@", 1)[1]
        username = username.split("/", 1)[0]
        username = username.split("?", 1)[0]

    username = username.lstrip("@")

    if not re.fullmatch(r"[A-Za-z0-9._]+", username):
        raise ValueError(f"Invalid TikTok username: {username}")

    return "@" + username


def load_channels():
    data, file_id = load_or_create_json(CHANNELS_FILE, DEFAULT_CHANNELS)

    channels = data.get("channels", [])
    if not isinstance(channels, list):
        raise ValueError("'channels' must be a JSON list")

    # Normalize and remove duplicates while preserving order.
    cleaned = []
    seen = set()
    for channel in channels:
        channel = normalize_username(channel)
        if channel.lower() not in seen:
            cleaned.append(channel)
            seen.add(channel.lower())

    if not cleaned:
        raise ValueError("No TikTok accounts configured in channels.json")

    return cleaned, file_id


# ==========================================================
# BACKUP HISTORY
# ==========================================================

def load_state():
    state, file_id = load_or_create_json(STATE_FILE, DEFAULT_STATE)
    state.setdefault("next_channel_index", 0)
    state.setdefault("processed", {})
    state.setdefault("youtube", {})
    state.setdefault("drive_files", {})
    state.setdefault("last_post_at", None)
    return state, file_id


def save_state(state, state_file_id):
    upload_json(STATE_FILE, state, ROOT_FOLDER_ID, state_file_id)


# ==========================================================
# TIKTOK
# ==========================================================

def get_latest_video(username):
    """Return the newest video ID and URL for a TikTok account."""
    profile_url = f"https://www.tiktok.com/{username}"

    options = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "playlist_items": "1",
        "skip_download": True,
        "ignoreerrors": True,
    }

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(profile_url, download=False)

    if not info:
        raise RuntimeError(f"Could not retrieve TikTok profile {username}")

    entries = info.get("entries")
    if entries is not None:
        entries = [entry for entry in entries if entry]
        if not entries:
            raise RuntimeError(f"No accessible videos found for {username}")
        video = entries[0]
    else:
        video = info

    video_id = video.get("id")
    if not video_id:
        raise RuntimeError(
            f"Could not determine the newest video ID for {username}"
        )

    video_url = video.get("url") or video.get("webpage_url")
    if not video_url or not video_url.startswith("http"):
        video_url = f"https://www.tiktok.com/{username}/video/{video_id}"

    return str(video_id), video_url


def download_video(video_url, directory):
    """Download a TikTok video. Returns (file path, video info)."""
    options = {
        "quiet": True,
        "no_warnings": True,
        "format": "best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "outtmpl": str(Path(directory) / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "retries": 3,
    }

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(video_url, download=True)

    candidates = [
        path
        for path in Path(directory).iterdir()
        if path.is_file() and not path.name.endswith((".part", ".ytdl"))
    ]

    if not candidates:
        raise RuntimeError("Video download failed")

    # Prefer an MP4 file if one exists.
    candidates.sort(key=lambda path: path.suffix.lower() != ".mp4")
    return candidates[0], info


# ==========================================================
# GOOGLE DRIVE VIDEO UPLOAD
# ==========================================================

def next_video_number(folder_id):
    """Choose the next number based on existing numbered videos."""
    files = []
    page_token = None

    while True:
        result = drive.files().list(
            q=f"'{folder_id}' in parents and trashed = false",
            fields="nextPageToken, files(name, mimeType)",
            pageSize=1000,
            pageToken=page_token,
        ).execute()

        files.extend(result.get("files", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break

    numbers = []
    for item in files:
        if item["mimeType"] == "application/vnd.google-apps.folder":
            continue
        match = re.fullmatch(r"(\d+)\.mp4", item["name"])
        if match:
            numbers.append(int(match.group(1)))

    return max(numbers, default=0) + 1


def upload_video(local_path, folder_id, number):
    """Upload a video to Drive with its sequential filename."""
    filename = f"{number:03d}.mp4"

    media = MediaFileUpload(
        str(local_path), mimetype="video/mp4", resumable=True
    )

    result = drive.files().create(
        body={"name": filename, "parents": [folder_id]},
        media_body=media,
        fields="id, name",
    ).execute()

    logging.info("Uploaded %s to Google Drive", result["name"])
    return result


# ==========================================================
# YOUTUBE UPLOAD
# ==========================================================

def upload_to_youtube(path, title, description, privacy=YOUTUBE_PRIVACY):
    """Upload a video file to your YouTube channel. Returns the video ID."""
    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(
        str(path),
        mimetype="video/mp4",
        resumable=True,
        chunksize=8 * 1024 * 1024,
    )

    request = youtube.videos().insert(
        part="snippet,status", body=body, media_body=media
    )

    try:
        response = None
        while response is None:
            _, response = request.next_chunk()
        return response["id"]
    except HttpError as e:
        if e.resp.status == 403 and (
            b"quotaExceeded" in e.content
            or b"uploadLimitExceeded" in e.content
        ):
            raise QuotaReached() from e
        raise


def build_youtube_text(info, username, video_url):
    """Make the YouTube title and description from the TikTok info."""
    caption = (info.get("description") or info.get("title") or "").strip()

    if caption:
        title = caption.splitlines()[0]
    else:
        title = f"{username} video"

    description = (
        f"{caption}\n\n"
        f"Originally posted on TikTok: {video_url}\n"
        f"Follow me on TikTok: https://www.tiktok.com/{username}"
    ).strip()

    return title, description


# ==========================================================
# YOUTUBE PERFORMANCE
# ==========================================================

def get_recent_uploads(limit=RECENT_VIDEOS):
    """Return your most recent uploads with their view/like/comment counts."""
    channel = youtube.channels().list(
        part="contentDetails", mine=True
    ).execute()
    items = channel.get("items", [])
    if not items:
        return []

    uploads_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]

    playlist = youtube.playlistItems().list(
        part="contentDetails", playlistId=uploads_id, maxResults=limit
    ).execute()
    video_ids = [
        item["contentDetails"]["videoId"] for item in playlist.get("items", [])
    ]
    if not video_ids:
        return []

    details = youtube.videos().list(
        part="snippet,statistics,status", id=",".join(video_ids)
    ).execute()

    moment = now_utc()
    videos = []
    for item in details.get("items", []):
        published = from_iso(item["snippet"]["publishedAt"])
        age_days = max((moment - published).total_seconds() / 86400, 0.04)
        stats = item.get("statistics", {})
        views = int(stats.get("viewCount", 0))

        videos.append({
            "video_id": item["id"],
            "title": item["snippet"].get("title", "")[:80],
            "published_at": to_iso(published),
            "age_days": round(age_days, 2),
            "privacy": item.get("status", {}).get("privacyStatus", ""),
            "views": views,
            "likes": int(stats.get("likeCount", 0)),
            "comments": int(stats.get("commentCount", 0)),
            "views_per_day": round(views / age_days, 1),
        })

    videos.sort(key=lambda v: v["published_at"], reverse=True)
    return videos


def last_post_time(videos, state):
    """When the most recent video went up (from YouTube or our own record)."""
    candidates = []

    if videos:
        candidates.append(from_iso(videos[0]["published_at"]))

    if state.get("last_post_at"):
        candidates.append(from_iso(state["last_post_at"]))

    return max(candidates) if candidates else None


# ==========================================================
# GEMINI
# ==========================================================

def parse_json_text(text):
    """Turn Gemini's reply into a Python object, tolerating code fences."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end == -1:
            raise
        return json.loads(text[start:end + 1])


def ask_gemini(prompt):
    """Send a prompt to Gemini and return its JSON answer."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set in Render")

    models = []
    for model in [os.environ.get("GEMINI_MODEL")] + GEMINI_FALLBACK_MODELS:
        if model and model not in models:
            models.append(model)

    last_error = None
    for model in models:
        try:
            response = requests.post(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent",
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                },
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "temperature": 0.3,
                        "responseMimeType": "application/json",
                    },
                },
                timeout=60,
            )
            if response.status_code != 200:
                raise RuntimeError(
                    f"HTTP {response.status_code}: {response.text[:200]}"
                )

            parts = response.json()["candidates"][0]["content"]["parts"]
            text = "".join(
                part.get("text", "") for part in parts if not part.get("thought")
            )
            return parse_json_text(text)
        except Exception as e:
            last_error = e
            logging.warning("Gemini model %s failed: %s", model, e)

    raise RuntimeError(f"Every Gemini model failed. Last error: {last_error}")


def analyze_with_gemini(videos, hours_since_last_post):
    """Ask Gemini how the channel is doing and whether to post today."""
    data = {
        "hours_since_last_post": (
            None if hours_since_last_post is None
            else round(hours_since_last_post, 1)
        ),
        "minimum_gap_hours": MIN_GAP_HOURS,
        "maximum_gap_hours": MAX_GAP_HOURS,
        "recent_videos_newest_first": videos,
    }

    prompt = (
        "You are advising the owner of a small YouTube channel that "
        "reposts short vertical videos from TikTok. The owner has noticed "
        "that posting every single day may not give each video enough time "
        "to be shown to viewers, and that leaving gaps sometimes helps.\n\n"
        "Guidelines:\n"
        "- Judge videos by views_per_day, not total views, because newer "
        "videos have had less time.\n"
        "- Ignore videos whose privacy is not 'public'.\n"
        "- Only answer 'wait' if the most recent public video still looks "
        "like it is gaining momentum, so a new post might compete with it. "
        "Otherwise answer 'post'.\n"
        "- The sample is small, so be modest about patterns.\n\n"
        "Data:\n" + json.dumps(data, indent=2) + "\n\n"
        "Reply with ONLY a JSON object in exactly this shape:\n"
        '{"decision": "post" or "wait", '
        '"reason": "one or two sentences", '
        '"top_performers": [{"video_id": "...", "title": "...", '
        '"why": "..."}], '
        '"recommendations": ["short, practical suggestion", "..."]}'
    )

    result = ask_gemini(prompt)

    decision = str(result.get("decision", "")).strip().lower()
    if decision not in ("post", "wait"):
        raise RuntimeError(f"Gemini gave an unusable decision: {decision!r}")

    return {
        "decision": decision,
        "reason": str(result.get("reason", ""))[:500],
        "top_performers": result.get("top_performers", [])[:5],
        "recommendations": result.get("recommendations", [])[:6],
    }


# ==========================================================
# DECIDE WHETHER TO POST TODAY
# ==========================================================

def decide_whether_to_post(state, entry):
    """Return "post" or "wait", and fill in today's log entry."""
    videos = None
    analysis = None

    # 1. Read your recent video performance.
    try:
        videos = get_recent_uploads()
        entry["videos"] = videos
        best = sorted(videos, key=lambda v: v["views_per_day"], reverse=True)
        entry["top_by_views_per_day"] = [
            {
                "video_id": v["video_id"],
                "title": v["title"],
                "views_per_day": v["views_per_day"],
                "views": v["views"],
            }
            for v in best[:3]
        ]
    except Exception as e:
        logging.exception("Could not read YouTube performance.")
        entry["errors"].append(f"YouTube stats: {e}")

    # 2. Work out how long it has been since the last post.
    last_post = last_post_time(videos, state)
    hours = None
    if last_post is not None:
        hours = (now_utc() - last_post).total_seconds() / 3600
    entry["hours_since_last_post"] = None if hours is None else round(hours, 1)

    # 3. Ask Gemini for analysis (only possible if we have video data).
    if videos:
        try:
            analysis = analyze_with_gemini(videos, hours)
            entry["ai_top_performers"] = analysis["top_performers"]
            entry["recommendations"] = analysis["recommendations"]
            entry["ai_decision"] = analysis["decision"]
            entry["ai_reason"] = analysis["reason"]
        except Exception as e:
            logging.exception("Gemini analysis failed.")
            entry["errors"].append(f"Gemini: {e}")

    # 4. Apply the rules.
    if hours is None:
        decision, source, reason = (
            "post", "rule",
            "No previous post found, so posting.",
        )
    elif hours < MIN_GAP_HOURS:
        decision, source, reason = (
            "wait", "rule",
            f"Only {hours:.1f}h since the last post "
            f"(minimum is {MIN_GAP_HOURS}h).",
        )
    elif hours >= MAX_GAP_HOURS - SCHEDULE_SLACK_HOURS:
        decision, source, reason = (
            "post", "rule",
            f"{hours:.1f}h since the last post, so the "
            f"{MAX_GAP_HOURS}h maximum gap has been reached.",
        )
    elif analysis is None:
        decision, source, reason = (
            "post", "fallback",
            "Gemini was unavailable, so posting as normal.",
        )
    else:
        decision, source, reason = (
            analysis["decision"], "ai", analysis["reason"],
        )

    entry["decision"] = decision
    entry["decision_source"] = source
    entry["reason"] = reason
    logging.info("Decision: %s (%s) - %s", decision, source, reason)
    return decision


# ==========================================================
# LOGS
# ==========================================================

def new_log_entry():
    return {
        "run_at": to_iso(now_utc()),
        "decision": None,
        "decision_source": None,
        "reason": None,
        "hours_since_last_post": None,
        "ai_decision": None,
        "ai_reason": None,
        "top_by_views_per_day": [],
        "ai_top_performers": [],
        "recommendations": [],
        "videos": [],
        "outcome": None,
        "posted": False,
        "errors": [],
    }


def save_log_entry(entry):
    """Add this run to logs.json. A failure here never stops posting."""
    try:
        data, file_id = load_or_create_json(LOGS_FILE, {"entries": []})
        entries = data.setdefault("entries", [])
        entries.append(entry)
        data["entries"] = entries[-MAX_LOG_ENTRIES:]
        upload_json(LOGS_FILE, data, ROOT_FOLDER_ID, file_id)
    except Exception:
        logging.exception("Could not save logs.json (posting is not affected).")


# ==========================================================
# PROCESS ONE ACCOUNT
# ==========================================================

def process_account(username, state, state_file_id):
    """Check one account. Returns "posted" or "uptodate".

    "posted" means a video was posted to YouTube (either a brand new
    video, or a backed-up video whose YouTube post had failed earlier).
    """
    key = username.lower()

    video_id, video_url = get_latest_video(username)
    logging.info("%s: newest video ID is %s", username, video_id)

    backed_up = state["processed"].get(key) == video_id
    on_youtube = video_id in state["youtube"]

    if backed_up and on_youtube:
        logging.info("%s: already backed up and posted. Nothing to do.",
                     username)
        return "uptodate"

    with tempfile.TemporaryDirectory() as temp_dir:
        if backed_up:
            # In Drive but never posted to YouTube: retry the YouTube post.
            logging.info("%s: backed up but not on YouTube. Retrying.",
                         username)
            record = state["drive_files"].get(video_id)

            if record:
                path = Path(temp_dir) / f"{video_id}.mp4"
                download_drive_file(record["file_id"], str(path))
                title = record["title"]
                description = record["description"]
            else:
                # Older backups have no Drive record, so fetch it again.
                path, info = download_video(video_url, temp_dir)
                title, description = build_youtube_text(
                    info, username, video_url
                )
        else:
            # New video: back it up to Drive first.
            logging.info("%s: new video found. Backing up.", username)
            folder_id = get_or_create_folder(
                username.lstrip("@"), ROOT_FOLDER_ID
            )
            path, info = download_video(video_url, temp_dir)
            number = next_video_number(folder_id)
            result = upload_video(path, folder_id, number)
            title, description = build_youtube_text(
                info, username, video_url
            )

            state["processed"][key] = video_id
            state["drive_files"][video_id] = {
                "file_id": result["id"],
                "title": title,
                "description": description,
            }
            save_state(state, state_file_id)
            logging.info("%s: backed up as %03d.mp4", username, number)

        yt_id = upload_to_youtube(path, title, description)
        state["youtube"][video_id] = yt_id
        save_state(state, state_file_id)
        logging.info("%s: posted to YouTube as %s", username, yt_id)

    return "posted"


def crawl_and_post(channels, state, state_file_id):
    """Check accounts in turn until one video is posted.

    Returns "posted", "nothing_new", "quota" or "all_failed".
    """
    total = len(channels)
    start = int(state.get("next_channel_index", 0)) % total
    failures = 0

    for offset in range(total):
        index = (start + offset) % total
        username = channels[index]
        logging.info("Checking %s (%d of %d)", username, offset + 1, total)

        try:
            result = process_account(username, state, state_file_id)
        except QuotaReached:
            logging.error(
                "YouTube's daily upload limit has been reached. "
                "Stopping for today."
            )
            return "quota"
        except Exception:
            failures += 1
            logging.exception(
                "%s failed. Moving on to the next account.", username
            )
            continue

        if result == "posted":
            state["next_channel_index"] = (index + 1) % total
            save_state(state, state_file_id)
            logging.info("Posted one video. Done for this run.")
            return "posted"

    logging.info(
        "No new videos found in any account (%d of %d failed).",
        failures,
        total,
    )
    return "all_failed" if failures == total else "nothing_new"


# ==========================================================
# DAILY RUN
# ==========================================================

def run_backup():
    global drive, youtube
    drive, youtube = connect_google()

    channels, _ = load_channels()
    state, state_file_id = load_state()

    entry = new_log_entry()

    try:
        decision = decide_whether_to_post(state, entry)
    except Exception as e:
        # Anything unexpected must never stop your uploads.
        logging.exception("Decision step failed. Posting as normal.")
        entry["errors"].append(f"Decision step: {e}")
        entry["decision"] = "post"
        entry["decision_source"] = "fallback"
        entry["reason"] = "Decision step failed, so posting as normal."
        decision = "post"

    if decision == "wait":
        entry["outcome"] = "paused"
        entry["posted"] = False
        save_log_entry(entry)
        logging.info("Paused today. Nothing was posted.")
        return

    status = crawl_and_post(channels, state, state_file_id)

    entry["outcome"] = status
    entry["posted"] = status == "posted"

    if status == "posted":
        state["last_post_at"] = to_iso(now_utc())
        try:
            save_state(state, state_file_id)
        except Exception:
            logging.exception("Could not save last_post_at.")

    save_log_entry(entry)

    if status == "all_failed":
        raise RuntimeError("Every account failed. Check the log above.")


if __name__ == "__main__":
    run_backup()
