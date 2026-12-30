"""First-frame Seedance jobs. Only a fresh, budgeted --submit can create a video."""

import base64
from decimal import Decimal, InvalidOperation
import hashlib
import http.client
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import time
import uuid

if __package__:
    from .runway_adapter import validate_video, write_state
else:
    from runway_adapter import validate_video, write_state


def request(method, path, *, body=None, request_id=None, output=None):
    headers = {"Authorization": "Bearer " + os.environ["DEFTROUTER_API_KEY"]}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if request_id:
        headers["Idempotency-Key"] = request_id
    conn = http.client.HTTPSConnection("api.deftrouter.com", timeout=120)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            raise ValueError(f"Deftrouter returned HTTP {response.status}. Check Task Logs before retrying.")
        if output is not None:
            with output.open("xb") as stream:
                shutil.copyfileobj(response, stream)
            if response.length:
                raise ValueError("Video download interrupted. Resume the saved task.")
            return
        data = json.load(response, parse_float=Decimal)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object from Deftrouter")
        return data
    except (http.client.HTTPException, OSError, UnicodeError) as exc:
        raise ValueError("Request interrupted. Check Task Logs and recover with --resume-task.") from exc
    finally:
        conn.close()


def payload_for(root, folder):
    job = json.loads((folder / "video-job.json").read_text(encoding="utf-8"))
    if job.get("status") != "prepared" or not job.get("input_image"):
        raise ValueError("Attach a first frame to the project before generation")
    frame = (root / job["input_image"]).resolve()
    mime = mimetypes.guess_type(frame.name)[0]
    if frame.parent != (root / "assets").resolve() or mime not in {"image/png", "image/jpeg", "image/webp"}:
        raise ValueError("Expected a project frame in assets (PNG, JPEG or WebP)")
    encoded = base64.b64encode(frame.read_bytes()).decode("ascii")
    return {
        "model": "seedance-2.0-mini",
        "prompt": job["prompt"],
        "duration": job["duration_seconds"],
        "resolution": "720p",
        "generate_audio": False,
        "frame_images": [{
            "frame_type": "first_frame",
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{encoded}"},
        }],
    }


def check_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Check the video ID in Task Logs and use --resume-task")
    return value


def generate(root: Path, *, submit=False, max_usd=None, resume_task=None):
    folder = root / "video" / "seedance"
    state = folder / "deftrouter-task.json"
    output = root / "assets" / "generated-video-seedance.mp4"
    if not submit and resume_task is None:
        payload = payload_for(root, folder)
        return {"mode": "dry-run", "provider": "seedance",
                "request": {**payload, "frame_images": ["<local first frame>"]}}

    key = os.environ.get("DEFTROUTER_API_KEY", "")
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("Set DEFTROUTER_API_KEY locally")
    if not shutil.which("ffprobe"):
        raise ValueError("Install ffprobe before requesting video")
    saved = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    task_id = saved.get("task_id")
    if resume_task is not None:
        if task_id and task_id != resume_task:
            raise ValueError("Project already tracks a different video ID")
        task_id = check_id(resume_task)
        saved.update(task_id=task_id, status="pending")
        write_state(state, saved)
    elif task_id and saved.get("body_sha256"):
        current = json.dumps(payload_for(root, folder), ensure_ascii=False).encode("utf-8")
        if hashlib.sha256(current).hexdigest() != saved["body_sha256"]:
            raise ValueError("Project inputs changed. Recover the original with --resume-task or use a new project.")
    elif not task_id:
        if state.exists():
            raise ValueError("Submission outcome unknown. Check Task Logs and use --resume-task ID.")
        try:
            limit = Decimal(max_usd or "0")
        except InvalidOperation:
            raise ValueError("Invalid --max-usd") from None
        if not limit.is_finite() or limit <= 0:
            raise ValueError("Set a positive --max-usd for a new submission")
        body = json.dumps(payload_for(root, folder), ensure_ascii=False).encode("utf-8")
        usd = request("POST", "/v1/videos/quote", body=body).get("usd")
        if type(usd) not in (Decimal, int) or not Decimal(usd).is_finite() or usd <= 0:
            raise ValueError("Missing or invalid USD quote")
        if usd > limit:
            raise ValueError(f"Quote USD {usd} exceeds --max-usd {limit}")
        saved = {"status": "submitting", "quoted_usd": str(usd), "request_id": str(uuid.uuid4()),
                 "body_sha256": hashlib.sha256(body).hexdigest()}
        # Reserve before the one paid POST, even across concurrent invocations.
        with state.open("x", encoding="utf-8") as stream:
            json.dump(saved, stream)
            stream.flush()
            os.fsync(stream.fileno())
        created = request("POST", "/v1/videos", body=body, request_id=saved["request_id"])
        task_id = check_id(created.get("id"))
        saved.update(task_id=task_id, status="pending")
        write_state(state, saved)

    path = "/v1/videos/" + check_id(task_id)
    if saved.get("status") == "completed" and output.is_file():
        validate_video(output)
        return saved
    for _ in range(60):
        status = request("GET", path).get("status")
        if status == "completed":
            break
        if status not in ("queued", "in_progress"):
            raise ValueError("Video failed or returned an unknown status. Check the saved task ID.")
        time.sleep(10)
    else:
        raise ValueError("Polling timed out. Resume the saved task with --resume-task " + task_id)

    partial = output.with_suffix(f".{uuid.uuid4()}.part")
    try:
        request("GET", path + "/content", output=partial)
        media = validate_video(partial)
        partial.replace(output)
    finally:
        partial.unlink(missing_ok=True)
    saved.update(status="completed", media=media)
    write_state(state, saved)
    return saved
