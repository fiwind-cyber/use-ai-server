import re
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import BoundedSemaphore
from urllib.parse import parse_qs, urlsplit

from flask import Flask, Response, request, stream_with_context

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8192

MAX_BYTES = 50 * 1024 * 1024
download_slot = BoundedSemaphore(1)

PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Public Video Downloader</title>
</head>
<body>
  <main>
    <h1>Public Video Downloader</h1>
    <p>Download a public Instagram or Facebook video you have permission to save.</p>
    <form action="/download" method="post">
      <label for="url">Video URL</label>
      <input id="url" name="url" type="url" maxlength="2048" required>
      <button type="submit">Download MP4</button>
    </form>
    <p>Use a direct link to a video post or reel. Maximum file size: 50 MiB.</p>
  </main>
</body>
</html>
"""


def canonical_url(raw):
    """Accept known post formats and rebuild the URL sent to the downloader."""
    if len(raw) > 2048:
        raise ValueError("URL is too long.")

    url = urlsplit(raw.strip())
    if url.scheme != "https":
        raise ValueError("Use an HTTPS URL.")

    if url.netloc.lower() in {"instagram.com", "www.instagram.com"}:
        match = re.fullmatch(
            r"/(p|reel|tv)/([A-Za-z0-9_-]{1,100})/?", url.path
        )
        if match:
            kind, shortcode = match.groups()
            return f"https://www.instagram.com/{kind}/{shortcode}/"

    if url.netloc.lower() in {
        "facebook.com", "www.facebook.com", "m.facebook.com"
    }:
        match = re.fullmatch(r"/(reel|videos)/([0-9]{1,30})/?", url.path)
        if match:
            kind, video_id = match.groups()
            return f"https://www.facebook.com/{kind}/{video_id}/"

        match = re.fullmatch(
            r"/([A-Za-z0-9._-]{1,100})/videos/([0-9]{1,30})/?",
            url.path,
        )
        if match:
            page, video_id = match.groups()
            return f"https://www.facebook.com/{page}/videos/{video_id}/"

        if url.path.rstrip("/") == "/watch":
            ids = parse_qs(url.query).get("v", [])
            if len(ids) == 1 and re.fullmatch(r"[0-9]{1,30}", ids[0]):
                return f"https://www.facebook.com/watch/?v={ids[0]}"

    raise ValueError("Use a direct Instagram post/reel or Facebook video/reel URL.")


def error(message, status):
    return Response(message + "\n", status=status, mimetype="text/plain")


@app.get("/")
def index():
    return PAGE


@app.post("/download")
def download():
    try:
        url = canonical_url(request.form.get("url", ""))
    except ValueError:
        return error("Enter a supported HTTPS video URL.", 400)

    if not download_slot.acquire(blocking=False):
        return error("Another download is running. Try again shortly.", 429)

    workspace = None
    streaming = False

    def cleanup():
        try:
            if workspace is not None:
                workspace.cleanup()
        finally:
            download_slot.release()

    try:
        workspace = tempfile.TemporaryDirectory(prefix="public-video-")
        video = Path(workspace.name) / "video.mp4"
        command = [
            sys.executable, "-m", "yt_dlp",
            "--ignore-config",
            "--no-cache-dir",
            "--no-playlist",
            "--playlist-items", "1",
            "--socket-timeout", "10",
            "--retries", "1",
            "--max-filesize", str(MAX_BYTES),
            # Direct MP4 with audio already included; no FFmpeg merge.
            "--format", "b[ext=mp4][protocol=https]",
            "--output", str(video),
            "--", url,
        ]

        try:
            result = subprocess.run(
                command, capture_output=True, timeout=90, check=False
            )
        except subprocess.TimeoutExpired:
            return error("The download timed out.", 504)

        if result.returncode != 0 or not video.is_file():
            return error(
                "No downloadable MP4 was returned. Check that the link "
                "opens without signing in and points to a video under 50 MiB.",
                502,
            )

        size = video.stat().st_size
        if size > MAX_BYTES:
            return error("The video exceeds the 50 MiB limit.", 413)
        if size == 0:
            return error("The platform returned an empty file.", 502)

        def chunks():
            with video.open("rb") as handle:
                while chunk := handle.read(64 * 1024):
                    yield chunk

        response = Response(
            stream_with_context(chunks()),
            mimetype="video/mp4",
            headers={
                "Content-Disposition": 'attachment; filename="video.mp4"',
                "Content-Length": str(size),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
        response.call_on_close(cleanup)
        streaming = True
        return response
    finally:
        if not streaming:
            cleanup()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000, debug=False)
