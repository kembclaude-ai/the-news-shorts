"""
The News Shorts — Daily Automation
Fetches latest story from Notion → Creates video in Descript → Uploads to YouTube
"""

import os
import json
import time
import datetime
import urllib.request
import urllib.parse
import urllib.error
import tempfile
import sys


# ── Config from environment variables ─────────────────────────────────────────
NOTION_TOKEN      = os.environ["NOTION_TOKEN"]
NOTION_ROOT_PAGE  = os.environ.get("NOTION_ROOT_PAGE", "36f9025378d380718e2bcc492d19b8a8")
DESCRIPT_TOKEN    = os.environ["DESCRIPT_TOKEN"]
YT_CLIENT_ID      = os.environ["YT_CLIENT_ID"]
YT_CLIENT_SECRET  = os.environ["YT_CLIENT_SECRET"]
YT_REFRESH_TOKEN  = os.environ["YT_REFRESH_TOKEN"]
STORY_INDEX       = int(os.environ.get("STORY_INDEX", "0"))  # 0=first story, 1=second, etc.


# ── Helpers ────────────────────────────────────────────────────────────────────

def http_json(url, method="GET", data=None, headers=None):
    """Make an HTTP request and return parsed JSON."""
    if headers is None:
        headers = {}
    if data and isinstance(data, dict):
        data = json.dumps(data).encode()
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())


def http_get_bytes(url, headers=None):
    """Download binary content from a URL."""
    if headers is None:
        headers = {}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req) as resp:
        return resp.read()


# ── Notion ─────────────────────────────────────────────────────────────────────

def notion_headers():
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }


def get_latest_notion_page():
    """
    Navigate The News Shorts → current year → current month → latest date page.
    Returns (page_id, page_title, page_content_blocks).
    """
    today = datetime.date.today()
    date_str = today.strftime("%Y-%m-%d")

    # Search for today's page directly
    search_data = {
        "query": date_str,
        "filter": {"value": "page", "property": "object"},
        "sort": {"direction": "descending", "timestamp": "last_edited_time"},
        "page_size": 5,
    }
    result = http_json(
        "https://api.notion.com/v1/search",
        method="POST",
        data=search_data,
        headers=notion_headers(),
    )

    pages = result.get("results", [])
    if not pages:
        raise RuntimeError(f"No Notion page found for {date_str}")

    # Pick the page whose title matches today's date
    target = None
    for p in pages:
        title_parts = p.get("properties", {}).get("title", {}).get("title", [])
        title = "".join(t.get("plain_text", "") for t in title_parts)
        if date_str in title or date_str in p.get("url", ""):
            target = p
            break

    if not target:
        target = pages[0]  # fallback to most recent

    page_id = target["id"]
    title_parts = target.get("properties", {}).get("title", {}).get("title", [])
    page_title = "".join(t.get("plain_text", "") for t in title_parts)

    # Fetch page blocks
    blocks = []
    cursor = None
    while True:
        url = f"https://api.notion.com/v1/blocks/{page_id}/children?page_size=100"
        if cursor:
            url += f"&start_cursor={cursor}"
        resp = http_json(url, headers=notion_headers())
        blocks.extend(resp.get("results", []))
        if not resp.get("has_more"):
            break
        cursor = resp.get("next_cursor")

    return page_id, page_title, blocks


def extract_stories(blocks):
    """
    Parse Notion blocks into structured story dicts.
    Each story has: headline, script, source_url, description.
    """
    stories = []
    current_story = None
    current_section = None
    buffer = []

    def flush():
        if current_story and current_section and buffer:
            current_story[current_section] = " ".join(buffer).strip()

    for block in blocks:
        btype = block.get("type", "")
        rich = block.get(btype, {}).get("rich_text", [])
        text = "".join(r.get("plain_text", "") for r in rich).strip()

        if btype == "heading_2" and "STORY" in text.upper():
            flush()
            if current_story:
                stories.append(current_story)
            current_story = {"headline": "", "script": "", "source_url": "", "description": ""}
            current_section = None
            buffer = []

        elif current_story is not None:
            if btype == "heading_3" or (btype == "paragraph" and text.startswith("**Headline")):
                flush(); buffer = []; current_section = "headline"
            elif "Video Script" in text or "🎬" in text:
                flush(); buffer = []; current_section = "script"
            elif "Source URL" in text or "🔗" in text:
                flush(); buffer = []; current_section = "source_url"
            elif "Caption" in text or "Description" in text:
                flush(); buffer = []; current_section = "description"
            elif text and current_section:
                # Strip markdown formatting
                clean = text.replace("**", "").replace("> ", "").replace("`", "")
                buffer.append(clean)
            # Also grab URLs from link objects
            for r in rich:
                href = r.get("href") or r.get("text", {}).get("link", {}).get("url", "")
                if href and current_section == "source_url" and href.startswith("http"):
                    current_story["source_url"] = href

    flush()
    if current_story:
        stories.append(current_story)

    return stories


# ── Descript ───────────────────────────────────────────────────────────────────

def descript_headers():
    # Token format: dx_bearer_XXX:dx_secret_XXX — use bearer part
    bearer = DESCRIPT_TOKEN.split(":")[0].replace("dx_bearer_", "")
    return {
        "Authorization": f"Bearer {DESCRIPT_TOKEN}",
        "Content-Type": "application/json",
    }


def descript_api(path, method="GET", data=None):
    url = f"https://api.descript.com/v2{path}"
    headers = descript_headers()
    body = None
    if data:
        body = json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())


def wait_for_descript_job(job_id, timeout=600):
    """Poll until a Descript job completes. Returns result dict."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        # List jobs to check status — Descript doesn't have a get_job endpoint
        resp = descript_api("/jobs")
        jobs = resp.get("data", [])
        for job in jobs:
            if job.get("job_id") == job_id:
                state = job.get("job_state")
                if state == "stopped":
                    result = job.get("result", {})
                    if result.get("status") == "error":
                        raise RuntimeError(f"Descript job failed: {result}")
                    return result
                elif state == "cancelled":
                    raise RuntimeError("Descript job was cancelled")
        time.sleep(15)
    raise TimeoutError(f"Descript job {job_id} timed out after {timeout}s")


def create_descript_video(story, project_name):
    """Create a new Descript project, add voice + visuals, publish, return download URL."""
    print(f"[Descript] Creating project: {project_name}")

    script = story["script"]
    headline = story["headline"]

    # 1. Create project via agent
    payload = {
        "project_name": project_name,
        "prompt": f"""Create a 30-second vertical short video (9:16 aspect ratio) with the following spoken narration.
Use a male AI voice — well-paced, serious news tone. Generate the TTS audio.
Add bold text overlays for key lines. Add dramatic news-style background music at 20% volume.
Add relevant stock footage for each scene with Ken Burns animations.
Keep total duration under 40 seconds.

Title card at start: "{headline}"

Script:
{script}

Source in the comments below!"""
    }

    resp = descript_api("/mcp/agent", method="POST", data=payload)
    job_id = resp.get("job_id")
    project_id = resp.get("project_id")

    if not job_id or not project_id:
        raise RuntimeError(f"Unexpected Descript response: {resp}")

    print(f"[Descript] Agent job {job_id} running...")
    wait_for_descript_job(job_id)

    # 2. Publish to get download URL
    print(f"[Descript] Publishing project {project_id}...")
    pub_resp = descript_api(f"/projects/{project_id}/publish", method="POST", data={"media_type": "Video", "resolution": "1080p"})
    pub_job_id = pub_resp.get("job_id")

    result = wait_for_descript_job(pub_job_id)
    download_url = result.get("download_url")
    share_url = result.get("share_url")

    if not download_url:
        raise RuntimeError("Descript publish did not return a download_url")

    print(f"[Descript] Video ready: {share_url}")
    return download_url, share_url, project_id


def download_video(download_url):
    """Download the MP4 to a temp file. Returns file path."""
    print("[Download] Fetching video...")
    data = http_get_bytes(download_url)
    tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
    tmp.write(data)
    tmp.close()
    print(f"[Download] Saved to {tmp.name} ({len(data)//1024} KB)")
    return tmp.name


# ── YouTube OAuth ──────────────────────────────────────────────────────────────

def get_youtube_access_token():
    """Use refresh token to get a fresh access token."""
    data = urllib.parse.urlencode({
        "client_id": YT_CLIENT_ID,
        "client_secret": YT_CLIENT_SECRET,
        "refresh_token": YT_REFRESH_TOKEN,
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data, method="POST")
    with urllib.request.urlopen(req) as resp:
        tokens = json.loads(resp.read())
    access_token = tokens.get("access_token")
    if not access_token:
        raise RuntimeError(f"Failed to get access token: {tokens}")
    print("[YouTube] Got access token.")
    return access_token


# ── YouTube Upload ─────────────────────────────────────────────────────────────

def upload_to_youtube(video_path, story, access_token):
    """Upload video to YouTube. Returns video ID."""
    today = datetime.date.today().strftime("%Y-%m-%d")
    title = story["headline"][:100]  # YouTube title limit
    description = f"""{story.get('description', '')}

#NewsShorts #TheNewsShorts #BreakingNews #TechNews #DailyNews"""

    # Step 1: Initiate resumable upload
    metadata = {
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": "25",  # News & Politics
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
        },
    }

    init_url = (
        "https://www.googleapis.com/upload/youtube/v3/videos"
        "?uploadType=resumable&part=snippet,status"
    )
    init_headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "X-Upload-Content-Type": "video/mp4",
    }
    body = json.dumps(metadata).encode()
    req = urllib.request.Request(init_url, data=body, headers=init_headers, method="POST")

    with urllib.request.urlopen(req) as resp:
        upload_url = resp.headers.get("Location")

    if not upload_url:
        raise RuntimeError("YouTube did not return upload URL")

    print(f"[YouTube] Upload URL obtained. Uploading video...")

    # Step 2: Upload the file
    with open(video_path, "rb") as f:
        video_data = f.read()

    upload_req = urllib.request.Request(
        upload_url,
        data=video_data,
        headers={"Content-Type": "video/mp4"},
        method="PUT",
    )
    with urllib.request.urlopen(upload_req) as resp:
        result = json.loads(resp.read())

    video_id = result.get("id")
    if not video_id:
        raise RuntimeError(f"Upload failed: {result}")

    print(f"[YouTube] Uploaded! Video ID: {video_id}")
    return video_id


def post_pinned_comment(video_id, source_url, access_token):
    """Post a comment with the source URL and pin it."""
    comment_text = f"🔗 Source: {source_url}"

    # Post comment
    comment_data = {
        "snippet": {
            "videoId": video_id,
            "topLevelComment": {
                "snippet": {"textOriginal": comment_text}
            },
        }
    }
    resp = http_json(
        "https://www.googleapis.com/youtube/v3/commentThreads?part=snippet",
        method="POST",
        data=comment_data,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
    )
    comment_id = resp.get("id")
    print(f"[YouTube] Comment posted: {comment_id}")

    # Pin it
    pin_data = {"id": comment_id, "snippet": {"moderationStatus": "published"}}
    try:
        http_json(
            f"https://www.googleapis.com/youtube/v3/comments?part=snippet",
            method="PUT",
            data={"id": comment_id, "snippet": {"textOriginal": comment_text}},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
        )
        print("[YouTube] Comment pinned.")
    except Exception as e:
        print(f"[YouTube] Could not pin comment (manual pin needed): {e}")

    return comment_id


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    today = datetime.date.today().strftime("%Y-%m-%d")
    print(f"\n{'='*60}")
    print(f"  The News Shorts — {today}")
    print(f"{'='*60}\n")

    # 1. Fetch Notion
    print("[Notion] Fetching latest page...")
    page_id, page_title, blocks = get_latest_notion_page()
    print(f"[Notion] Page: {page_title}")

    stories = extract_stories(blocks)
    if not stories:
        raise RuntimeError("No stories found in Notion page")

    print(f"[Notion] Found {len(stories)} stories. Processing story #{STORY_INDEX + 1}.")
    story = stories[STORY_INDEX]
    print(f"[Notion] Headline: {story['headline'][:80]}...")

    # 2. Create Descript video
    project_name = f"The News Shorts — {today} — Story {STORY_INDEX + 1}"
    download_url, share_url, project_id = create_descript_video(story, project_name)

    # 3. Download video
    video_path = download_video(download_url)

    # 4. YouTube upload
    print("[YouTube] Getting access token...")
    access_token = get_youtube_access_token()

    video_id = upload_to_youtube(video_path, story, access_token)
    yt_url = f"https://www.youtube.com/watch?v={video_id}"
    print(f"[YouTube] Published: {yt_url}")

    # 5. Post + pin source comment
    if story.get("source_url"):
        post_pinned_comment(video_id, story["source_url"], access_token)

    # Cleanup
    os.unlink(video_path)

    print(f"\n✅ Done! YouTube: {yt_url}")
    print(f"   Descript: {share_url}")
    return {"video_id": video_id, "youtube_url": yt_url, "descript_share": share_url}


if __name__ == "__main__":
    main()
