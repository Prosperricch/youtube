import logging
import os
import tempfile
import threading

from flask import Flask, jsonify, request
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

app = Flask(__name__)
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

run_lock = threading.Lock()


def get_credentials():
    creds = Credentials(
        None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        scopes=SCOPES,
    )
    creds.refresh(Request())  # fails here if the credentials are wrong
    return creds


def authorized():
    key = os.environ.get("API_KEY")
    return bool(key) and request.headers.get("X-API-Key") == key


@app.get("/")
def home():
    return "youtube automation is running"


@app.get("/check")
def check():
    try:
        get_credentials()
        return jsonify(status="credentials valid")
    except Exception as e:
        return jsonify(status="error", detail=str(e)), 500


@app.post("/upload")
def upload():
    if not authorized():
        return jsonify(error="unauthorized"), 401

    video = request.files.get("video")
    if not video:
        return jsonify(error="send a file in the 'video' field"), 400

    body = {
        "snippet": {
            "title": request.form.get("title", "Untitled"),
            "description": request.form.get("description", ""),
        },
        "status": {
            "privacyStatus": request.form.get("privacy", "private"),
            "selfDeclaredMadeForKids": False,
        },
    }

    with tempfile.NamedTemporaryFile(suffix=".mp4") as tmp:
        video.save(tmp.name)
        youtube = build("youtube", "v3", credentials=get_credentials())
        media = MediaFileUpload(tmp.name, resumable=True)
        result = youtube.videos().insert(
            part="snippet,status", body=body, media_body=media
        ).execute()

    return jsonify(video_id=result["id"])


@app.post("/run")
def run():
    """Run the TikTok -> Drive -> YouTube backup once.

    The request stays open until the run finishes, which keeps Render's
    free instance awake. A scheduler may report a timeout; the run still
    completes on the server. Check Render's Logs tab for the result.
    """
    if not authorized():
        return jsonify(error="unauthorized"), 401

    if not run_lock.acquire(blocking=False):
        return jsonify(status="already running"), 409

    try:
        import backup  # imported here so a missing variable shows as an error

        backup.run_backup()
        return jsonify(status="done")
    except Exception as e:
        logging.exception("Run failed")
        return jsonify(status="error", detail=str(e)), 500
    finally:
        run_lock.release()
