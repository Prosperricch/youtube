import os
import tempfile
from flask import Flask, request, jsonify
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

app = Flask(__name__)
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def get_credentials():
    creds = Credentials(
        None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        scopes=SCOPES,
    )
    creds.refresh(Request())
    return creds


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
    if request.headers.get("X-API-Key") != os.environ.get("API_KEY"):
        return jsonify(error="unauthorized"), 401

    video = request.files.get("video")
    if not video:
        return jsonify(error="send a file in the 'video' field"), 400

    body = {
        "snippet": {
            "title": request.form.get("title", "Untitled"),
            "description": request.form.get("description", ""),
        },
        "status": {"privacyStatus": request.form.get("privacy", "private")},
    }

    with tempfile.NamedTemporaryFile(suffix=".mp4") as tmp:
        video.save(tmp.name)
        youtube = build("youtube", "v3", credentials=get_credentials())
        media = MediaFileUpload(tmp.name, resumable=True)
        result = youtube.videos().insert(
            part="snippet,status", body=body, media_body=media
        ).execute()

    return jsonify(video_id=result["id"])
