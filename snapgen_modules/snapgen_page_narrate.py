# -*- coding: utf-8 -*-
"""เล่าภาพ — script + narration audio → finished picture video, one button.

Drop a story file (.docx/.txt) and its narration audio, press เริ่ม.  The
pipeline runs in order and every stage is saved, so stopping, closing the
program or a failure can always continue with the same button:

1. วิเคราะห์บท    GPT builds a Context (characters, places, era, style) in this
                  story's own GPT history.  A team Context next to the script
                  (<script>.tidmunz-context.json) is reused instead.
2. ฟังเสียง       local Whisper turns the narration into timestamped sentences.
3. รูปตัวละคร    one reference image per character (refs/<name>.png).  Drop
                  your own file with the same name to replace it.
4. วางแผนฉาก     GPT picks scenes ~3 minutes at a time from the timestamped
                  sentences, naming the characters in every scene.
5. สร้างรูปฉาก    one image per scene with the references of its characters.
6. ตัดต่อ        FFmpeg: slow zoom/pan per image, crossfades, narration audio,
                  optional subtitles → MP4.

Everything lives in EXPORT_ROOT/เล่าภาพ/<script name>/.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk


def _track_visible_job(state, kind, number, phase):
    with state["lock"]:
        tasks = state.setdefault("visible_jobs", {}).setdefault(kind, {})
        if phase is None:
            tasks.pop(number, None)
        else:
            tasks[number] = phase
        # A queued/retried/completed shot cannot inherit another UUID's
        # generation percentage. It must be reported afresh by its own API.
        if kind == "videos":
            state.setdefault("clip_generation_pct_by_scene", {}).pop(number, None)


def _video_job_progress_line(number, percent=None):
    """One visible Auto row, with genuine per-shot provider progress only."""
    if percent is None:
        return f"วิดีโอ · ช็อต {number} · กำลังทำงาน · รอเปอร์เซ็นต์จาก API"
    if isinstance(percent, bool):
        return f"วิดีโอ · ช็อต {number} · กำลังทำงาน · รอเปอร์เซ็นต์จาก API"
    try:
        value = float(percent)
    except (TypeError, ValueError, OverflowError):
        return f"วิดีโอ · ช็อต {number} · กำลังทำงาน · รอเปอร์เซ็นต์จาก API"
    if not math.isfinite(value) or not 0 <= value <= 100:
        return f"วิดีโอ · ช็อต {number} · กำลังทำงาน · รอเปอร์เซ็นต์จาก API"
    return f"วิดีโอ · ช็อต {number} · กำลังทำงาน · {int(value)}%"


def story_history_seed_document(context, full_story: str, selected_part: str):
    """Return the stable story-history fingerprint and UTF-8 attachment text."""
    context_text = json.dumps(context or {}, ensure_ascii=False)
    selected_part = selected_part or ""
    full_story = full_story or ""
    if full_story and re.sub(r"\s+", "", full_story) != re.sub(r"\s+", "", selected_part):
        body = ("CONTEXT:\n" + context_text + "\n\nFULL STORY (ทั้งเรื่อง):\n" + full_story
                + "\n\nช่วงที่ต้องทำในงานนี้:\n" + selected_part)
    else:
        body = "CONTEXT:\n" + context_text + "\n\nFULL STORY:\n" + selected_part
    signature = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return signature, body


def story_history_seed_messages(context, full_story: str, selected_part: str,
                                fragment_chars: int = 3000):
    """Build bounded fallback messages for browsers that cannot attach a file."""
    signature, body = story_history_seed_document(context, full_story, selected_part)
    fragment_chars = max(500, int(fragment_chars))
    fragments = [body[pos:pos + fragment_chars]
                 for pos in range(0, len(body), fragment_chars)] or [""]
    total = len(fragments)
    messages = [
        (f"ข้อมูลบทและ Context ของเรื่องนี้ ส่วน {index}/{total}\n"
         "เก็บข้อความส่วนนี้ต่อเนื่องกับส่วนอื่นในประวัติเดียวกัน "
         f"และตอบสั้นๆ ว่า OK {index}/{total} เท่านั้น\n\n{fragment}")
        for index, fragment in enumerate(fragments, 1)
    ]
    return signature, messages


try:
    from .snapgen_credit_guard import image_billing, image_response_items, record_image_billing, credit_consent_required, credit_warning_text
except ImportError:
    from snapgen_credit_guard import image_billing, image_response_items, record_image_billing, credit_consent_required, credit_warning_text
try:
    from .snapgen_seedance_video import (MODELS as SEEDANCE_MODELS, DURATIONS as SEEDANCE_DURATIONS,
                                         auto_clip_settings, scene_references)
except ImportError:
    try:
        from snapgen_seedance_video import (MODELS as SEEDANCE_MODELS, DURATIONS as SEEDANCE_DURATIONS,
                                            auto_clip_settings, scene_references)
    except ImportError:
        # Narration mode does not need the separate Video Auto/Seedance helpers.
        SEEDANCE_MODELS = {}
        SEEDANCE_DURATIONS = {}
try:
    from . import snapgen_prices
except ImportError:
    try:
        import snapgen_prices
    except ImportError:
        snapgen_prices = None  # the price line is only information: the page works without it

MOTIONS = ("zoom_in", "zoom_out", "pan_left", "pan_right")
SIZES = {"16:9": (1920, 1080), "9:16": (1080, 1920)}
AUTO_VIDEO_SIZES = {"16:9": (1920, 1080), "9:16": (1080, 1920)}
SIZES_2K = {"16:9": (2560, 1440), "9:16": (1440, 2560)}


def _snapgen_api_key_value(page_env, runtime_env) -> str:
    """Read the current SnapGen key, preferring page state over stale runtime state."""
    for environment in (page_env, runtime_env):
        try:
            keyvar = environment.get("api_key_var")
            value = str(keyvar.get() if keyvar is not None and hasattr(keyvar, "get") else "").strip()
        except Exception:
            value = ""
        if value:
            return value
    return ""


def narrate_video_size(project):
    """Keep Narrate exports at 1080p regardless of source-image resolution."""
    aspect = project.get("aspect", "16:9")
    return SIZES.get(aspect, SIZES["16:9"])


FPS = 25
CROSSFADE = 0.5
PLAN_WINDOW = 180.0  # seconds of narration planned per GPT request
IMAGE_COUNTS = ("36", "49", "64", "81")  # full storyboard grids (6x6 ... 9x9); ChatGPT allows ~120 images a day
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Heavy work (FFmpeg, Whisper) runs below normal priority so the PC stays usable.
LOW_PRIORITY = NO_WINDOW | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
_ENCODER_CACHE: dict = {}
SNAPGEN_IMAGE_URL = "https://api.snapgen.ai/uapi/v1/imagen/gpt-image-2.5-lower"
SNAPGEN_HISTORY_URL = "https://api.snapgen.ai/uapi/v1/history/"
SNAPGEN_USER_AGENT = "TidmunzStudio/1.0"
COMFYUI_URL = os.environ.get("SNAPGEN_COMFYUI_URL", "")
GPT_WEB_LABEL = "GPT Web (Chrome เดิม)"
SNAPGEN_LABEL = "SnapGen API · GPT Image 2.5 Lower"
QWEN_LABEL = "Qwen 2.1 (ComfyUI ในเครื่อง)"
PER_STAGE_LABEL = "เลือกแยกตามขั้น (ถามครั้งละหัวข้อ)"
IMAGE_PROVIDER_LABELS = {"gpt_web": GPT_WEB_LABEL, "snapgen": SNAPGEN_LABEL,
                         "qwen": QWEN_LABEL, "per_stage": PER_STAGE_LABEL}
VIDEO_AUTO_SCENE_PROVIDER_LABELS = {"gpt_web": GPT_WEB_LABEL,
                                  "snapgen": SNAPGEN_LABEL + " · พร้อมกันสูงสุด 5 งาน"}
VIDEO_AUTO_IMAGE_PROVIDER_LABELS = {
    "gpt_web": GPT_WEB_LABEL,
    "snapgen": SNAPGEN_LABEL,
}
VIDEO_AUTO_IMAGE_PROVIDER_MENU_LABELS = dict(VIDEO_AUTO_IMAGE_PROVIDER_LABELS)


def normalize_video_auto_storyboard_provider(provider):
    return provider if isinstance(provider, str) and provider in VIDEO_AUTO_IMAGE_PROVIDER_LABELS else "snapgen"


UPSCALE_LABELS = {
    "qwen": "Qwen 2.1 (เติมรายละเอียด)",
    "realesrgan": "AI Upscale (เร็ว · คงหน้าเดิม)",
    "realesrgan_x2": "Real-ESRGAN x2 (อัปสเกลภาพ)",
    "nomos": "Nomos2 HQ (เน้นพื้นผิว)",
}
UPSCALE_MODELS = {
    "realesrgan": "realesr-general-x4v3.pth",
    "realesrgan_x2": "RealESRGAN_x2plus.pth",
    "nomos": "4xNomos2_hq_dat2.pth",
}


class ImageProviderError(RuntimeError):
    """Stop paid image requests instead of automatically submitting another job."""


def snapgen_temporarily_unavailable(error):
    """Only auto-fallback when SnapGen explicitly rejected the job as unavailable."""
    text = str(error).casefold()
    return any(marker in text for marker in (
        "model_under_maintenance",
        "experiencing high traffic",
        "high traffic right now",
        "service is temporarily unavailable",
        "service temporarily unavailable",
    ))


def video_slots_for_auto(selected_slot, available_slots, maximum=3):
    """Unique real GUI/API Slots for concurrent video jobs, preference first.

    A distinct Slot/receipt is required for each in-flight paid request.  Do
    not invent a third Slot when the core exposes only two.
    """
    try:
        count = int(available_slots)
        chosen = int(selected_slot)
        limit = int(maximum)
    except (TypeError, ValueError, OverflowError):
        return ()
    if count < 1 or not 0 <= chosen < count or limit < 1:
        return ()
    return tuple([chosen] + [i for i in range(count) if i != chosen])[:limit]


def snapgen_terminal_zero_credit_capacity(history):
    """Only a terminal, zero-credit provider receipt can unlock a capacity retry."""
    if not isinstance(history, dict) or str(history.get("status")) != "3":
        return False
    if "used_credit" not in history:
        return False
    try:
        if float(history["used_credit"]) != 0.0:
            return False
    except (ValueError, TypeError, OverflowError):
        return False
    error = str(history.get("error_message") or "").casefold()
    if "moderat" in error or "content polic" in error or "violat" in error:
        return False
    return any(piece in error for piece in (
        "high traffic", "too many requests", "rate limit",
        "service temporarily unavailable", "model_under_maintenance",
    ))


def gpt_image_prompt_not_delivered(error):
    """A narrowly classified GPT delivery rejection; unknown outcomes must not be replayed."""
    text = str(error).casefold()
    return ("prompt was not confirmed in the conversation" in text
            or "no message reached the chat" in text)


def _non_video_scene_references(scene, refs, same_person, limit=4):
    """Keep the picture-story character/ghost references when batching GPT scenes."""
    shown = list(scene.get("characters") or [])
    shown += [
        same_person[name]["person"] for name in list(shown)
        if name in same_person and same_person[name].get("person")
        and same_person[name]["person"] not in shown
    ]
    return [refs[name] for name in shown if name in refs][:limit]


def _run_image_jobs(jobs, work, completed, check_stop, max_workers=5):
    """Bound in-flight requests; drain submitted jobs before raising."""
    remaining = iter(jobs)
    pending = {}
    failure = None
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="snapgen-scene") as pool:
        while True:
            if failure is None:
                try:
                    check_stop()
                except Exception as exc:
                    failure = exc
            while failure is None and len(pending) < max_workers:
                try:
                    check_stop()
                except Exception as exc:
                    failure = exc
                    break
                try:
                    job = next(remaining)
                except StopIteration:
                    break
                pending[pool.submit(work, job)] = job
            if not pending:
                break
            done, _ = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            for future in done:
                job = pending.pop(future)
                try:
                    result, error = future.result(), None
                except Exception as exc:
                    result, error = None, exc
                    if failure is None:
                        failure = exc
                try:
                    completed(job, result, error)
                except Exception as exc:
                    if failure is None:
                        failure = exc
    if failure is not None:
        raise failure


def _multipart(fields: dict, files: list[tuple[str, str, bytes]]) -> tuple[bytes, str]:
    boundary = "----Tidmunz" + str(time.time_ns())
    chunks = []
    for key, value in fields.items():
        chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n"
                       f"{value}\r\n").encode("utf-8"))
    for key, filename, data in files:
        mime = {".png": "image/png", ".webp": "image/webp"}.get(Path(filename).suffix.lower(), "image/jpeg")
        chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"; filename=\"{Path(filename).name}\"\r\n"
                       f"Content-Type: {mime}\r\n\r\n").encode("utf-8"))
        chunks.extend((data, b"\r\n"))
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), boundary


def _image_result(value):
    if isinstance(value, dict):
        for key in ("b64_json", "base64_data", "image_base64", "generate_result", "file_download_url", "image_url", "media_url", "url", "image"):
            item = value.get(key)
            found = _image_result(item)
            if found:
                return found
        for key in ("data", "images", "result", "urls", "output", "generated_image", "generated_images"):
            found = _image_result(value.get(key))
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _image_result(item)
            if found:
                return found
    elif isinstance(value, str):
        text = value.strip()
        if text.startswith(("https://", "http://", "data:image/")):
            return text
        if len(text) > 256 and re.fullmatch(r"[A-Za-z0-9+/=]+", text):
            return text
    return None


def _save_image_result(result, target: Path, api_key: str = "") -> str:
    if result.startswith("data:image/"):
        _, encoded = result.split(",", 1)
        target.write_bytes(base64.b64decode(encoded))
    elif result.startswith(("https://", "http://")):
        # Generated images can be hosted on a separate CDN; never forward the account key there.
        headers = {"User-Agent": SNAPGEN_USER_AGENT}
        if api_key and urllib.parse.urlparse(result).hostname == "api.snapgen.ai":
            headers["x-api-key"] = api_key
        request = urllib.request.Request(result, headers=headers)
        with urllib.request.urlopen(request, timeout=180) as response:
            target.write_bytes(response.read())
    else:
        target.write_bytes(base64.b64decode(result))
    return str(target)


def snapgen_image(prompt: str, refs: list[str], output_dir: str, name: str,
                  aspect: str, api_key: str, on_credit=None, confirm_resubmit=None) -> str:
    """Submit GPT Image 2.5 Lower as multipart, then follow its SnapGen history UUID."""
    if not api_key:
        raise RuntimeError("ใส่ SnapGen API key ใน ตั้งค่า > SnapGen API ก่อน")

    allowed_aspects = {"1:1", "16:9", "9:16", "4:3", "3:4", "21:9", "3:2", "2:3"}
    if aspect not in allowed_aspects:
        raise RuntimeError(f"GPT Image 2.5 Lower ไม่รองรับสัดส่วน {aspect}")

    references = []
    for raw_path in refs:
        path = Path(raw_path)
        if not path.is_file():
            continue
        data = path.read_bytes()
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif data.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            mime = "image/webp"
        else:
            import io
            from PIL import Image, ImageOps
            try:
                with Image.open(io.BytesIO(data)) as source:
                    image = ImageOps.exif_transpose(source)
                    alpha = image.mode in ("RGBA", "LA") or "transparency" in image.info
                    image = image.convert("RGBA" if alpha else "RGB")
                    mime = "image/webp" if alpha else "image/jpeg"
                    buffer = io.BytesIO()
                    image.save(buffer, "WEBP" if alpha else "JPEG", quality=90)
                    data = buffer.getvalue()
            except Exception as exc:
                raise RuntimeError(f"ไฟล์อ้างอิงไม่ใช่รูปภาพที่รองรับ: {path.name}") from exc
        if len(data) > 10 * 1024 * 1024:
            raise RuntimeError(f"รูปอ้างอิง {path.name} เกินขนาดสูงสุด 10 MB")
        suffix = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}[mime]
        references.append(("files", f"reference_{len(references) + 1:02d}{suffix}", data))
    if len(references) > 10:
        raise RuntimeError(f"GPT Image 2.5 Lower รับรูปอ้างอิงได้สูงสุด 10 รูป (ได้รับ {len(references)})")

    import hashlib
    ref_hashes = [hashlib.sha256(data).hexdigest() for _field, _filename, data in references]
    fingerprint = hashlib.sha256(
        json.dumps([prompt, aspect, ref_hashes], ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    receipt = Path(output_dir) / f".{name}_snapgen_lower_{fingerprint[:16]}.json"
    try:
        previous = json.loads(receipt.read_text(encoding="utf-8")) if receipt.is_file() else {}
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"{name}: ใบรับรองงาน SnapGen อ่านไม่ได้ — ตรวจ History ก่อนส่งใหม่") from exc
    job_uuid = previous.get("uuid")
    if previous and not job_uuid:
        if not callable(confirm_resubmit) or not confirm_resubmit(name):
            raise RuntimeError(f"{name}: งาน SnapGen ก่อนหน้าไม่มี UUID — ตรวจ History ก่อนยืนยันส่งใหม่; ยังไม่ส่ง API ซ้ำ")
        receipt.unlink(missing_ok=True)
        previous = {}

    def remember(uuid=None):
        # Keep only the service UUID; never write the prompt, reference bytes, or API key.
        record = {"uuid": str(uuid)} if uuid else {"submitted": True}
        temporary = receipt.with_suffix(".tmp")
        temporary.write_text(json.dumps(record), encoding="utf-8")
        temporary.replace(receipt)

    def read_json(response):
        return json.loads(response.read().decode("utf-8", "replace"))

    def status_code(payload):
        return str((payload or {}).get("status") or "").strip().lower()

    task = None
    if not job_uuid:
        body, boundary = _multipart(
            {"prompt": prompt, "aspect_ratio": aspect}, references
        )
        request = urllib.request.Request(
            SNAPGEN_IMAGE_URL, data=body, method="POST",
            headers={"x-api-key": api_key, "User-Agent": SNAPGEN_USER_AGENT,
                     "Accept": "application/json",
                     "Content-Type": f"multipart/form-data; boundary={boundary}"}
        )
        remember()  # An ambiguous POST must never be repeated silently.
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                task = read_json(response)
        except urllib.error.HTTPError as exc:
            code = getattr(exc, "code", None)
            detail = exc.read().decode("utf-8", "replace").strip()[:500]
            # SnapGen reports a model disabled for maintenance as HTTP 503.
            # It rejected the request before creating a task, so unlike an
            # ambiguous gateway timeout this must not leave a paid-job receipt.
            explicit_maintenance = False
            try:
                error = (json.loads(detail) or {}).get("error") or {}
                explicit_maintenance = str(error.get("code") or "").upper() == "MODEL_UNDER_MAINTENANCE"
            except (TypeError, ValueError):
                pass
            if (code and 400 <= code < 500 and code != 408) or explicit_maintenance:
                receipt.unlink(missing_ok=True)
            raise RuntimeError(
                f"SnapGen GPT Image 2.5 Lower HTTP {code or 'ขัดข้อง'}: {detail}"
            ) from exc
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise RuntimeError(
                "SnapGen GPT Image 2.5 Lower: ส่งคำขอแล้วแต่ยังไม่ได้ UUID — "
                "ตรวจ SnapGen History ก่อนส่งซ้ำ"
            ) from exc
        if not isinstance(task, dict):
            raise RuntimeError("SnapGen ตอบกลับไม่ใช่ JSON object — ตรวจ History ก่อนส่งซ้ำ")
        job_uuid = task.get("uuid") or task.get("conversion_uuid")
        if job_uuid:
            remember(job_uuid)

    last_reported = [None]

    def report_credit(payload):
        if not on_credit or not isinstance(payload, dict):
            return
        record = image_billing(payload, job_uuid)
        if (record.get("used_credit") is not None
                or status_code(payload) in {"2", "completed", "complete", "successful", "succeeded"}):
            if record != last_reported[0]:
                last_reported[0] = record
                on_credit(record)

    result = _image_result(task)
    if result:
        report_credit(task)
    else:
        status = status_code(task)
        if status in {"3", "failed", "error"}:
            receipt.unlink(missing_ok=True)
            raise RuntimeError(str(task.get("error_message") or task.get("status_desc") or
                                   "SnapGen สร้างภาพไม่สำเร็จ"))
        if not job_uuid:
            raise RuntimeError(
                "SnapGen รับคำขอแล้วแต่ไม่ได้ส่ง UUID กลับมา — ตรวจ SnapGen History ก่อนส่งซ้ำ"
            )

        poll_errors = 0
        for _ in range(240):
            request = urllib.request.Request(
                SNAPGEN_HISTORY_URL + urllib.parse.quote(str(job_uuid), safe=""),
                headers={"x-api-key": api_key, "User-Agent": SNAPGEN_USER_AGENT,
                         "Accept": "application/json"}
            )
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    task = read_json(response)
                poll_errors = 0
            except urllib.error.HTTPError as exc:
                code = getattr(exc, "code", None)
                detail = exc.read().decode("utf-8", "replace").strip()[:300]
                if code in (401, 403, 404):
                    raise RuntimeError(
                        f"SnapGen History HTTP {code} สำหรับ UUID {job_uuid}: {detail}"
                    ) from exc
                poll_errors += 1
                if poll_errors >= 3:
                    raise RuntimeError(f"ดึง SnapGen History {job_uuid} ไม่สำเร็จ: HTTP {code}") from exc
                time.sleep(5)
                continue
            except (OSError, ValueError, http.client.HTTPException) as exc:
                poll_errors += 1
                if poll_errors >= 3:
                    raise RuntimeError(
                        f"ดึง SnapGen History {job_uuid} ไม่สำเร็จ — กดทำต่อเพื่ออ่านงานเดิม; ไม่ยิงใหม่"
                    ) from exc
                time.sleep(5)
                continue
            if not isinstance(task, dict):
                poll_errors += 1
                if poll_errors >= 3:
                    raise RuntimeError(f"SnapGen History {job_uuid} ตอบกลับไม่ใช่ JSON object")
                time.sleep(5)
                continue

            report_credit(task)
            status = status_code(task)
            if status in {"2", "completed", "complete", "successful", "succeeded"}:
                result = _image_result(task)
                break
            if status in {"3", "failed", "error"}:
                receipt.unlink(missing_ok=True)
                raise RuntimeError(str(task.get("error_message") or task.get("status_desc") or
                                       "SnapGen สร้างภาพไม่สำเร็จ"))
            time.sleep(5)

        if not result:
            status = status_code(task)
            if status not in {"2", "completed", "complete", "successful", "succeeded"}:
                raise RuntimeError(
                    f"SnapGen ยังประมวลผลไม่เสร็จ (UUID: {job_uuid}) — กดทำต่อเพื่ออ่าน History เดิม"
                )
            raise RuntimeError(
                f"SnapGen History {job_uuid} สำเร็จแต่ยังไม่มีไฟล์ภาพ — ตรวจ History ก่อนทำต่อ"
            )

    target = Path(output_dir) / f"{name}_snapgen.png"
    result_path = _save_image_result(result, target, api_key)
    receipt.unlink(missing_ok=True)
    return result_path

def _comfy_json(path: str, payload=None, base: str | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request((base or COMFYUI_URL) + path, data=data,
        headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def _comfy_ready(base: str) -> bool:
    try:
        _comfy_json("/system_stats", base=base)
        return True
    except Exception:
        return False


def _qwen21_base():
    bases = ([COMFYUI_URL] if COMFYUI_URL else []) + [f"http://127.0.0.1:{p}" for p in (8191, 8188, 8189, 8190)]

    def compatible(url):
        try:
            return bool(_comfy_json("/object_info/TextEncodeQwenImage21", base=url).get("TextEncodeQwenImage21"))
        except Exception:
            return False

    base = next((url for url in dict.fromkeys(bases) if compatible(url)), None)
    if not base:
        runtime = Path("C:/ComfyUI-qwen2k")
        python = Path("C:/ComfyUI/.venv/Scripts/python.exe")
        launcher = runtime / "run_snapgen_qwen.py"
        if launcher.is_file() and python.is_file():
            log_dir = runtime / "snapgen_logs"
            log_dir.mkdir(exist_ok=True)
            with (log_dir / "server.log").open("ab") as log:
                subprocess.Popen([str(python), "-B", str(launcher)], cwd=str(runtime),
                                 stdout=log, stderr=log, creationflags=NO_WINDOW)
            for _ in range(60):
                if compatible("http://127.0.0.1:8191"):
                    base = "http://127.0.0.1:8191"
                    break
                time.sleep(1)
        if not base:
            raise RuntimeError("ยังเปิด runtime Qwen Image 2.1 ไม่สำเร็จ — ต้องมี TextEncodeQwenImage21")

    return base


def qwen_generate_image(prompt: str, refs: list[str], output_dir: str, name: str,
                        aspect: str, high_res: bool = False) -> str:
    """Generate from fresh noise with optional individual identity/layout references."""
    import io
    from PIL import Image
    if len(refs) > 16:
        raise ImageProviderError("Qwen รับเรฟได้สูงสุด 16 รูป — หยุดเพื่อไม่ให้เรฟตกหล่น")
    missing = [str(p) for p in refs if not Path(p).is_file()]
    if missing:
        raise ImageProviderError("ไม่พบไฟล์เรฟ Qwen: " + ", ".join(Path(p).name for p in missing))
    base = _qwen21_base()
    sizes = ({"16:9": (2560, 1440), "9:16": (1440, 2560), "1:1": (2048, 2048)} if high_res else
             {"16:9": (1536, 864), "9:16": (864, 1536), "1:1": (1024, 1024)})
    width, height = sizes.get(aspect, sizes["1:1"])

    def upload(data, filename):
        body, boundary = _multipart({"type": "input"}, [("image", filename, data)])
        request = urllib.request.Request(base + "/upload/image", data=body,
                                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)["name"]

    canvas = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(canvas, format="PNG")
    blank = upload(canvas.getvalue(), f"qwen_canvas_{width}x{height}.png")
    nodes = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "qwen_image_2.1_int8_convrot.safetensors", "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_8b_int8_convrot.safetensors", "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "qwen_image_2.1_vae_bf16.safetensors"}},
        "4": {"class_type": "LoadImage", "inputs": {"image": blank}},
        "6": {"class_type": "VAEEncode", "inputs": {"pixels": ["4", 0], "vae": ["3", 0]}},
        "7": {"class_type": "TextEncodeQwenImage21", "inputs": {
            "clip": ["2", 0], "vae": ["3", 0], "prompt": prompt,
            "negative_prompt": "wrong identity, mixed faces, distorted anatomy, extra limbs, blurry, text, watermark",
            "resolution": 1024}},
        "10": {"class_type": "QwenImage21Cache", "inputs": {"model": ["1", 0], "device": "auto", "dtype": "default"}},
        "12": {"class_type": "KSampler", "inputs": {"model": ["10", 0], "positive": ["7", 0], "negative": ["7", 1],
            "latent_image": ["6", 0], "seed": time.time_ns() % 2147483647, "steps": 20, "cfg": 1.0,
            "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
        "13": {"class_type": "VAEDecode", "inputs": {"samples": ["12", 0], "vae": ["3", 0]}},
        "14": {"class_type": "SaveImage", "inputs": {"images": ["13", 0], "filename_prefix": "tidmunz_narrate_qwen/" + name}},
    }
    for i, path in enumerate(refs, 1):
        with Image.open(path) as image:
            image = image.convert("RGB")
            image.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
            data = io.BytesIO()
            image.save(data, format="PNG")
        filename = upload(data.getvalue(), Path(path).name)
        node_id = str(20 + i)
        nodes[node_id] = {"class_type": "LoadImage", "inputs": {"image": filename}}
        nodes["7"]["inputs"][f"images.image_{i}"] = [node_id, 0]
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    return _run_comfy_2k(base, nodes, output_dir, name, "_qwen")


def qwen_image_to_image_2k(source: str, refs: list[str], prompt: str,
                           aspect: str, output_dir: str, name: str) -> str:
    base = _qwen21_base()

    def upload(path):
        body, boundary = _multipart({"type": "input"}, [("image", str(path), Path(path).read_bytes())])
        request = urllib.request.Request(base + "/upload/image", data=body,
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(request, timeout=60) as response:
            return str(json.load(response)["name"])

    width, height = {"16:9": (2560, 1440), "9:16": (1440, 2560), "1:1": (2048, 2048)}.get(aspect, (2048, 2048))
    reference_paths = [p for p in refs if Path(p).is_file()]
    if len(reference_paths) > 15:
        raise RuntimeError("Qwen 2.1 รับรูปต้นฉบับและเรฟได้รวม 16 รูป — หยุดเพื่อไม่ให้เรฟตกหล่น")
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    names = [upload(source)]
    from PIL import Image
    for i, path in enumerate(reference_paths, 1):
        with Image.open(path) as image:
            image = image.convert("RGB")
            image.thumbnail((1024, 1024))
            target = Path(output_dir) / f"{name}_qwen_ref_{i:02d}.png"
            image.save(target)
        names.append(upload(target))
    edit_prompt = ("Refine image 1 into a detailed 2K image. Preserve its exact composition, camera, pose, action, "
                   "clothing and lighting. Keep each character's exact face, age, body and hair from the additional "
                   "identity references. Do not add or remove people or objects. Refine texture and edges only. "
                   "Never blend different characters' faces. No text or watermarks.\n\n" + prompt)
    nodes = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "qwen_image_2.1_int8_convrot.safetensors", "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_8b_int8_convrot.safetensors", "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "qwen_image_2.1_vae_bf16.safetensors"}},
        "4": {"class_type": "LoadImage", "inputs": {"image": names[0]}},
        "5": {"class_type": "ImageScale", "inputs": {"image": ["4", 0], "upscale_method": "lanczos", "width": width, "height": height, "crop": "disabled"}},
        "6": {"class_type": "VAEEncode", "inputs": {"pixels": ["5", 0], "vae": ["3", 0]}},
        "7": {"class_type": "TextEncodeQwenImage21", "inputs": {"clip": ["2", 0], "vae": ["3", 0], "prompt": edit_prompt,
              "negative_prompt": "different face, different identity, changed clothing, deformed hands, extra people, blurry",
              "resolution": 0, "images.image_1": ["5", 0]}},
        "10": {"class_type": "QwenImage21Cache", "inputs": {"model": ["1", 0], "device": "auto", "dtype": "default"}},
        "12": {"class_type": "KSampler", "inputs": {"model": ["10", 0], "positive": ["7", 0], "negative": ["7", 1],
               "latent_image": ["6", 0], "seed": time.time_ns() % 2147483647, "steps": 20, "cfg": 1.0,
               "sampler_name": "euler", "scheduler": "simple", "denoise": 0.24}},
        "13": {"class_type": "VAEDecode", "inputs": {"samples": ["12", 0], "vae": ["3", 0]}},
        "14": {"class_type": "SaveImage", "inputs": {"images": ["13", 0], "filename_prefix": "tidmunz_narrate_2k/" + name}}
    }
    for i, filename in enumerate(names[1:], 2):
        node_id = str(20 + i)
        nodes[node_id] = {"class_type": "LoadImage", "inputs": {"image": filename}}
        nodes["7"]["inputs"][f"images.image_{i}"] = [node_id, 0]
    return _run_comfy_2k(base, nodes, output_dir, name, "_qwen2k")


def _run_comfy_2k(base, nodes, output_dir, name, suffix):
    submitted = _comfy_json("/prompt", {"prompt": nodes, "client_id": "tidmunz-narrate"}, base=base)
    prompt_id = submitted["prompt_id"]
    for _ in range(1200):
        history = _comfy_json("/history/" + urllib.parse.quote(str(prompt_id), safe=""), base=base)
        entry = history.get(str(prompt_id)) or {}
        images = [image for output in (entry.get("outputs") or {}).values() for image in output.get("images", [])]
        if images:
            item = images[0]
            query = urllib.parse.urlencode({"filename": item["filename"], "subfolder": item.get("subfolder", ""), "type": item.get("type", "output")})
            with urllib.request.urlopen(base + "/view?" + query, timeout=120) as response:
                target = Path(output_dir) / f"{name}{suffix}.png"
                target.write_bytes(response.read())
            return str(target)
        if entry.get("status", {}).get("status_str") == "error":
            errors = [item for kind, item in entry["status"].get("messages", []) if kind == "execution_error"]
            detail = str(errors[0].get("exception_message", "")).splitlines()[0][:300] if errors else "ดู log ComfyUI"
            raise RuntimeError("Local 2K: " + detail)
        time.sleep(3)
    raise RuntimeError("รอประมวลผล 2K นานเกินกำหนด — ตรวจคิวใน ComfyUI ก่อนลองใหม่")



def local_ai_upscale_2k(source: str, aspect: str, output_dir: str, name: str,
                       model_name: str = "realesr-general-x4v3.pth") -> str:
    base = _qwen21_base()
    body, boundary = _multipart({"type": "input"}, [("image", source, Path(source).read_bytes())])
    request = urllib.request.Request(base + "/upload/image", data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        filename = json.load(response)["name"]
    width, height = {"16:9": (2560, 1440), "9:16": (1440, 2560), "1:1": (2048, 2048)}.get(aspect, (2048, 2048))
    nodes = {
        "1": {"class_type": "LoadImage", "inputs": {"image": filename}},
        "2": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": model_name}},
        "3": {"class_type": "ImageUpscaleWithModel", "inputs": {"image": ["1", 0], "upscale_model": ["2", 0]}},
        "4": {"class_type": "ImageScale", "inputs": {"image": ["3", 0], "upscale_method": "lanczos", "width": width, "height": height, "crop": "disabled"}},
        "5": {"class_type": "SaveImage", "inputs": {"images": ["4", 0], "filename_prefix": "tidmunz_narrate_2k/" + name + "_ai"}}
    }
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    return _run_comfy_2k(base, nodes, output_dir, name, "_ai2k")

# GPU encoders first (NVIDIA, AMD, Intel); CPU x264 limited to 2 threads last.
_ENCODERS = (
    ("NVIDIA GPU", ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "19", "-b:v", "0"]),
    ("AMD GPU", ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", "18", "-qp_p", "20"]),
    ("Intel GPU", ["-c:v", "h264_qsv", "-global_quality", "20"]),
)
_CPU_ENCODER = ("CPU (2 threads)", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-threads", "2"])


def video_encoder(ffmpeg: str) -> tuple:
    """(label, args) for the fastest encoder that really works on this PC."""
    if ffmpeg in _ENCODER_CACHE:
        return _ENCODER_CACHE[ffmpeg]
    chosen = _CPU_ENCODER
    for label, args in _ENCODERS:
        try:
            probe = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=320x240:d=0.3",
                 *args, "-pix_fmt", "yuv420p", "-f", "null", "-"],
                capture_output=True, timeout=30, creationflags=NO_WINDOW)
            if probe.returncode == 0:
                chosen = (label, args)
                break
        except (OSError, subprocess.SubprocessError):
            continue
    _ENCODER_CACHE[ffmpeg] = chosen
    return chosen


_TRANSCRIBE_CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
def emit(item):
    sys.stdout.write(json.dumps(item, ensure_ascii=False) + "\n"); sys.stdout.flush()
import snapgen_voice_input as V
sent = [0]
samples = []
log = lambda m: emit({"log": str(m)})
try:
    import snapgen_whisper_vulkan as WV
except Exception:
    WV = None
vulkan_tried = [False]
def try_vulkan():
    # whisper.cpp + Vulkan: any GPU (AMD, Intel, NVIDIA without CUDA libs).
    if WV is None or not WV.usable() or vulkan_tried[0]:
        return False
    vulkan_tried[0] = True
    try:
        found = WV.transcribe(sys.argv[2], sys.argv[3], sys.argv[4] == "1", log=log)
    except Exception as exc:
        log(f"ถอดเสียงด้วยการ์ดจอ (Vulkan) ไม่ได้ ({exc})")
        return False
    emit({"backend": "GPU Vulkan"})
    for item in found:
        emit(item)
    return True
def run(force_cpu, compute_types=None, gpu_only=False):
    model, backend = V._get_whisper_model(log_fn=log, force_cpu=force_cpu,
                                          compute_types=compute_types, gpu_only=gpu_only)
    emit({"backend": backend})
    if not samples:
        samples.append(V.load_audio(sys.argv[2]))  # FFmpeg, not PyAV
    segments, _info = model.transcribe(samples[0], language="th", vad_filter=True, beam_size=1, temperature=0.0,
                                       initial_prompt=sys.argv[3] or None, word_timestamps=sys.argv[4] == "1")
    for s in segments:
        words = [[round(w.start, 2), round(w.end, 2), w.word] for w in (s.words or [])]
        emit({"start": s.start, "end": s.end, "text": s.text, "words": words})
        sent[0] += 1
# Order on every machine: NVIDIA CUDA -> (int8 on CUDA) -> Vulkan GPU -> CPU.
vram = V._nvidia_vram_mb()
if 0 < vram < 6000:
    # large-v3 does not fit a 4 GB laptop card: Windows spills it into shared
    # system memory and the GPU becomes many times slower than the CPU.
    log(f"การ์ดจอมีหน่วยความจำ {vram} MB ไม่พอสำหรับโมเดลตัวใหญ่ — ใช้ CPU ซึ่งเร็วกว่า")
    run(True)
    sys.exit(0)
if WV is not None and WV.wanted() and try_vulkan():
    sys.exit(0)  # AMD / Intel: Vulkan first
done = False
try:
    run(False, gpu_only=True)
    done = True
except Exception as exc:
    if sent[0]:
        raise
    if str(V._WHISPER_BACKEND or "").startswith("GPU") and V._WHISPER_BACKEND != "GPU int8":
        # Opened on CUDA but failed while transcribing (missing cuDNN, out of memory).
        log(f"GPU ถอดเสียงไม่ได้ ({exc}) — ลองใหม่บน GPU แบบประหยัดหน่วยความจำ (int8)")
        try:
            run(False, ("int8",), gpu_only=True)
            done = True
        except Exception as again:
            if sent[0]:
                raise
            exc = again
    if not done:
        log(f"CUDA ใช้ไม่ได้ ({exc}) — ลองถอดเสียงด้วยการ์ดจอแบบ Vulkan")
if not done and not try_vulkan():
    log("ใช้การ์ดจอไม่ได้ — ถอดเสียงด้วย CPU")
    run(True)
"""


def transcribe_in_background(audio: str, initial_prompt: str = "", should_stop=lambda: False, words: bool = False):
    """Yield Whisper results from a separate below-normal-priority process.

    ``words`` adds Whisper word times (Slot 2 ออโต้ cuts dialogue with them); เล่าภาพ does not need them.
    """
    import sys
    python = sys.executable
    console_python = Path(python).with_name("python.exe")
    if console_python.is_file():
        python = str(console_python)  # pythonw has no usable stdout pipe on some PCs
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(
        [python, "-B", "-c", _TRANSCRIBE_CHILD, str(Path(__file__).resolve().parent), str(audio), initial_prompt, "1" if words else "0"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, creationflags=LOW_PRIORITY)
    try:
        for raw in proc.stdout:
            if should_stop():
                proc.kill()
                return
            line = raw.decode("utf-8", errors="replace").strip()
            if line.startswith("{"):
                yield json.loads(line)
        code = proc.wait()
        if code != 0:
            error = proc.stderr.read().decode("utf-8", errors="replace").strip().splitlines()
            raise RuntimeError("Whisper ทำงานไม่สำเร็จ: " + (error[-1] if error else f"exit {code}"))
    finally:
        if proc.poll() is None:
            proc.kill()
# Scenes are planned before character images: the plan decides which
# characters actually appear, so only those get a reference image.
STAGES = (
    ("context", "วิเคราะห์บท", 5),
    ("transcribe", "ฟังเสียง", 10),
    ("plan", "วางแผนฉาก", 10),
    ("characters", "รูปตัวละคร", 10),
    ("storyboard", "สตอรี่ชีต", 5),
    ("images", "สร้างรูปฉาก", 45),
    ("video", "ตัดต่อ", 15),
)
# Slot 2 auto mode: the same pipeline, plus one AI video clip per scene.
VIDEO_STAGES = (
    ("analysis", "วิเคราะห์บท", 2),
    ("context", "สร้าง Context", 5),
    ("ref_characters", "สร้างตัวละคร", 8),
    ("transcribe", "ฟังเสียง", 6),
    ("plan", "วางแผนฉาก", 5),
    ("storyboard", "สตอรี่ชีต", 5),
    ("images", "สร้างรูปฉาก", 19),
    ("motion", "พรอมต์วิดีโอ", 5),
    ("clips", "สร้างคลิปวิดีโอ", 36),
    ("effects", "เลือกเสียงเอฟเฟกต์", 1),
    ("video", "ตัดต่อ", 8),
)
# Preserve the original visual progress scale for existing unfinished films.
# New one-page runs explicitly use the expanded stage scale.
LEGACY_VIDEO_STAGES = (
    ("context", "วิเคราะห์บท", 4),
    ("transcribe", "ฟังเสียง", 6),
    ("plan", "วางแผนฉาก", 5),
    ("storyboard", "สตอรี่ชีต", 5),
    ("images", "สร้างรูปฉาก", 20),
    ("motion", "พรอมต์วิดีโอ", 5),
    ("clips", "สร้างคลิปวิดีโอ", 44),
    ("effects", "เลือกเสียงเอฟเฟกต์", 1),
    ("video", "ตัดต่อ", 10),
)
# Every plan, storyboard and fix: the picture shows only what the script says at that moment.
SCOPE_RULE = ("ขอบเขต (ห้ามออกนอกบท): ภาพต้องแสดงเฉพาะสิ่งที่คำบรรยาย/บทช่วงนั้นพูดถึง — ตัวละคร สถานที่ เวลา "
              "เหตุการณ์ และสิ่งของตามบทเท่านั้น ห้ามแต่งเหตุการณ์ คน สัตว์ สิ่งของ หรือสถานที่ที่บทไม่ได้กล่าวถึง "
              "ห้ามข้ามไปเล่าเหตุการณ์ของช่วงอื่นของเรื่อง ถ้าบทไม่ได้บอกรายละเอียด ให้เลือกแบบเรียบง่ายที่สอดคล้องกับบท. ")
# ออโต้ writes each clip's video prompt from this many finished pictures per GPT look.
# One: with 4 pictures in one look GPT numbered them wrongly and shots got their neighbour's
# prompt (shot 23 described shot 22's picture). Same upload count either way.
MOTION_BATCH = 1
# Slot 2 ออโต้ makes a film: pictures must look like live-action footage, never drawn.
REALISM_NOTE = ("ภาพนิ่งจากภาพยนตร์ไลฟ์แอ็กชันสมจริง (photorealistic live-action film still) ถ่ายด้วยกล้องภาพยนตร์ "
                "นักแสดงจริง ผิว ผ้า น้ำ หิน และพื้นผิวสมจริง แสงและเงาแบบหนังจริง ระยะชัดตื้นแบบเลนส์ภาพยนตร์; "
                "สัตว์หรือสิ่งมีชีวิตในตำนาน (เช่น พญานาค) ทำเป็น CGI สมจริงระดับหนังฟอร์มยักษ์ มีเกล็ด น้ำหนัก และแสงสะท้อนจริง; "
                "ห้ามเป็นการ์ตูน อนิเมะ ภาพวาด ภาพประกอบ หรือ 3D เรนเดอร์แบบเกม")
DEFAULT_STYLE = "ภาพสมจริงแบบภาพยนตร์ แสงธรรมชาติ รายละเอียดสูง ไม่มีตัวหนังสือหรือคำบรรยายในภาพ"
# Picture styles the user can pick per story. "still" = no zoom/pan in the video.
STYLES = {
    "ปกติ": {"prompt": "", "still": False},
    "เรื่องผี": {
        "prompt": ("ภาพถ่ายสมจริงแบบภาพยนตร์สยองขวัญไทย โทนสีมืด หม่น อึมครึม คงสีสันตามภาพต้นฉบับ ไม่ย้อมเขียวหรือกดความอิ่มสี แสงน้อย เงาเข้ม "
                   "บรรยากาศน่ากลัววังเวง มีหมอกหรือความมืดรอบภาพ ไม่มีตัวหนังสือหรือคำบรรยายในภาพ"),
        "still": False,
        "zoom_only": True,  # slow zoom in / out at one steady speed, no pans
        "film": True,       # old film grain, faded tone, flicker, dark corners
    },
}

# Zoom speed for "zoom_only" styles: the same every shot (1% of the frame per second, at most 15%),
# so short shots do not rush.
STEADY_ZOOM_PER_SECOND = 0.01
STEADY_ZOOM_MAX = 0.15

# Keep the source image colors: film texture only, never add green/gray tint.
FILM_LOOK = ("eq=eval=frame:brightness='0.025*(random(0)-0.5)',"
             "noise=alls=24:allf=t+u,vignette=angle=PI/7")
FILM_GRADE = ""
FILM_FRAME = FILM_LOOK

# Thai ghosts GPT often does not know. Looks follow common Thai folklore and
# are phrased for film (no gore words) so image models do not refuse.
THAI_GHOSTS = (
    (("กระสือ", "krasue"), "ผีกระสือ: ศีรษะหญิงสูงวัยหน้าซีดลอยอยู่กลางอากาศตอนกลางคืน ไม่มีร่างกาย ผมยาวยุ่งสยาย ตาเรืองแสง "
     "ใต้คอมีสายยาวโปร่งแสงสีแดงอมเขียวเรืองแสงห้อยระย้าลงมาแบบพร็อพเอฟเฟกต์ภาพยนตร์สยองขวัญ มีแสงสีเขียวเรืองรอบศีรษะ"),
    (("กระหัง",), "ผีกระหัง: ชายร่างผอมลอยในความมืด ใช้กระด้งสองใบเป็นปีกที่แขน สากตำข้าวสอดไว้เป็นหาง ตาวาว"),
    (("ปอบ",), "ผีปอบ: คนที่ถูกผีปอบสิง หน้าซีดเผือด ตาแดงก่ำ ผมยุ่งเหยิง ท่าทางหิวโหยแบบน่ากลัว ในหมู่บ้านอีสานยามค่ำ"),
    (("เปรต",), "เปรต: ร่างสูงมากผอมเหลือแต่กระดูก ผิวคล้ำแห้ง ปากเล็กเท่ารูเข็ม คอยาว ยืนในวัดยามค่ำคืน"),
    (("แม่นาก", "นางนาก", "ผีตายท้องกลม", "ตายทั้งกลม"), "ผีหญิงตายทั้งกลม: หญิงสาวชุดไทยโบราณ ผมยาวดำปิดหน้า ผิวซีดขาว "
     "สายตาเศร้าและน่ากลัว แขนยาวผิดปกติได้"),
    (("ตานี", "นางตานี"), "นางตานี: หญิงสาวสวยชุดไทยโบราณสีเขียวอ่อน ผิวซีด ปรากฏใต้ต้นกล้วยตานียามค่ำ มีแสงจันทร์"),
    (("ตะเคียน", "นางตะเคียน"), "นางตะเคียน: หญิงสาวชุดไทยโบราณ ผมยาว สิงอยู่ที่ต้นตะเคียนใหญ่ที่ผูกผ้าสีหลายสี"),
    (("ผีพราย", "พราย"), "ผีพราย: หญิงสาวผีน้ำ ผมยาวเปียกน้ำ ผิวซีดอมฟ้า โผล่จากน้ำหรือริมน้ำยามค่ำ"),
    (("ผีโพง", "โพง"), "ผีโพง: ชายผอมแห้ง มีแสงเรืองสีเขียวออกจากจมูก เดินตามทุ่งนายามค่ำ"),
    (("กองกอย",), "ผีกองกอย: ผีป่าตัวเล็กผอม เดินกระโดดขาเดียว ผมยุ่ง อยู่ในป่าลึก"),
    (("ผีหัวขาด", "หัวขาด"), "ผีหัวขาด: ร่างชายในชุดทหารโบราณ ถือศีรษะของตัวเองไว้ในมือ ไม่มีศีรษะบนบ่า (เอฟเฟกต์ภาพยนตร์ ไม่เห็นบาดแผล)"),
    (("ผีปู่โสม", "ปู่โสม"), "ผีปู่โสม: ชายชราผอม เคราขาวยาว เฝ้าไหสมบัติในถ้ำหรือใต้ดิน"),
    (("ผีเสื้อสมุทร",), "ผีเสื้อสมุทร: ยักษินีร่างใหญ่ในทะเล ผิวเขียวคล้ำ เขี้ยวยาว ผมยาวรุงรัง"),
)


def find_ghosts(text: str, extra=()) -> list:
    """[(name, look)] for every ghost named in text; extra = GPT research entries."""
    text = str(text or "")
    found, seen = [], set()
    for aliases, look in THAI_GHOSTS:
        if any(a in text for a in aliases) and aliases[0] not in seen:
            seen.add(aliases[0])
            found.append((aliases[0], look))
    for entry in extra or ():
        names = [entry.get("name", "")] + list(entry.get("aliases") or [])
        if entry.get("look") and any(n and n in text for n in names) and names[0] not in seen:
            seen.add(names[0])
            found.append((names[0], entry["look"]))
    return found


# Mythical bodies video models get wrong (a naga grows hands, crouches on legs).
# (aliases, body facts, what must never appear). Skipped when the shot says the
# being is in human form.
CREATURE_BODIES = (
    (("พญานาค", "นาคราช", "นาคี", "นาคิน", "นาคา", "naga"),
     "พญานาคเป็นงูยักษ์ ลำตัวยาวมีเกล็ด มีหงอนบนหัว ไม่มีแขน ไม่มีขา ไม่มีมือ ไม่มีเท้า; เคลื่อนที่ด้วยการเลื้อยและขดตัว "
     "สู้ด้วยการฉกด้วยเขี้ยว รัดด้วยลำตัว ฟาดหาง หรือพ่นพลัง; ท่าหมอบ/ยอมแพ้ = ขดตัวลดหัวลงแนบพื้น",
     "มือหรือแขนบนตัวพญานาค, ขาหรือเท้าบนตัวพญานาค, พญานาคถืออาวุธ"),
    (("มังกร", "dragon"),
     "มังกรมีลำตัวยาวมีเกล็ด มีขา 4 ขาพร้อมกรงเล็บ (ต่างจากพญานาคที่ไม่มีขา)",
     ""),
)
HUMAN_FORM = re.compile(r"ร่างมนุษย์|ร่างคน|แปลงร่างเป็น(?:คน|มนุษย์|หญิง|ชาย)|ในร่างของ(?:คน|มนุษย์|หญิง|ชาย)")


def creature_bodies(text: str) -> tuple[str, str]:
    """(body facts, forbidden parts) for the mythical beings named in one shot's text."""
    text = str(text or "")
    if HUMAN_FORM.search(text):
        return "", ""
    lower = text.lower()
    found = [(body, forbid) for aliases, body, forbid in CREATURE_BODIES if any(a in lower for a in aliases)]
    return "; ".join(b for b, _f in found), ", ".join(f for _b, f in found if f)


def merge_forbid(*lists) -> str:
    """Comma lists joined without repeats, in order."""
    words = [w.strip() for text in lists for w in str(text or "").split(",")]
    return ", ".join(dict.fromkeys(w for w in words if w))


# Body faults GPT repeats for every person ("แขนที่สามบนตัวทัด", "นิ้วเกินบนมือย้อย" ...): one general line
# of VIDEO_NEGATIVE already says it for everyone.
BODY_BOILERPLATE = re.compile(
    r"(แขน|ขา|มือ|เท้า|นิ้ว|ศีรษะ|หัว|ใบหน้า|ดวงตา|ตา|ฟัน|คอ|ไหล่|ข้อมือ|ลำตัว|ร่าง)(ที่สาม|เกิน|ขาด|ซ้อน|เพิ่ม|ใหม่บน|แยก|บิด|ยืด|ทะลุ|งอก|หลุด|ลอย|จม|เบี้ยว|ผิด)")
FORBID_KEEP = 18  # a video model follows a short list; a long one is mostly ignored


def compact_forbid(shot_items: str, *general: str, keep: int = FORBID_KEEP) -> str:
    """The negative list a clip request really carries: this shot's own points first (staying in place,
    speaking and facing first of all), at most ``keep`` of them, then the short general lists."""
    items = list(dict.fromkeys(w.strip() for w in str(shot_items or "").split(",") if w.strip()))
    items = [w for w in items if not BODY_BOILERPLATE.search(w)]
    urgent = [w for w in items if any(k in w for k in STAY_WORDS + ("พูด", "ปาก", "หันหน้า", "หันกลับ", "ตัวละครใหม่"))]
    chosen = list(dict.fromkeys(urgent + items))[:keep]
    return merge_forbid(", ".join(chosen), *general)


GHOST_HINT = re.compile(r"ผี|วิญญาณ|ปีศาจ|อมนุษย์|กระสือ|กระหัง|ปอบ|เปรต|พราย|โพง|ตานี|ตะเคียน|ซอมบี้|ยักษ์")


def ghost_research_request(script: str) -> str:
    return (
        "ในบทนี้มีผี วิญญาณ อมนุษย์ หรือสิ่งเหนือธรรมชาติตามความเชื่อไทยตัวไหนบ้าง (เฉพาะที่มีอยู่ในบทจริง)?\n"
        "สำคัญ: ก่อนตอบ ให้ค้นข้อมูลจากอินเทอร์เน็ตเกี่ยวกับคติชน/ตำนานผีไทยของแต่ละตัว อย่าเดา "
        "แล้วบรรยายรูปลักษณ์ภายนอกตามความเชื่อไทยให้ละเอียดพอสำหรับวาดภาพ (รูปร่าง หน้า ผม เสื้อผ้า แสง สถานที่ที่มักปรากฏ) "
        "ผีไทยหลายตัวในตำนานมีเลือด ไส้ หรือบาดแผล — ให้คงความน่ากลัวไว้แต่แปลงเป็นคำเอฟเฟกต์/พร็อพภาพยนตร์ที่สร้างภาพได้ "
        "เช่น ไส้ → สายโปร่งแสงสีแดงอมเขียวเรืองแสง, เลือด → คราบสีแดงเข้มแบบเมคอัพภาพยนตร์ ห้ามใช้คำว่า เลือด ไส้ อวัยวะ บาดแผล.\n"
        "ตอบ JSON เท่านั้น: {\"ghosts\":[{\"name\":\"ชื่อที่ใช้ในบท\",\"aliases\":[\"ชื่ออื่น\"],\"look\":\"ลักษณะสำหรับวาด\",\"source\":\"แหล่งที่ค้น\"}]}"
        " ถ้าไม่มีให้ตอบ {\"ghosts\":[]}\n\nบท:\n" + script[:12000]
    )


def looks_like_reference_sheet(path) -> bool:
    """True when a scene image came back as a plain studio reference (flat gray border all round)."""
    try:
        from PIL import Image, ImageStat
        image = Image.open(path).convert("RGB").resize((96, 96))
    except Exception:
        return False
    w, h = image.size
    # Top edge and the upper two thirds of both sides: a reference's body touches the bottom.
    border = [image.getpixel((x, y)) for x in range(w) for y in (0, 1)] + \
             [image.getpixel((x, y)) for y in range(h * 2 // 3) for x in (0, 1, w - 2, w - 1)]
    lum = [sum(p) / 3 for p in border]
    mean = sum(lum) / len(lum)
    spread = (sum((v - mean) ** 2 for v in lum) / len(lum)) ** 0.5
    sat = sum(max(p) - min(p) for p in border) / len(border)
    # Measured: references spread <= 8.5, saturation <= 16.5; real scenes spread >= 20.
    return spread < 11 and 60 <= mean <= 235 and sat < 22


def relink_scene_images(project, folder):
    """Reconcile canonical scene filenames and replacements with saved scene state."""
    from PIL import Image
    restored = []
    for i, scene in enumerate(project.get("scenes") or []):
        current = scene.get("image")
        if project.get("relink_unassigned_images") is False and not current and not scene.get("image_file_stamp"):
            continue  # A new plan must not adopt the old plan's scene_001 merely by filename.
        stem = f"scene_{i + 1:03d}"
        candidates = [p for p in (Path(folder) / "images").glob(stem + ".*")
                      if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") and p.is_file()]
        if current and Path(current).is_file() and Path(current).stem != stem:
            candidates = [Path(current)]  # An explicitly selected custom path remains authoritative.
        try:
            candidates.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
        except OSError:
            continue  # Explorer may still be moving/replacing one of these files.
        for path in candidates:
            try:
                stat = path.stat()
                stamp = f"{path.absolute()}|{stat.st_mtime_ns}|{stat.st_size}"
                if scene.get("image_file_stamp") == stamp:
                    break
                with Image.open(path) as image:
                    image.verify()
            except (OSError, ValueError, SyntaxError):
                continue
            changed = not (current and Path(current).is_file()) or (
                scene.get("image_file_stamp") is not None and scene["image_file_stamp"] != stamp)
            scene["image"] = str(path.absolute())
            scene["image_file_stamp"] = stamp
            if changed or (current and Path(current).absolute() != path.absolute()):
                scene.pop("error", None)
                scene.pop("bad", None)
                project["images_verified"] = False
                project.setdefault("done", {}).pop("video", None)
                restored.append(i + 1)
            break
    return restored


def import_scene_image(project, folder, index, source):
    """Install a manual replacement atomically while retaining the previous file."""
    from PIL import Image, ImageOps
    if isinstance(source, Image.Image):
        image = ImageOps.exif_transpose(source).convert("RGB")
    else:
        with Image.open(source) as original:
            image = ImageOps.exif_transpose(original).convert("RGB")
    target = Path(folder) / "images" / f"scene_{index + 1:03d}.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + f".{time.time_ns()}.tmp")
    try:
        image.save(temp, format="PNG")
        if target.is_file():
            backups = target.parent / "_replaced"
            backups.mkdir(exist_ok=True)
            shutil.copy2(target, backups / f"{target.stem}_{time.time_ns()}{target.suffix}")
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    scene = project["scenes"][index]
    stat = target.stat()
    scene["image"] = str(target.absolute())
    scene["image_file_stamp"] = f"{target.absolute()}|{stat.st_mtime_ns}|{stat.st_size}"
    scene.pop("error", None)
    scene.pop("bad", None)
    project["images_verified"] = False
    project.setdefault("done", {}).pop("video", None)
    return str(target.absolute())


def archive_scene_image(path):
    """Keep a content-addressed original before a generated replacement can overwrite it."""
    import hashlib
    source = Path(path)
    if not source.is_file():
        return
    backup = source.parent / "_replaced" / f"{source.stem}_{hashlib.sha256(source.read_bytes()).hexdigest()[:16]}{source.suffix}"
    backup.parent.mkdir(exist_ok=True)
    if not backup.exists():
        shutil.copy2(source, backup)


def local_image_problems(scenes, aspect) -> dict:
    """Scene pictures that are surely broken: wrong shape (a leftover collage) or a copy of another scene."""
    import hashlib
    try:
        from PIL import Image
    except Exception:
        return {}
    w, h = SIZES.get(aspect, SIZES["16:9"])
    want = w / h
    problems, seen = {}, {}
    boards = set()
    for path in {s.get("board") for s in scenes if s.get("board")}:
        try:
            with Image.open(path) as image:
                boards.add((image.size, hashlib.sha256(image.convert("RGB").tobytes()).digest()))
        except (OSError, ValueError):
            pass
    for i, scene in enumerate(scenes):
        path = scene.get("image")
        if not (path and os.path.isfile(path)):
            continue
        try:
            with Image.open(path) as image:
                ratio = image.width / image.height
                pixels = (image.size, hashlib.sha256(image.convert("RGB").tobytes()).digest())
        except Exception:
            problems[i] = "เปิดรูปไม่ได้"
            continue
        if pixels in boards:
            problems[i] = "เป็นภาพสตอรี่บอร์ด/เรฟที่แนบ ไม่ใช่ผลสร้างฉากใหม่"
        elif abs(ratio - want) / want > 0.12:
            problems[i] = "สัดส่วนรูปผิด (น่าจะเป็นภาพหลายช่อง/รูปค้างจากฉากอื่น)"
        elif pixels in seen:
            problems[i] = f"รูปซ้ำกับฉาก {seen[pixels] + 1}"
        seen.setdefault(pixels, i)
    return problems


def is_policy_refusal(error) -> bool:
    """ChatGPT answered with its own words and refused on content rules (not a timeout or a lost send)."""
    text = str(error or "").lower()
    if "safety policy" in text:
        return True
    return "gpt said:" in text and any(word in text for word in ("นโยบาย", "ละเมิด", "policy", "violate", "content"))


def error_reason(error: str) -> str:
    """Short Thai label + GPT's own words for why a scene picture was not made."""
    text = str(error or "")
    for marker in ("GPT said:", "blocked by safety policy:"):
        if marker in text:
            return "ผิดกฎ/GPT ไม่ยอมวาด — " + text.split(marker, 1)[1].strip()[:200]
    if "rate limit" in text.lower() or "ถึงลิมิต" in text:
        return "โควตารูปหมด"
    if "รูปเก่าซ้ำ" in text:
        return "GPT ไม่วาดรูปใหม่ (ส่งรูปเก่ากลับมา) — ลองกด GPT ช่วยแก้ prompt"
    if "Raw error:" in text:  # the Bridge's own wrapper says nothing; the cause is after this marker
        return "ChatGPT ตอบผิดพลาด: " + text.split("Raw error:", 1)[1].strip()[:300]
    return text[:160]


def save_storyboard(scenes, out_path, tile_width=480) -> str:
    """All finished scene pictures in order on one image (square-ish grid: 35 scenes -> 6 x 6)."""
    import math
    from PIL import Image, ImageDraw
    paths = [(i, s.get("image")) for i, s in enumerate(scenes) if s.get("image") and os.path.isfile(s["image"])]
    if not paths:
        return ""
    with Image.open(paths[0][1]) as first:
        tile_height = round(tile_width * first.height / first.width)
    cols = math.ceil(math.sqrt(len(paths)))
    rows = math.ceil(len(paths) / cols)
    sheet = Image.new("RGB", (cols * tile_width, rows * tile_height), "black")
    draw = ImageDraw.Draw(sheet)
    for n, (i, path) in enumerate(paths):
        x, y = (n % cols) * tile_width, (n // cols) * tile_height
        with Image.open(path) as image:
            sheet.paste(image.convert("RGB").resize((tile_width, tile_height)), (x, y))
        draw.rectangle((x, y, x + 34, y + 18), fill="black")
        draw.text((x + 4, y + 3), f"{i + 1:02d}", fill="white")
    sheet.save(out_path, "JPEG", quality=90)
    return str(out_path)


def contact_sheet_data_url(scenes) -> str:
    """All scene pictures on one numbered sheet, as a JPEG data URL for one GPT check."""
    import io
    from PIL import Image, ImageDraw
    paths = [(i, s.get("image")) for i, s in enumerate(scenes) if s.get("image") and os.path.isfile(s["image"])]
    cols, tw, th = 7, 300, 169
    rows = max(1, (len(paths) + cols - 1) // cols)
    sheet = Image.new("RGB", (cols * tw, rows * (th + 22)), "white")
    draw = ImageDraw.Draw(sheet)
    for n, (i, path) in enumerate(paths):
        x, y = (n % cols) * tw, (n // cols) * (th + 22)
        with Image.open(path) as image:
            thumb = image.convert("RGB")
            thumb.thumbnail((tw, th))
        sheet.paste(thumb, (x, y + 22))
        draw.text((x + 4, y + 4), f"SCENE {i + 1}", fill="red")
    buffer = io.BytesIO()
    sheet.save(buffer, "JPEG", quality=75)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


IMAGE_CHECK_PROMPT = (
    "รูปที่แนบคือแผ่นสตอรี่บอร์ดของวิดีโอเรื่องเล่าไทย รวมรูปฉากทั้งหมด {total} ฉากไว้ในรูปเดียว: ช่องละ 1 ฉาก "
    "เรียงซ้ายไปขวา บนลงล่าง และแต่ละช่องมีเลข SCENE n กำกับ (SCENE 1 = ฉากที่ 1). "
    "ดูทีละช่องตามเลข เทียบกับ 'สิ่งที่ฉากนั้นต้องเป็น' ด้านล่าง แล้วบอกฉากที่ใช้ไม่ได้: "
    "1) ช่องนั้นเป็นภาพหลายช่อง/คอลลาจ/ตารางซ้อนอยู่ในรูปเดียว 2) ฉาก บ้านเรือน หรือเครื่องแต่งกายไม่ใช่แบบไทย (เช่น จีน ญี่ปุ่น ตะวันตก){abroad} "
    "3) มีตัวหนังสือ/ลายน้ำ 4) ภาพเสียหรือว่างเปล่า 5) ภาพไม่ตรงกับเหตุการณ์ของฉากนั้นอย่างชัดเจน "
    "6) ตัวละครคนเดียวกันหน้าตาหรือชุดต่างไปจากช่องอื่นอย่างชัดเจน 7) กลางวัน/กลางคืนไม่ตรงกับเวลาของฉาก (ถ้าระบุ). "
    "panels = จำนวนช่องที่มองเห็นจริงในรูปที่แนบ (ถ้าไม่เห็นรูปแนบ ให้ panels = 0 ห้ามเดา). "
    'ตอบ JSON เท่านั้น {{"panels":0,"bad":[{{"scene":n,"reason":"สั้นๆ"}}]}} ถ้าดีหมด bad = []')


class Stopped(Exception):
    pass


def stamp_bridge_operation(request):
    """Associate the local HTTP wait with its cancellable queue owner."""
    thread = threading.current_thread()
    cancelled = getattr(thread, "_tidmunz_cancelled", None)
    if cancelled is not None and cancelled.is_set():
        raise Stopped()
    operation_id = getattr(thread, "_tidmunz_operation_id", None)
    if operation_id:
        request.add_header("X-Tidmunz-Operation", operation_id)


class HistoryLost(RuntimeError):
    """The story's GPT conversation no longer exists; never replaced silently."""


class RateLimited(RuntimeError):
    """A provider limit; replay is safe only when the request was explicitly not sent."""


def bridge_rate_limit(status, detail):
    if status != 429:
        return None
    try:
        error = json.loads(detail).get("error") or {}
        message = str(error.get("message") or detail)
    except (ValueError, AttributeError):
        error, message = {}, str(detail)
    limited = RateLimited(f"ChatGPT HTTP 429: {message[:400]}")
    limited.image_generation = False
    send_state = error.get("send_state") or "unknown"
    limited.request_not_sent = send_state == "not_sent" or (send_state == "unknown" and "— message not sent" in message)
    try:
        delay = float(error.get("retry_after") or 0)
    except (TypeError, ValueError):
        delay = 0
    limited.retry_after = delay if 0 < delay < float("inf") else 0
    return limited


def gpt_relay_timed_out(error):
    """Recognize terminal relay waits so Auto does not replay a sent GPT request."""
    text = str(error).casefold()
    return any(marker in text for marker in (
        "chrome did not finish the chatgpt job in time",
        "chatgpt job waited too long in the queue and was not sent",
        "chatgpt took longer than 12 minutes",
                "chatgpt response timed out after 3 minutes",
    ))


def image_rate_limit_from_error(error):
    """Recover explicit pre-send metadata from the image bridge's HTTPError string."""
    match = re.search(r"HTTP\s*429:\s*(\{.*\})", str(error), re.DOTALL)
    if not match:
        return None
    return bridge_rate_limit(429, match.group(1))


def run_bridge_with_cooldown(send, check_stop, wait, on_wait):
    """Replay only a pre-send rejection; an accepted/unknown request is never submitted again."""
    attempt = 0
    while True:
        check_stop()
        try:
            return send()
        except RateLimited as exc:
            if not getattr(exc, "request_not_sent", False):
                raise
            attempt += 1
            delay = max(getattr(exc, "retry_after", 0), min(300, 30 * 2 ** min(attempt - 1, 4)))
            on_wait(delay, attempt)
            remaining = delay
            while remaining > 0:
                check_stop()
                step = min(1, remaining)
                wait(step)
                remaining -= step


# ── pure helpers (unit-tested) ────────────────────────────────────────────

def safe_name(text: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', " ", str(text or "")).strip()
    return re.sub(r"\s+", " ", cleaned)[:80] or "เรื่อง"


def fmt_time(seconds) -> str:
    seconds = max(0.0, float(seconds or 0))
    return f"{int(seconds // 60)}:{int(seconds % 60):02d}"


def read_script(path) -> str:
    path = Path(str(path))
    if path.suffix.lower() == ".docx":
        import xml.etree.ElementTree as ET
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        import io
        # Cloud-mounted files may return inconsistent data during random seeks.
        for attempt in range(3):
            try:
                with zipfile.ZipFile(io.BytesIO(path.read_bytes())) as archive:
                    root = ET.fromstring(archive.read("word/document.xml"))
                break
            except (OSError, zipfile.BadZipFile, KeyError, ET.ParseError) as exc:
                if attempt == 2:
                    raise RuntimeError("\u0e2d\u0e48\u0e32\u0e19\u0e44\u0e1f\u0e25\u0e4c\u0e1a\u0e17 Word \u0e44\u0e21\u0e48\u0e2a\u0e33\u0e40\u0e23\u0e47\u0e08\u0e2b\u0e25\u0e31\u0e07\u0e25\u0e2d\u0e07\u0e2d\u0e48\u0e32\u0e19\u0e43\u0e2b\u0e21\u0e48 3 \u0e04\u0e23\u0e31\u0e49\u0e07: " + str(path)) from exc
                time.sleep(0.25 * (attempt + 1))
        paragraphs = ("".join(t.text or "" for t in p.iter(ns + "t")).strip() for p in root.iter(ns + "p"))
        return "\n".join(p for p in paragraphs if p)
    return path.read_text(encoding="utf-8-sig", errors="replace").strip()


def script_hash(text: str) -> str:
    import hashlib
    return hashlib.sha256(_squash(text).encode("utf-8")).hexdigest()


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def project_folder_for(base: Path, script: str, text: str) -> Path:
    """One folder (and one GPT history) per story.

    The same script content, including a copy moved elsewhere, reopens its
    project. Changed content at the same path is a new revision, preserving
    the previous project's assets and GPT history. A different story with the same name
    gets "<name> (2)", "<name> (3)" ... instead of sharing a history.
    """
    stem = safe_name(Path(script).stem)
    digest = script_hash(text)
    for n in range(1, 100):
        folder = Path(base) / (stem if n == 1 else f"{stem} ({n})")
        try:
            existing = json.loads((folder / "project.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return folder
        if existing.get("script_hash") == digest:
            return folder
    raise RuntimeError("มีโปรเจกต์ชื่อซ้ำกันมากเกินไป")


def context_matches_script(payload, script, text):
    """Prove a Context belongs to this exact script or to a full story containing this part."""
    import snapgen_shared_context as shared
    if not payload or not _squash(text):
        return False
    expected = payload.get("story_sha256")
    if expected and shared.matches_story(payload, text):
        return True
    source_name = Path(str(payload.get("source_name") or "")).name
    if not source_name or not payload.get("path"):
        return False
    source = Path(payload["path"]).parent / source_name
    try:
        full = read_script(source)
    except (OSError, ValueError, zipfile.BadZipFile):
        return False
    if expected and not shared.matches_story(payload, full):
        # Prompt-Ref retains blank Word paragraphs while Auto strips them.
        # Verify the original Prompt-Ref extraction against the stored hash;
        # the selected story still has to match that source below.
        if source.suffix.lower() != ".docx":
            return False
        try:
            import xml.etree.ElementTree as ET
            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            with zipfile.ZipFile(source) as archive:
                root = ET.fromstring(archive.read("word/document.xml"))
            prompt_ref_text = "\n".join(
                "".join(node.text or "" for node in para.iter(ns + "t"))
                for para in root.iter(ns + "p")
            ).strip()
        except (OSError, ValueError, KeyError, zipfile.BadZipFile, ET.ParseError):
            return False
        if not shared.matches_story(payload, prompt_ref_text):
            return False
    if _squash(text) not in _squash(full):
        return False
    if not expected:
        names = [str(c.get("name") or "").split("(")[0].strip()
                 for c in (payload.get("context") or {}).get("characters", []) if isinstance(c, dict)]
        names = [n for n in names if n and n not in ("ผู้เล่า", "narrator")]
        if names and sum(n in full for n in names) * 2 < len(names):
            return False
    return True


def bind_auto_context(project, payload, text, references=None):
    """Bind source identity before a cached done flag can skip Context. Keep completed media."""
    import hashlib
    references = str(references) if references else None
    context = json.loads(json.dumps(payload["context"], ensure_ascii=False))
    canonical = {k: v for k, v in context.items() if k != "updated_at"}
    binding = {"script_hash": script_hash(text),
               "context_hash": hashlib.sha256(json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode()).hexdigest()}
    changed = project.get("context_binding") != binding
    previous_image_chat = project.get("image_chat") or {}
    if project.get("reference_folder") != references:
        project["image_chat"] = {}
    project["reference_folder"] = references
    project["context_file"] = str(payload["path"])
    source = Path(payload["path"]).parent / Path(str(payload.get("source_name") or "")).name
    if source.is_file():
        project["full_script"] = str(source)
    else:
        project.pop("full_script", None)
    if not changed:
        return False
    if project.get("conversation") or previous_image_chat:
        project.setdefault("previous_context_histories", []).append({
            "conversation": project.get("conversation") or {}, "image_chat": previous_image_chat})
    project.update(context=context, context_binding=binding, conversation={}, image_chat={}, history_seeded=False)
    project.pop("storyboard_prompt_repairs", None)
    for key in ("bodies", "base_looks", "same_person", "ghosts", "continuity_done", "continuity_v"):
        project.pop(key, None)
    names = [str(c.get("name") or "") for c in context.get("characters", []) if isinstance(c, dict) and c.get("name")]
    for scene in project.get("scenes") or []:
        kept = [n for n in scene.get("characters") or [] if n in names]
        inferred = [n for n in names if n in str(scene.get("prompt") or "")]
        scene["characters"] = list(dict.fromkeys([*kept, *inferred]))
        if not (scene.get("clip") and Path(scene["clip"]).is_file()):
            scene.pop("motion_image", None)
    project.setdefault("done", {}).pop("context", None)
    project["done"].pop("motion", None)
    return True


def identity_repair_targets(record):
    if not record:
        return []
    return [dict(t, references=list(dict.fromkeys(t.get("references") or
                 ([t["reference"]] if t.get("reference") else []))))
            for t in record.get("targets", [record]) if t.get("character")]


def identity_repair_refs(record):
    return list(dict.fromkeys(p for t in identity_repair_targets(record) for p in t["references"]))


def identity_repair_context_options(scene, context, include_all=False):
    """Prefer characters named for this shot; allow a manual Context choice when none match."""
    characters = {str(c.get("name") or ""): c for c in (context or {}).get("characters", [])
                   if isinstance(c, dict) and c.get("name")}
    matched = [name for name in (scene.get("characters") or []) if name in characters]
    names = list(dict.fromkeys([*matched, *characters])) if include_all else (matched or list(characters))
    return characters, names, bool(matched)


def match_reference_files(text: str, folder) -> list:
    """Fallback matcher: images in ``folder`` whose file name appears in ``text``."""
    if not folder or not os.path.isdir(str(folder)):
        return []
    lowered = str(text or "").casefold()
    found = []
    for name in sorted(os.listdir(folder)):
        stem, ext = os.path.splitext(name)
        if ext.lower() in (".png", ".jpg", ".jpeg", ".webp") and len(stem.strip()) >= 2 and stem.strip().casefold() in lowered:
            found.append((stem.strip(), os.path.join(folder, name)))
    found.sort(key=lambda item: -len(item[0]))
    return found


def references_from_story_folder(candidates, folder):
    """Keep only Ref images physically inside the current story's selected folder.

    The Image AI page can also have manually attached images from a different
    story; video Auto must never silently include those in its generated shots.
    """
    if not folder or not Path(folder).is_dir():
        return []
    parent = Path(folder).resolve()
    return [(name, path) for name, path in candidates
            if Path(path).is_file() and Path(path).resolve().parent == parent]


def reference_character_name(stem: str) -> str:
    """The character a reference file belongs to: "ref_เจ้าหญิงเขมา_58bc871b8fc3_แก้ไข" -> "เจ้าหญิงเขมา".

    The Prompt-Ref gallery saves character sheets as ref_<name>_<id> (and ..._แก้ไข for a corrected sheet), so the
    plain character name is never the whole file name."""
    name = re.sub(r"^(?:ref_)+", "", str(stem or "").strip())
    name = re.sub(r"[_ ]*\(?แก้ไข\)?$", "", name)
    name = re.sub(r"_[0-9a-fA-F]{8,16}(?=$|_)", "", name)
    return name.strip(" _-")


def character_ref_files(folder, names) -> list:
    """[(character name, image path)] in the order of ``names``: the sheet of each character in the folder.

    A corrected sheet (แก้ไข) wins over the original. Characters without a sheet are left out."""
    if not folder or not os.path.isdir(str(folder)):
        return []
    wanted = {}
    for n in names or []:
        wanted.setdefault(str(n).strip().casefold(), str(n).strip())
    best = {}
    for fn in sorted(os.listdir(folder)):
        stem, ext = os.path.splitext(fn)
        if ext.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
            continue
        who = reference_character_name(stem).casefold()
        if who in wanted:
            edited = "แก้ไข" in stem
            if who not in best or (edited and not best[who][0]):
                best[who] = (edited, os.path.join(folder, fn))
    return [(wanted[w], best[w][1]) for w in wanted if w in best]


def primary_scene_references(scene, paths, limit):
    """When over the provider limit, keep only explicitly named characters and the main location."""
    if len(paths) <= limit:
        return list(paths)
    if limit <= 0:
        raise ImageProviderError("ไม่มีช่องเหลือสำหรับแนบเรฟหลักของฉาก")
    names = [str(name).split("(")[0].strip().casefold() for name in scene.get("characters") or []]
    location = str(scene.get("location") or "").strip().casefold()
    repairs = identity_repair_refs(scene.get("identity_repair"))
    selected = []
    def add(path):
        if path and path not in selected:
            selected.append(path)
    for name in names:
        for path in paths:
            if reference_character_name(Path(path).stem).casefold() == name:
                add(path)
    for repair in repairs:
        for path in paths:
            if Path(path).resolve() == Path(repair).resolve():
                add(path)
    locations = []
    for path in paths:
        stem = reference_character_name(Path(path).stem).casefold()
        if location and stem and (stem in location or location in stem):
            locations.append((stem == location, len(stem), path))
    if locations:
        add(max(locations, key=lambda item: (item[0], item[1]))[2])
    if not selected or len(selected) > limit:
        raise ImageProviderError("เรฟตัวละครหรือสถานที่หลักเกินจำนวนที่ GPT รับได้ — ตรวจรายชื่อเรฟของฉากนี้")
    return selected


def plan_windows(segments: list, window: float = PLAN_WINDOW) -> list:
    """Group transcript segments into consecutive windows of about ``window`` s."""
    groups, current, start = [], [], None
    for seg in segments:
        if start is None:
            start = seg["start"]
        current.append(seg)
        if seg["end"] - start >= window:
            groups.append(current)
            current, start = [], None
    if current:
        groups.append(current)
    return groups


def snap_starts(raw_starts: list, segment_starts: list, window_start: float) -> list:
    """Snap GPT start times to real sentence starts, sorted and de-duplicated.

    The first scene of a window always begins at the window start so no part
    of the narration is left without a picture.
    """
    if not segment_starts:
        return [window_start]
    snapped = []
    for value in raw_starts:
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        snapped.append(min(segment_starts, key=lambda s: abs(s - value)))
    snapped = sorted(set(snapped) | {window_start})
    return snapped


def script_audio_match(segments: list, script: str) -> float:
    """Share of the heard text's 3-letter pieces found in the script (same story ≈ 1.0, another story ≈ 0.3)."""
    def pieces(text):
        text = re.sub(r"[\s“”\"'.,!?…]+", "", text)
        return {text[i:i + 3] for i in range(len(text) - 2)}
    heard = pieces(" ".join(str(s.get("text") or "") for s in segments))
    return len(heard & pieces(script)) / len(heard) if heard else 1.0


def correct_with_script(segments: list, script: str) -> list:
    """Replace each Whisper sentence with the matching words from the script.

    Whisper mishears names and rare words; the script is what was actually
    read.  Each sentence is matched inside a window just after the previous
    match.  Weak matches keep Whisper's text, so narration that departs from
    the script is never replaced with the wrong passage.
    """
    from difflib import SequenceMatcher
    text = re.sub(r"\s+", " ", script)
    cursor, fixed = 0, []
    for seg in segments:
        heard = seg["text"].strip()
        size = len(heard)
        window = text[cursor:cursor + size * 3 + 120]
        blocks = [b for b in SequenceMatcher(None, heard, window, autojunk=False).get_matching_blocks() if b.size >= 2]
        # Two-letter pieces ("ก็", "จ่") match anywhere in the window: the passage may only be a little longer
        # than what was heard, or it swallows the next sentences (their words then get this sentence's time,
        # and every cut after it comes early).
        anchors = [b for b in blocks if b.size >= 3] or blocks
        if anchors:
            first = anchors[0].b
            reach = first + int(size * 1.3) + 15
            blocks = [b for b in blocks if b.b >= first and b.b + b.size <= reach]
        matched = sum(b.size for b in blocks)
        if blocks and size and matched / size >= 0.6:
            start, end = blocks[0].b, blocks[-1].b + blocks[-1].size
            # Extend to the edge of the word on both sides (Thai text has no
            # spaces inside a phrase, so stop at the nearest space or bound).
            while start > 0 and window[start - 1] != " " and blocks[0].a > 0:
                start -= 1
                if blocks[0].b - start >= blocks[0].a:
                    break
            tail = size - (blocks[-1].a + blocks[-1].size)
            if tail > 0:
                # Unmatched heard text at the end: take script words only up to
                # the last space it covers, never half a word.
                space = window.rfind(" ", end, end + tail + 1)
                end = space if space > 0 else end
            # Finish the current word if the match stopped inside it.
            nxt = window.find(" ", end)
            if 0 <= nxt - end <= 6:
                end = nxt
            elif nxt < 0 and len(window) - end <= 6:
                end = len(window)
            replacement = window[start:end].strip()
            if replacement:
                fixed.append(dict(seg, text=replacement))
                cursor += end
                continue
        fixed.append(dict(seg))
    return fixed


def drop_duplicate_segments(segments: list) -> list:
    """Whisper sometimes writes a sentence twice: a ~0.1 s stub, then the full one.

    The stub eats the script words, so the real sentence after it is no longer matched
    (names stay misheard).  A stub that the next sentence repeats is dropped."""
    kept = []
    for i, seg in enumerate(segments):
        nxt = segments[i + 1] if i + 1 < len(segments) else None
        if nxt and float(seg["end"]) - float(seg["start"]) < 0.5 and float(nxt["start"]) <= float(seg["end"]) + 0.3:
            a, b = _NOT_MATCHED.sub("", str(seg["text"])), _NOT_MATCHED.sub("", str(nxt["text"]))
            if a and b and (a[:12] in b or b[:12] in a):
                continue
        # A sentence cannot start with a vowel sign ("าะเจ้าหญิง…" is the cut-off start of "เพราะ…").
        cleaned = re.sub(r"^[ะาำัิีึืฺุู็่้๊๋์]+", "", str(seg["text"]).lstrip())
        kept.append(dict(seg, text=cleaned) if cleaned and cleaned != seg["text"] else seg)
    return kept


def speech_runs(audio, ffmpeg: str, noise: str = "-38dB", pause: float = 0.35) -> list:
    """[(start, end)] stretches of the audio that are not silent (a pause shorter than ``pause`` s stays inside)."""
    proc = subprocess.run([ffmpeg, "-hide_banner", "-i", str(audio), "-af", f"silencedetect=noise={noise}:d={pause}",
                           "-f", "null", "-"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          creationflags=NO_WINDOW, timeout=600)
    err = proc.stderr or ""
    length = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    total = (int(length.group(1)) * 3600 + int(length.group(2)) * 60 + float(length.group(3))) if length else 0.0
    starts = [float(x) for x in re.findall(r"silence_start:\s*(-?\d+(?:\.\d+)?)", err)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*(-?\d+(?:\.\d+)?)", err)]
    runs, at = [], 0.0
    for k, s in enumerate(starts):
        if s - at > 0.05:
            runs.append((at, s))
        at = ends[k] if k < len(ends) else total
    if total - at > 0.05:
        runs.append((at, total))
    return runs


def recover_missing_speech(segments: list, script: str, runs: list, log=None, min_gap: float = 2.0,
                           letters_per_second: float = 11.0) -> list:
    """Put back script lines that Whisper skipped although the audio is speaking there.

    Between two heard sentences the script may hold more text than was heard (Whisper dropped it);
    when the audio really has speech in that gap, the missing script text is split into its
    spoken lines and narration and spread over the gap's speech, each starting where speech starts
    after a pause.  Gaps with no matching sound (narrator skipped the text) stay empty."""
    text = re.sub(r"\s+", " ", script)
    anchors, cursor = [], 0
    for seg in segments:
        heard = str(seg["text"]).strip()
        found = text.find(heard, cursor) if heard else -1
        if 0 <= found - cursor <= 800:
            anchors.append((found, found + len(heard)))
            cursor = found + len(heard)
        else:
            anchors.append(None)
    speak = re.compile(r"([^\s:：“”\"]{1,40})\s*[:：]\s*[“\"](.+?)[”\"]")
    out, added = [], 0
    for i, seg in enumerate(segments):
        out.append(seg)
        nxt = segments[i + 1] if i + 1 < len(segments) else None
        if nxt is None or anchors[i] is None or anchors[i + 1] is None:
            continue
        g0, g1 = float(seg["end"]), float(nxt["start"])
        missing = text[anchors[i][1]:anchors[i + 1][0]].strip()
        letters = len(_NOT_MATCHED.sub("", missing))
        if letters < 8 or g1 - g0 < min_gap:
            continue
        inside = [(max(a, g0), min(b, g1)) for a, b in runs if b > g0 and a < g1 and min(b, g1) - max(a, g0) > 0.05]
        spoken = sum(b - a for a, b in inside)
        if spoken < max(1.5, 0.5 * letters / letters_per_second):
            continue  # not enough sound for that much text: the narrator left it out
        units, last = [], 0
        for m in speak.finditer(missing):
            if m.start() > last:
                units.append(missing[last:m.start()].strip())
            units.append(m.group(2).strip())
            last = m.end()
        if last < len(missing):
            units.append(missing[last:].strip())
        units = [u for u in units if len(_NOT_MATCHED.sub("", u)) >= 2]
        if not units:
            continue
        weight = [len(_NOT_MATCHED.sub("", u)) for u in units]
        silence_ends = [inside[k + 1][0] for k in range(len(inside) - 1)]  # where speech resumes after a pause
        cum, begins = 0.0, [inside[0][0]]
        for w in weight[:-1]:
            cum += w
            target = spoken * cum / sum(weight)  # position on the speech-only clock
            at, wall = target, inside[-1][1]
            for a, b in inside:
                if at <= b - a:
                    wall = a + at
                    break
                at -= b - a
            near = min(silence_ends, key=lambda s: abs(s - wall), default=None)
            begins.append(near if near is not None and abs(near - wall) <= 2.0 else wall)
        ends = begins[1:] + [inside[-1][1]]
        for u, a, b in zip(units, begins, ends):
            if b > a:
                last_run = max((rb for ra, rb in inside if ra < b), default=b)
                out.append({"start": round(a, 2), "end": round(b, 2), "text": u,
                            "spoken_end": round(min(b, last_run), 2)})  # where the voice really stops
                added += 1
    if added and callable(log):
        log(f"กู้เสียงพูดที่ Whisper ทิ้ง {added} ท่อน จากบท (เสียงในไฟล์ยังพูดอยู่ช่วงนั้น)")
    return sorted(out, key=lambda s: (float(s["start"]), float(s["end"])))


def cut_part_from_full(script: str, heard: str) -> str:
    """The part of a whole-story script that the narration covers (by where its first and last words
    are found), extended to whole lines. "" when the script is not much longer than the narration."""
    from snapgen_story_timeline import _position
    keep = [i for i, ch in enumerate(script) if not _NOT_MATCHED.match(ch)]
    full = "".join(script[i] for i in keep)
    words = _NOT_MATCHED.sub("", heard or "")
    if len(words) < 40 or len(full) < len(words) * 1.6:
        return ""
    head, tail = words[:60], words[-60:]
    start = _position(full, head)
    end = _position(full, tail, max(0, start)) if start >= 0 else -1
    if start < 0 or end < 0:
        return ""
    a = keep[start]
    b = keep[min(len(keep) - 1, end + len(tail) - 1)] + 1
    a = script.rfind("\n", 0, a) + 1
    nl = script.find("\n", b)
    b = len(script) if nl < 0 else nl
    return script[a:b].strip()


def repair_transcript(segments: list, script: str) -> tuple[list, bool]:
    """Transcripts corrected before the length limit: a sentence may hold the next sentences' script text
    (shots then come early and repeat). Match again from what Whisper really heard (its word pieces)."""
    def letters(text):
        return len(_NOT_MATCHED.sub("", str(text or "")))

    heard = ["".join(str(w[2]) for w in s.get("words") or [] if len(w) >= 3) for s in segments]
    swollen = any(h and letters(s["text"]) > letters(h) * 1.6 + 10 for s, h in zip(segments, heard))
    if not swollen or not all(heard) or not script:
        return segments, False
    raw = [dict(s, text=h) for s, h in zip(segments, heard)]
    return correct_with_script(raw, script), True


def limit_scenes(scenes: list, target: int, duration: float) -> list:
    """Merge the shortest scenes into the previous one until ``target`` remain."""
    scenes = list(scenes)
    while len(scenes) > max(1, target):
        durs = segment_durations([s["start"] for s in scenes], duration)
        # Short punchy shots GPT marked as highlights stay; merge ordinary ones first.
        plain = [i for i in range(1, len(scenes)) if not scenes[i].get("highlight")] or list(range(1, len(scenes)))
        shortest = min(plain, key=lambda i: durs[i])
        del scenes[shortest]
    return scenes


VIDEO_AUTO_MODEL = "grok-lower"
VIDEO_GROK_LOWER_MODEL = "grok-lower"
VIDEO_GROK_LITE_MODEL = "grok-1.5-lite"
VIDEO_MODEL_LABELS = {
    "auto": "อัตโนมัติ (Grok / Vela)",
    VIDEO_GROK_LOWER_MODEL: "Grok Lower · 1080p",
    VIDEO_GROK_LITE_MODEL: "Grok Lite · 720p / 1080p",
}
VIDEO_MUSE_MODEL = "muse-ai-video"
VIDEO_MUSE_LABEL = "Muse AI · 10s"
VIDEO_MUSE_SECONDS = 10
VIDEO_MODEL_LABELS[VIDEO_MUSE_MODEL] = VIDEO_MUSE_LABEL
VIDEO_CHEAP_MODEL = "vela-ai-video"
GROK_CLIP_SECONDS = (6, 10, 15)  # lengths grok-lower accepts; AI Slow 2x doubles a clip
VELA_CLIP_SECONDS = 5  # vela-ai-video only makes 5 s
VIDEO_AUTO_AVG_SECONDS = 8  # average shot length used to size the plan
CLIP_CHOICE_LABELS = {0: "อัตโนมัติ (ตามความยาวช็อต)", 6: "6 วินาที", 10: "10 วินาที", 15: "15 วินาที"}
VIDEO_RESOLUTIONS = ("1080p", "720p")  # Auto defaults to full HD; lower resolution requires explicit selection.
VIDEO_PRICE_MODELS = ("grok-1.5-lite", "grok-lower", "sd-2-lower", "sd-2-5-lower", "muse-ai-video")
SHOT_LIMIT = 12.0  # longer shots are split into continuing shots
CLIP_STRETCH = 1.15  # a clip may be slowed this much unnoticed to fill its shot
# Economy (Slow 2x on every shot): fewer, longer shots — one clip (grok 10 s + Slow 2x) covers up to 20 s.
ECONOMY_TARGET = 14.0
ECONOMY_LIMIT = 20.0
ECONOMY_NOTE = (
    ". โหมดประหยัด Slow 2×: วิเคราะห์เสียงบรรยายทั้งช่วงและวางแผนช็อตยาวประมาณ 12–20 วินาที "
    "โดยแต่ละคลิป AI ต้องเล่าเหตุการณ์และการเปลี่ยนแปลงที่เสียงกล่าวถึงภายในช่วงเวลาของคลิปนั้นได้จริง "
    "เริ่มภาพด้วยสถานการณ์ต้นช่วง แล้วกำหนดการเคลื่อนไหว/การกระทำและตอนจบให้สอดคล้องกับลำดับเสียง "
    "ห้ามยืดภาพคนนั่งนิ่งหรือภาพบรรยากาศจนเสียงเล่าถึงการกระทำหรือเหตุการณ์อื่นที่ภาพไม่แสดง "
    "หากสถานที่ ตัวละคร เหตุการณ์ หรือจังหวะการกระทำเปลี่ยนจนคลิปเดียวเล่าไม่ครบ ให้แยกช็อตก่อนถึงจุดนั้น "
    "เป้าหมายคือใช้คลิปที่ยิง AI ให้น้อยที่สุดโดยเล่าเรื่องครบ ไม่ใช่บังคับทุกคลิปให้ยาว 20 วินาที "
    "ฉากมีบทพูดที่ต้องขยับปากตรงเสียงห้ามสโลว์ ต้องใช้ความเร็วปกติ "
    "รักษาตัวละคร สถานที่ การเคลื่อนไหว และภาพต่อเนื่องระหว่างคลิป"
)


def pick_clip(length: float, slow_ok: bool, cheap_ok: bool = False, stretch: float = CLIP_STRETCH) -> tuple:
    """Cheapest (model, seconds, slow) whose finished clip covers ``length`` s of narration.

    For slow-eligible shots, always choose a Slow 2x candidate first.
    The lowest provider-billed duration that covers the narration wins;
    never buy a full-speed video when 6s+Slow2x can cover the same shot.
    Dialogue is not slow-eligible and retains natural lip-sync timing.
    """
    slows = (True,) if slow_ok else (False,)
    options = [(VIDEO_CHEAP_MODEL, VELA_CLIP_SECONDS, slow) for slow in slows] if cheap_ok else []
    options += [(VIDEO_AUTO_MODEL, s, slow) for s in GROK_CLIP_SECONDS for slow in slows]
    for model, seconds, slow in options:
        if seconds * (2 if slow else 1) * stretch >= length - CROSSFADE:
            return model, seconds, slow
    return options[-1]


def economy_auto_clip_choice(project: dict) -> int:
    """Economy is auto-duration, not the old fixed 10-second setting.

    A user's explicit fixed-length choice is honored only when economy is
    switched off. Paid clips are handled separately by assign_clips().
    """
    if project.get("economy", True):
        return 0
    return int(project.get("clip_choice") or 0)


def migrate_legacy_economy_default(project: dict) -> bool:
    """Repair the old hidden 10s default; do not change a manually selected one.

    Keep planned_clip_choice and all existing scene/image/clip receipts
    untouched. A completed plan does NOT need to be regenerated.
    """
    if (project.get("economy", True) and
            int(project.get("clip_choice") or 0) == 10 and
            not project.get("clip_choice_explicit")):
        project["clip_choice"] = 0
        project["auto_duration_migrated_from_10s"] = True
        return True
    return False


def clip_limit(scene: dict) -> float:
    """Longest shot one clip covers: 12 s, or 20 s (grok 10 s + Slow 2x) for slow shots."""
    return 20.0 if scene.get("slow") else SHOT_LIMIT


def assign_clips(scenes: list, duration: float, economy: bool = False, clip_choice: int = 0,
                 video_model: str | None = None) -> None:
    """Store each shot's model, clip length and Slow 2x choice from its narration length.

    ``economy``: every shot without a spoken line buys a short clip and plays it Slow 2x
    (about half the video credit), not only the shots GPT marked slow.
    """
    for scene, length in zip(scenes, segment_durations([s["start"] for s in scenes], duration)):
        scene["shot_seconds"] = length
        if scene.get("clip") and os.path.isfile(scene["clip"]):
            continue  # Completed paid assets retain their actual model/speed metadata.
        if scene.get("clip_uuid"):
            continue  # Provider already accepted this paid job: retain original timing until recovered.
        if scene.get("clip_fallback"):  # vela already failed here: stay on grok-lower
            scene["cheap"] = False
        spoken = bool(scene.get("dialogue"))  # dialogue: real speed, clip only trimmed, never slowed
        if economy and not spoken:
            scene["slow"] = True  # keep the shot design aligned with the slow-down actually rendered
        scene["clip_model"], scene["clip_seconds"], scene["clip_slow"] = pick_clip(
            length, (economy or bool(scene.get("slow"))) and not spoken, bool(scene.get("cheap")) and not spoken,
            1.0 if spoken else CLIP_STRETCH)
        if clip_choice and not spoken:  # the user fixed the clip length: every narration shot is that long, normal speed
            scene["clip_model"], scene["clip_seconds"], scene["clip_slow"] = VIDEO_AUTO_MODEL, int(clip_choice), False
            scene["slow"] = False
        if video_model in (VIDEO_GROK_LOWER_MODEL, VIDEO_GROK_LITE_MODEL):
            _, seconds, slow = pick_clip(length, (economy or bool(scene.get("slow"))) and not spoken,
                                         False, 1.0 if spoken else CLIP_STRETCH)
            if clip_choice and (not spoken or seconds < int(clip_choice)):
                seconds, slow = int(clip_choice), False
            scene["clip_model"], scene["clip_seconds"], scene["clip_slow"] = video_model, seconds, slow
        elif video_model == VIDEO_MUSE_MODEL:
            scene["clip_model"], scene["clip_seconds"], scene["clip_slow"] = VIDEO_MUSE_MODEL, VIDEO_MUSE_SECONDS, False
        elif video_model in SEEDANCE_MODELS:
            scene["clip_model"], scene["clip_seconds"], scene["clip_slow"] = auto_clip_settings(video_model, scene)


def clip_label(scene: dict) -> str:
    clip_model = scene.get("clip_model")
    model = (SEEDANCE_MODELS.get(clip_model) or
             (VIDEO_MUSE_LABEL if clip_model == VIDEO_MUSE_MODEL else None) or
             ("Grok Lite" if clip_model == VIDEO_GROK_LITE_MODEL else
              "Grok Lower" if clip_model == VIDEO_GROK_LOWER_MODEL else
              "vela" if clip_model == VIDEO_CHEAP_MODEL else "Grok"))
    return f"{model} {scene.get('clip_seconds', '?')}วิ" + (" สโลว์×2" if scene.get("clip_slow") else "")


def clip_summary(scenes: list) -> str:
    """'grok 10วิ = 4 คลิป, vela 5วิ สโลว์×2 = 3 คลิป' count of planned clips."""
    counts = {}
    for scene in scenes:
        counts[clip_label(scene)] = counts.get(clip_label(scene), 0) + 1
    return ", ".join(f"{label} = {n} คลิป" for label, n in sorted(counts.items(), key=lambda kv: kv[0]))


def split_long_scenes(scenes: list, duration: float, clip_seconds: float, max_factor: float = 1.6,
                      limit_for=None) -> list:
    """Video mode: a shot longer than ~1.6 clips becomes continuing sub-shots.

    A narration sentence can run 20 s while a clip lasts 6 s; one clip would
    otherwise be slowed and then frozen for most of that time. ``limit_for``
    gives a per-shot maximum instead (grok-lower: 15 s, 30 s with Slow 2x).
    """
    out = []
    durs = segment_durations([s["start"] for s in scenes], duration)
    for scene, length in zip(scenes, durs):
        parts = 1
        if limit_for is not None:
            limit = limit_for(scene)
            if length > limit:
                parts = int(-(-length // limit))
        elif clip_seconds > 0 and length > clip_seconds * max_factor:
            parts = int(-(-length // clip_seconds))
        for j in range(parts):
            piece = dict(scene, start=round(scene["start"] + j * length / parts, 2))
            if j:
                note = f" (ช็อตต่อเนื่อง {j + 1}/{parts} ของฉากเดียวกัน มุมกล้องต่างจากช็อตก่อน)"
                piece["prompt"] = scene["prompt"] + note
                piece["transition"] = "dissolve"
                piece["video_prompt"] = (scene.get("video_prompt") or "") + note
                piece["motion"] = MOTIONS[(MOTIONS.index(scene.get("motion", MOTIONS[0])) + j) % len(MOTIONS)] \
                    if scene.get("motion") in MOTIONS else MOTIONS[j % len(MOTIONS)]
            out.append(piece)
    return out


def segment_durations(starts: list, duration: float) -> list:
    ends = list(starts[1:]) + [duration]
    return [max(0.5, round(e - s, 3)) for s, e in zip(starts, ends)]


def clip_fit_filter(clip_seconds: float, target: float, width: int, height: int, spoken: bool = False) -> str:
    """Fit one AI clip to its narration slot: trim if long, slow (≤1.6x) then hold if short.
    A spoken line is never slowed: it plays at real speed from the line's first word (mouths match
    the voice), and only its last frame is held if the slot is longer."""
    factor = 1.0
    if clip_seconds > 0 and clip_seconds < target and not spoken:
        factor = min(1.6, target / clip_seconds)
    hold = max(0.0, target - clip_seconds * factor)
    vf = (f"setpts={factor:.4f}*PTS,fps={FPS},"
          f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}")
    if hold > 0.01:
        vf += f",tpad=stop_mode=clone:stop_duration={hold + 0.2:.3f}"
    return vf + f",trim=duration={target:.3f},setpts=PTS-STARTPTS,format=yuv420p"


def zoompan_filter(motion: str, frames: int, width: int, height: int, steady: bool = False,
                   film: bool = False) -> str:
    frames = max(1, int(frames))
    progress = f"on/{frames}"
    centre_x, centre_y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    step = STEADY_ZOOM_PER_SECOND / FPS
    total = min(STEADY_ZOOM_MAX, step * frames)
    if steady and motion == "zoom_out":
        z, x, y = f"{1 + total:.5f}-{step:.7f}*on", centre_x, centre_y
    elif steady and motion != "still":
        z, x, y = f"1+{step:.7f}*on", centre_x, centre_y
    elif motion == "still":
        z, x, y = "1", centre_x, centre_y
    elif motion == "zoom_out":
        z, x, y = f"1.15-0.15*{progress}", centre_x, centre_y
    elif motion == "pan_left":
        z, x, y = "1.12", f"(iw-iw/zoom)*(1-{progress})", centre_y
    elif motion == "pan_right":
        z, x, y = "1.12", f"(iw-iw/zoom)*{progress}", centre_y
    else:
        z, x, y = f"1+0.15*{progress}", centre_x, centre_y
    big_w, big_h = width * 2, height * 2
    return (
        (FILM_GRADE + "," if film and FILM_GRADE else "") +
        f"scale={big_w}:{big_h}:force_original_aspect_ratio=increase,crop={big_w}:{big_h},"
        f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={width}x{height}:fps={FPS},"
        + (FILM_FRAME + "," if film else "") + "format=yuv420p"
    )


# How one shot gives way to the next: (FFmpeg xfade effect, seconds).
TRANSITIONS = {
    "dissolve": ("fade", 0.8),        # soft overlap: the same scene continues
    "fadeblack": ("fadeblack", 1.2),  # dip to black: new place, time of day, time jump
    "cut": ("fade", 0.12),            # near-cut: hits and fast action
}


def transition_into(previous: dict | None, scene: dict) -> str:
    """The transition into ``scene``: GPT's choice, else dip to black when the place changes."""
    chosen = str(scene.get("transition") or "").strip().lower()
    if chosen in TRANSITIONS:
        return chosen
    before, now = str((previous or {}).get("location") or "").strip(), str(scene.get("location") or "").strip()
    return "fadeblack" if before and now and before != now else "dissolve"


def narrate_render_plan(project, width, height):
    """Frame-aligned bodies and boundaries; motion keeps its original shot offset."""
    import hashlib
    scenes = project.get("scenes") or []
    if not scenes:
        raise RuntimeError("ยังไม่มีฉากสำหรับตัดต่อ")
    total = round(float(project["duration"]) * FPS)
    starts = [0] + [round(float(s["start"]) * FPS) for s in scenes[1:]] + [total]
    intervals = [b - a for a, b in zip(starts, starts[1:])]
    if any(n <= 0 for n in intervals):
        raise RuntimeError("เวลาฉากต้องเรียงจากน้อยไปมากและไม่ซ้ำกัน")
    kinds = [transition_into(scenes[i - 1] if i else None, s) for i, s in enumerate(scenes)]
    incoming = [0] + [min(round(TRANSITIONS[kinds[i]][1] * FPS), intervals[i - 1], intervals[i])
                       for i in range(1, len(scenes))]
    full = [n + (incoming[i + 1] if i + 1 < len(scenes) else 0) for i, n in enumerate(intervals)]
    style = STYLES.get(project.get("style_mode") or "ปกติ", STYLES["ปกติ"])
    film = bool(project.get("film", style.get("film", False)))
    sources, hashes = [], []
    for i, scene in enumerate(scenes):
        source = Path(scene.get("image") or "")
        if not source.is_file():
            raise RuntimeError(f"ฉาก {i + 1} ยังไม่มีรูป — เลือกหรือวางรูปก่อนตัดต่อ")
        sources.append(str(source.absolute()))
        hashes.append(hashlib.sha256(source.read_bytes()).hexdigest())

    def piece_filter(i, offset, count):
        motion = "still" if style["still"] else scenes[i].get("motion", "zoom_in")
        if style.get("zoom_only"):
            motion = ("zoom_in", "zoom_out")[i % 2]
        vf = zoompan_filter(motion, full[i], width, height,
                            steady=bool(style.get("zoom_only")), film=film)
        vf = re.sub(r"\bon\b", f"(on+{offset})", vf)
        return vf.replace(f":d={full[i]}:", f":d={count}:")

    pieces = []
    for i, scene in enumerate(scenes):
        count = incoming[i]
        if count:
            pieces.append({"id": f"transition_{i:04d}", "scene": i, "start": starts[i], "frames": count,
                "inputs": sources[i - 1:i + 1], "hashes": hashes[i - 1:i + 1],
                "filters": [piece_filter(i - 1, intervals[i - 1], count), piece_filter(i, 0, count)],
                "effect": TRANSITIONS[kinds[i]][0]})
        count = intervals[i] - incoming[i]
        if count:
            pieces.append({"id": f"body_{i:04d}", "scene": i, "start": starts[i] + incoming[i], "frames": count,
                "inputs": [sources[i]], "hashes": [hashes[i]], "filters": [piece_filter(i, incoming[i], count)]})
    assert sum(p["frames"] for p in pieces) == total
    return pieces


def render_narrate_cached(project, folder, ffmpeg, force=False, log=None, progress=None, check_stop=None):
    """Persist independent scene/boundary clips and join them without video encoding."""
    import hashlib
    import uuid
    from concurrent.futures import as_completed
    log, progress, check_stop = log or (lambda _m: None), progress or (lambda _f, _m: None), check_stop or (lambda: None)
    folder = Path(folder).absolute()
    audio = Path(project.get("audio") or "").absolute()
    if not audio.is_file():
        raise RuntimeError("ไม่พบไฟล์เสียงบรรยาย — เลือกไฟล์เสียงก่อนตัดต่อ")
    cache = folder / "_render_cache"
    cache.mkdir(exist_ok=True)
    width, height = narrate_video_size(project)
    pieces = narrate_render_plan(project, width, height)
    encoder_label, encoder_args = video_encoder(ffmpeg)
    encode = [*encoder_args, "-bf", "0", "-pix_fmt", "yuv420p", "-r", str(FPS), "-video_track_timescale", "12800"]
    manifest_path = cache / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("version") != 1:
            manifest = {"version": 1, "pieces": {}}
    except (OSError, ValueError):
        manifest = {"version": 1, "pieces": {}}
    records = manifest.setdefault("pieces", {})
    subtitle = ""
    if project.get("subtitles"):
        segments = json.loads((folder / "transcript.json").read_text(encoding="utf-8"))
        subtitle = build_ass(segments, width, height)
        (cache / "subs.ass").write_text(subtitle, encoding="utf-8")
        fonts = Path(__file__).resolve().parent.parent / "assets" / "fonts"
        if fonts.is_dir():
            shutil.copytree(fonts, cache / "fonts", dirs_exist_ok=True)
    sub_hash = hashlib.sha256(subtitle.encode("utf-8")).hexdigest()
    ffstat = Path(ffmpeg).stat()
    version = [1, str(ffmpeg), ffstat.st_size, ffstat.st_mtime_ns, width, height, FPS, encode, sub_hash]
    for piece in pieces:
        spec = [version, piece["hashes"], piece["filters"], piece["frames"], piece.get("effect"),
                piece["start"] if subtitle else None]
        if "effect" in piece:
            spec.append("xfade-cfr-v1")
        piece["signature"] = hashlib.sha256(json.dumps(spec, ensure_ascii=False).encode("utf-8")).hexdigest()
        piece["file"] = cache / (piece["id"] + ".mp4")

    def reusable(piece):
        old = records.get(piece["id"], {})
        try:
            stat = piece["file"].stat()
            return (not force and old.get("signature") == piece["signature"] and
                    old.get("size") == stat.st_size and old.get("mtime_ns") == stat.st_mtime_ns and stat.st_size > 0)
        except OSError:
            return False

    todo = [p for p in pieces if not reusable(p)]
    body_count = sum(p["id"].startswith("body") for p in todo)
    transition_count = len(todo) - body_count
    log(f"{'เรนเดอร์ใหม่ทั้งหมด' if force else 'อัปเดตเฉพาะที่แก้'}: ทำใหม่ {body_count} ฉาก / "
        f"{transition_count} รอยต่อ · ใช้แคช {len(pieces) - len(todo)} ส่วน · {width}×{height} · {encoder_label}")
    progress(0, f"ทำใหม่ {body_count} ฉาก / {transition_count} รอยต่อ · ใช้ส่วนเดิม {len(pieces) - len(todo)} ส่วน")
    manifest_lock = threading.Lock()

    def save_manifest():
        temp = manifest_path.with_suffix(".tmp")
        temp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, manifest_path)

    def run(args):
        check_stop()
        proc = subprocess.Popen([str(ffmpeg), "-y", "-hide_banner", "-loglevel", "error",
                                 "-filter_threads", "1", "-filter_complex_threads", "1", *args],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=str(cache),
                                creationflags=LOW_PRIORITY)
        while True:
            try:
                _out, error = proc.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                try:
                    check_stop()
                except BaseException:
                    proc.terminate()
                    proc.communicate()
                    raise
        if proc.returncode:
            raise RuntimeError("FFmpeg: " + error.decode("utf-8", "replace")[-1000:])

    def render_piece(piece):
        check_stop()
        temp = cache / (piece["id"] + "." + uuid.uuid4().hex + ".partial.mp4")
        args = []
        for source in piece["inputs"]:
            args += ["-i", source]
        if "effect" in piece:
            normalize = f"setpts=PTS-STARTPTS,fps={FPS},settb=1/{FPS}"
            graph = (f"[0:v]{piece['filters'][0]},{normalize}[a];"
                     f"[1:v]{piece['filters'][1]},{normalize}[b];"
                     f"[a][b]xfade=transition={piece['effect']}:duration={piece['frames'] / FPS:.8f}:offset=0[v]")
        else:
            graph = f"[0:v]{piece['filters'][0]}[v]"
        if subtitle:
            graph += (f";[v]setpts=PTS+{piece['start'] / FPS:.8f}/TB,ass=subs.ass:fontsdir=fonts,"
                      "setpts=PTS-STARTPTS[out]")
        else:
            graph += ";[v]null[out]"
        try:
            run([*args, "-filter_complex", graph, "-map", "[out]", "-an", "-frames:v", str(piece["frames"]),
                 *encode, str(temp)])
            if [hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in piece["inputs"]] != piece["hashes"]:
                raise RuntimeError("ไฟล์รูปเปลี่ยนระหว่างตัดต่อ — รอวางไฟล์ให้เสร็จแล้วกดอัปเดตเฉพาะที่แก้")
            os.replace(temp, piece["file"])
            stat = piece["file"].stat()
            with manifest_lock:
                records[piece["id"]] = {"signature": piece["signature"], "size": stat.st_size,
                                        "mtime_ns": stat.st_mtime_ns, "frames": piece["frames"]}
                save_manifest()
        finally:
            temp.unlink(missing_ok=True)

    workers = min(4, max(2, (os.cpu_count() or 4) // 2))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {pool.submit(render_piece, p): p for p in todo}
        for n, future in enumerate(as_completed(pending), 1):
            try:
                future.result()
            except BaseException:
                for queued in pending:
                    queued.cancel()
                raise
            progress(0.9 * n / max(1, len(todo)), f"ทำส่วนที่เปลี่ยน {n}/{len(todo)} · ใช้ส่วนเดิม {len(pieces) - len(todo)} ส่วน")
    check_stop()
    concat = cache / "concat.txt"
    concat.write_text("".join("file '" + str(p["file"]).replace("\\", "/").replace("'", "'\\''") +
                             f"'\nduration {p['frames'] / FPS:.8f}\n" for p in pieces), encoding="utf-8")
    name = safe_name(Path(project.get("script") or folder.name).stem)
    final = folder / f"{name}_เล่าภาพ_{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:8]}.mp4"
    temp_final = final.with_name(final.stem + ".partial.mp4")
    progress(0.94, "ประกอบคลิปที่เก็บไว้และใส่เสียง — ไม่เข้ารหัสภาพทั้งเรื่องซ้ำ")
    try:
        run(["-f", "concat", "-safe", "0", "-i", str(concat), "-i", str(audio),
             "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
             "-t", f"{sum(p['frames'] for p in pieces) / FPS:.8f}", "-movflags", "+faststart", str(temp_final)])
        os.replace(temp_final, final)
    finally:
        temp_final.unlink(missing_ok=True)
    manifest["last_output"] = str(final)
    manifest["stats"] = {"scenes_rendered": body_count, "transitions_rendered": transition_count,
                         "pieces_reused": len(pieces) - len(todo), "force": bool(force)}
    save_manifest()
    project["last_video"] = str(final)
    project["last_video_size"] = [width, height]
    project["last_render_stats"] = manifest["stats"]
    log(f"✓ วิดีโอเสร็จ: {final}")
    return str(final)


def xfade_graph(lengths: list, fade: float = CROSSFADE, kinds: list | None = None) -> tuple[str, float]:
    """filter_complex chaining inputs 0..n-1 with transitions; returns (graph, output length).

    ``kinds[i]`` is the transition into input i (``kinds[0]`` unused); each
    input's length must already include the overlap with the next input.
    """
    if len(lengths) == 1:
        return "[0:v]null[vout]", lengths[0]
    # Normalize before xfade, not only at the encoder: setpts / some decoders
    # can leave an unspecified input frame rate (1/0) on other FFmpeg builds.
    parts = [f"[{i}:v]setpts=PTS-STARTPTS,fps={FPS},settb=1/{FPS},format=yuv420p[n{i}]"
             for i in range(len(lengths))]
    label, elapsed = "[n0]", lengths[0]
    for i in range(1, len(lengths)):
        out = "[vout]" if i == len(lengths) - 1 else f"[x{i}]"
        effect, seconds = TRANSITIONS.get((kinds or [])[i] if kinds and i < len(kinds) else "", ("fade", fade))
        offset = max(0.0, elapsed - seconds)
        parts.append(f"{label}[n{i}]xfade=transition={effect}:duration={seconds}:offset={offset:.3f}{out}")
        label = out
        elapsed = offset + lengths[i]
    return ";".join(parts), elapsed


def ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def build_ass(segments: list, width: int, height: int, font: str = "Noto Sans Thai") -> str:
    size = round(height * (0.048 if width > height else 0.035))
    margin = round(height * 0.06)
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {width}", f"PlayResY: {height}", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, Bold, Italic, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{font},{size},&H00FFFFFF,&H00000000,&H64000000,0,0,1,{max(2, size // 14)},1,2,60,60,{margin},222",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for seg in segments:
        text = re.sub(r"\s+", " ", str(seg.get("text") or "")).strip().replace("{", "(").replace("}", ")")
        if text:
            lines.append(f"Dialogue: 0,{ass_time(seg['start'])},{ass_time(seg['end'])},Default,,0,0,0,,{text}")
    return "\n".join(lines) + "\n"


def analysis_request(script: str) -> str:
    """Step 1 of the Prompt-Ref Context method: facts with evidence from the script."""
    return (
        "อ่าน FULL STORY ด้านล่างทั้งเรื่องแล้วสรุปข้อเท็จจริงก่อน โดยยังไม่ต้องสร้าง SnapGen Context. ตอบ JSON เท่านั้น: "
        '{"summary":"","protagonist":{"name":"","evidence":[]},"characters":'
        '[{"name":"","role":"","importance":"main|supporting|minor","is_group":false,"evidence":[]}],'
        '"locations":[{"name":"","evidence":[]}],"props":[{"name":"","evidence":[]}]} '
        "ระบุตัวเอกและตัวละครจากสิ่งที่พูดหรือกระทำในเนื้อเรื่องจริง พร้อมข้อความหลักฐานสั้นๆ จากบท. "
        "ถ้าผู้เล่าบอกชื่อตัวเอง เช่น 'ผมชื่อ ...' ให้ใช้ชื่อนั้น. "
        "คำในวงเล็บท้ายหัวเรื่องเป็น metadata เว้นแต่ปรากฏเป็นบุคคลในเนื้อเรื่องด้วย. "
        "importance: main = ตัวที่เรื่องเดินตาม, supporting = มีบทบาทและปรากฏหลายช่วง, minor = ผ่านมาสั้นๆ. "
        "is_group = true เมื่อเป็นกลุ่มคนไม่มีตัวตนเฉพาะ เช่น ชาวบ้าน ทหาร ฝูงชน. "
        "ถ้าตัวละครมีหลายช่วงวัยที่หน้าตาต่างกันมาก ให้แยกเป็นคนละรายการ เช่น 'นายจำนง (วัยหนุ่ม)' กับ 'นายจำนง (วัย 50)'. "
        "เก็บตัวละคร สถานที่ และพร็อพที่มีผลต่อเหตุการณ์ให้ครบ.\n\nFULL STORY:\n" + script
    )


FACE_SAFE_CAMERA_RULE = (
    "กฎป้องกันหน้าเพี้ยนสำหรับภาพที่มีตัวละคร: ถ้ามีตัวละครหรือมีคนในเฟรม "
    "ต้องใช้ Medium Shot, Medium Two-Shot, Medium Close-Up หรือ Close-Up "
    "ให้ใบหน้าตัวละครสำคัญใหญ่พอมองเห็นตา จมูก และปากชัด โดยให้ตัวละครอยู่ด้านหน้า "
    "ห้ามใช้ Extreme Wide, Wide Shot, Long Shot หรือเลนส์มุมกว้าง 24mm/28mm กับช็อตที่มีตัวละคร; "
    "อนุญาตมุมกว้างเฉพาะภาพตั้งสถานที่/วิวที่ไม่มีตัวละครจริง (shot_type=scenery, has_people=false, characters=[]). "
    "ถ้าต้องแสดงวิวหรือสิ่งมีชีวิตไกลร่วมกับคน ให้คนอยู่ foreground ขนาดกลาง "
    "และให้วิว/สิ่งมีชีวิตอยู่ background โดยรักษาตำแหน่งซ้ายขวา ห้ามลบหรือสลับตัวละคร "
    "ไม่ต้องเปลี่ยนมุมภาพเพียงเพราะช็อตก่อนหน้าเป็นขนาดเดียวกัน; สลับแสง มุมสายตา "
    "หรือภาพแทรกแทนได้. "
)
# Camera choice belongs to GPT's film direction; never randomize camera angles.
GPT_STORYBOARD_CAMERA_CHOICE = (
    "กำกับมุมกล้องตามเนื้อเรื่อง: ให้ GPT ผู้กำกับภาพเลือกมุมกล้องแต่ละช็อตเองจากเหตุการณ์ "
    "จุดสนใจ อารมณ์ การเคลื่อนไหว ตำแหน่งตัวละคร และความต่อเนื่องกับช็อตข้างเคียง. "
    "ไม่จำกัดแค่มุมหน้าตรง: ใช้มุมแอบถ่ายหรือแอบมอง (observational viewpoint), "
    "มุมแคนดิด (candid), มุมสูง (high angle), มุมก้ม, มุมเงย (low angle), "
    "มุมด้านข้าง, มุมเฉียง, over-the-shoulder, POV หรือมุมอื่นได้ถ้ามีเหตุผลตามบท. "
    "ไม่สุ่มมุม ไม่วนมุมตามรายการ ไม่บังคับให้ใช้ครบ และไม่เปลี่ยนมุมเพียงเพื่อไม่ให้ซ้ำ. "
    "มุมที่เลือกต้องให้เห็นการกระทำสำคัญ รักษาใบหน้าและตัวละครตามเรฟ "
    "ตำแหน่งซ้ายขวา ทิศทางจอ และความต่อเนื่องของแสงกับสถานที่. "
    "คำว่าแอบถ่ายหรือแคนดิดหมายถึงวิธีวางกล้องของหนัง ไม่ใช่เพิ่มคนถือกล้องเข้าฉาก. "
)
_UNSAFE_CAMERA_SIZE = re.compile(
    r"(?i)\bextreme\s+wide(?:\s+establishing)?\s+shot\b"
    r"|\bwide(?:\s+establishing)?\s+shot\b"
    r"|\b(?:extreme\s+)?long\s+shot\b|\bestablishing\s+shot\b"
    r"|\bmedium\s+wide\s+shot\b|\bextreme\s+wide\s+angle\s+shot\b"
    r"|ช็อตกว้าง(?:มาก|สุด)?|ช็อตมุมกว้าง|ภาพกว้างมาก|ภาพมุมกว้าง|ช็อตระยะไกล|มุมกล้องระยะไกล"
)
_SAFE_CAMERA_SIZE = re.compile(
    r"(?i)\bmedium(?:[\s-]+two)?(?:[\s-]+close[- ]?up)?[\s-]+shot\b"
    r"|\bmedium\s+close[- ]?up\b|\bclose[- ]?up\b"
    r"|ช็อตกลาง|ช็อตใกล้|โคลสอัพ|ภาพครึ่งตัว"
)
_UNSAFE_FACE_LENS = re.compile(r"(?i)\b(?:18|20|21|24|28)\s*mm\b")


def enforce_face_safe_framing(scene: dict) -> bool:
    """Normalize camera size for character shots *before* generating any images.

    Keep pure scenery untouched; do not modify existing media, refs, motion or scene blocking.
    Return whether this changed the planned still-image prompt.
    """
    people = scene.get("has_people") is True
    characters = bool(scene.get("characters"))
    if (scene.get("shot_type") == "scenery" and scene.get("has_people") is False
            and not characters and not scene.get("dialogue")):
        return False
    if not (people or characters or scene.get("dialogue") or scene.get("shot_type") == "character"):
        return False
    original = str(scene.get("prompt") or "").strip()
    if not original:
        return False
    fixed = _UNSAFE_CAMERA_SIZE.sub("Medium Shot", original)
    fixed = _UNSAFE_FACE_LENS.sub("50mm", fixed)
    if not _SAFE_CAMERA_SIZE.search(fixed):
        fixed = "ภาพยนตร์ช็อตกลาง Medium Shot เลนส์ 50mm เห็นใบหน้าตัวละครชัดเจน. " + fixed
    if fixed == original:
        return False
    # The director may also say "keep the original composition". Explicitly
    # preserve blocking while changing *camera distance*, so the old wide
    # instruction cannot win over the corrected shot size.
    fixed += (
        " [กำหนดระยะภาพใหม่ให้มีลำดับความสำคัญสูงกว่าระยะกล้องเดิม: "
        "ตัวละครหลักอยู่ด้านหน้าและมีใบหน้าใหญ่พอเห็นดวงตา จมูก ปากอย่างชัดเจน "
        "ห้ามทำตัวละครเป็นร่างเล็กในภูมิทัศน์. หากมีทะเล เมือง หรือสัตว์ขนาดใหญ่ "
        "ให้สิ่งเหล่านั้นอยู่ด้านหลังในเฟรมแทนการถอยกล้องออกไกล "
        "รักษาตำแหน่งซ้าย-ขวา ตัวละคร ชุด สีหน้า และเหตุการณ์เดิม.]"
    )
    scene.setdefault("prompt_before_face_framing", original)
    scene["prompt"] = fixed
    return True


# The one-click "GPT ช่วยแก้" button only changes the camera on existing pictures.
# It must not accept a wholesale GPT rewrite of style, character, blocking, or story.
_CAMERA_REPAIR_LABELS = {
    "keep": None,
    "medium": "Medium Shot",
    "medium_two": "Medium Two-Shot",
    "medium_close": "Medium Close-Up",
    "close": "Close-Up",
}


def apply_camera_only_refinement(scene: dict, camera: str) -> bool:
    """Apply a bounded camera change, preserving every other scene prompt detail."""
    if camera not in _CAMERA_REPAIR_LABELS:
        raise ValueError("GPT ไม่ได้เลือกระยะกล้องที่รู้จัก — ไม่บันทึกการแก้")
    original = str(scene.get("prompt") or "").strip()
    if not original:
        return False
    if (scene.get("shot_type") == "scenery" and scene.get("has_people") is False
            and not scene.get("characters") and not scene.get("dialogue")):
        return False  # Genuine establishing scenery can remain wide.
    if not (scene.get("characters") or scene.get("has_people") is True
            or scene.get("dialogue") or scene.get("shot_type") == "character"):
        return False
    if camera == "keep":
        if not _UNSAFE_CAMERA_SIZE.search(original):
            return False
        camera = "medium"  # Never leave an explicitly unsafe character shot wide.
    label = _CAMERA_REPAIR_LABELS[camera]
    if _UNSAFE_CAMERA_SIZE.search(original):
        fixed = _UNSAFE_CAMERA_SIZE.sub(label, original, count=1)
    elif _SAFE_CAMERA_SIZE.search(original):
        fixed = _SAFE_CAMERA_SIZE.sub(label, original, count=1)
    else:
        fixed = f"{label} เลนส์ 50mm. " + original
    fixed = _UNSAFE_FACE_LENS.sub("50mm", fixed, count=1)
    if fixed == original:
        return False
    fixed += (
        " [ปรับเฉพาะระยะกล้อง: ให้เห็นใบหน้าตัวละครหลักชัดเจน; "
        "คงตัวละครเดิม ใบหน้า ชุด สถานที่ เวลา แสง โทนสี สไตล์ภาพ "
        "การกระทำ ทิศทางสายตา ตำแหน่งซ้ายขวา และความต่อเนื่องกับช็อตก่อนหลังทุกประการ.]"
    )
    scene.setdefault("prompt_before_refine", original)
    scene["prompt"] = fixed
    return True


def backup_image_before_gpt_refine_redraw(scene: dict, folder, index: int) -> str:
    """Save the original image before a confirmed paid redraw; media is never overwritten first."""
    current = str(scene.get("image") or "")
    if not current or not Path(current).is_file():
        return ""
    target_dir = Path(folder) / "_recovery" / "gpt_help_originals"
    target_dir.mkdir(parents=True, exist_ok=True)
    original = Path(current)
    target = target_dir / f"scene_{index + 1:03d}_{time.time_ns()}{original.suffix or '.png'}"
    shutil.copy2(original, target)
    scene.setdefault("image_history", []).append({
        "image": str(target),
        "clip": scene.get("clip"),
        "prompt": scene.get("prompt_before_refine") or scene.get("prompt"),
    })
    return str(target)


def camera_repair_request(scene: dict, story: str, style: str) -> str:
    """GPT judges the camera only; it cannot replace the scene's visual style."""
    return (
        "คุณเป็นผู้ตรวจมุมกล้องของภาพยนตร์เรื่องเดิม ดูภาพช็อตปัจจุบันที่แนบ (ถ้ามี) "
        "เทียบกับพรอมป์และข้อมูลฉาก แล้วตัดสินว่าใบหน้าตัวละครสำคัญเล็กเกินไปเพราะมุมกล้องหรือไม่. "
        "เลือกเฉพาะระยะกล้องที่เหมาะ ไม่ต้องเขียนพรอมป์ใหม่ ไม่แก้ใบหน้าหรือสี/สไตล์ด้วยจินตนาการ. "
        "ตอบ JSON เท่านั้น {\"camera\":\"keep|medium|medium_two|medium_close|close\",\"reason\":\"...\"}. "
        "ถ้าเป็นฉากวิวล้วนไม่มีคนให้ตอบ keep. ถ้าช็อตมีคนและต้นฉบับเป็น extreme wide / "
        "wide / long shot ให้เลือกระยะ medium หรือใกล้กว่านั้น. ถ้าภาพเดิมมีหน้าชัดอยู่แล้วให้ตอบ keep. "
        "ถ้ามีหลายตัวละครให้พิจารณา medium_two เพื่อรักษาตำแหน่งทั้งสองคน. "
        "ข้อห้ามเด็ดขาด: เปลี่ยนโทนสี สไตล์ เสื้อผ้า อายุ หน้าตา สถานที่ แสง เวลา เนื้อเรื่อง "
        "จำนวนตัวละคร หรือตำแหน่งซ้ายขวา; ห้ามเปลี่ยน scene type เพื่อทำให้ภาพกว้าง. "
        f"\nรูปแบบภาพและกฎของเรื่องที่ล็อกไว้: {style}"
        f"\n{story}\nพรอมป์ภาพเดิม: {scene.get('prompt') or ''}"
    )


def cinematographer_request(rows: list, previous: str, era: str, horror: bool) -> str:
    """เล่าภาพ: the director of photography reworks planned shots into movie frames."""
    return (
        "คุณคือผู้กำกับภาพ (Director of Photography) ของภาพยนตร์ไทยเรื่องนี้. ด้านล่างคือแผนช็อตที่ผู้เขียนบทวางไว้ "
        "(ตามลำดับ พร้อมคำบรรยายที่ช็อตนั้นต้องเล่า). ปรับ prompt ของแต่ละช็อตให้ภาพดูเป็นฉากหนังจริง: "
        "กำหนดมุมกล้อง (eye level, low angle, high angle, over-the-shoulder, POV) และเลนส์ 50mm/85mm เมื่อเห็นใบหน้าตัวละคร, "
        "แสง (ทิศทาง ความแรง สี เวลา แหล่งแสงในฉาก), องค์ประกอบ (rule of thirds, foreground, leading lines, ความลึกของฉาก), "
        "เปลี่ยนมุม/แสง/ภาพแทรกเพื่อให้ช็อตติดกันมีจังหวะ โดยไม่ต้องสลับเป็นช็อตกว้างเมื่อมีตัวละคร. "
        + GPT_STORYBOARD_CAMERA_CHOICE
        + FACE_SAFE_CAMERA_RULE
        + ("เรื่องผี: ใช้แสงน้อย เงา พื้นที่ว่างในเฟรม มุมแอบมอง และสิ่งที่เห็นไม่ชัดเพื่อความน่ากลัว ไม่ใช้เลือดหรือความรุนแรง. " if horror else "")
        + f"ยุคของเรื่อง: {era}. "
        "ห้ามเปลี่ยนเหตุการณ์ ตัวละคร (ชื่อเดิม) สถานที่ หรือสิ่งที่คำบรรยายบอก; ห้ามเพิ่มตัวละครหรือเหตุการณ์ใหม่; "
        "ภาพเดียวเต็มเฟรม ไม่มีตัวหนังสือ. เขียน prompt ใหม่เป็นภาษาไทยเต็มประโยค ครบรายละเอียดเดิม + ภาษากล้อง. "
        + (f"ช็อตก่อนหน้าชุดนี้: {previous}. " if previous else "")
        + 'ตอบ JSON เท่านั้น: {"scenes":[{"i":เลขช็อต,"prompt":"..."}]} ครบทุกช็อตในชุดนี้\n\n'
        + json.dumps(rows, ensure_ascii=False)
    )


IMAGES_PER_CHAT = 5  # pictures per ChatGPT chat before a fresh one (speed vs. seeing the previous shots)


def judge_request(script: str, readings: list) -> str:
    """Stage 3 of the three-head reading (เล่าภาพ): settle the facts from two independent readings."""
    shown = "\n\n".join(f"ผู้วิเคราะห์ {label}:\n{json.dumps(reading, ensure_ascii=False)}" for label, reading in readings)
    return (
        "คุณคือผู้ตัดสิน: ด้านล่างคือ FULL STORY และผลวิเคราะห์ของผู้วิเคราะห์อิสระที่อ่านบทเดียวกันแยกกัน. "
        "เทียบทุกข้อกับบทจริง: ข้อที่ตรงกันและมีหลักฐานในบทให้เก็บ, ข้อที่มีคนหนึ่งขาดให้เติมถ้าบทมีหลักฐาน, "
        "ข้อที่ใส่เกินจากบทให้ตัดออก, ข้อที่ขัดกัน (เช่น ชื่อ ตัวเอก จำนวนตัวละคร ช่วงวัย สถานที่) ให้เลือกตามหลักฐานในบทเท่านั้น "
        "และบันทึกไว้ใน disagreements. ห้ามเพิ่มสิ่งที่บทไม่มี. ตอบ JSON รูปแบบเดียวกับผลวิเคราะห์ "
        '(summary, protagonist, characters[name, role, importance, is_group, evidence], locations, props) '
        'และเพิ่ม "disagreements":[{"topic":"","A":"","B":"","decision":"","evidence":""}].\n\n'
        + shown + "\n\nFULL STORY:\n" + script
    )


def context_from_analysis_request(analysis: dict) -> str:
    """Step 2: turn the facts into the program's SnapGen Context (same schema as Prompt-Ref)."""
    try:
        from snapgen_story_types import story_type_prompt_rules
        type_rules = story_type_prompt_rules()
    except Exception:
        type_rules = ""
    return (
        "แปลง STORY_ANALYSIS_JSON ที่บันทึกจากขั้นวิเคราะห์เป็น SnapGen Context เท่านั้น:\n"
        + json.dumps(analysis, ensure_ascii=False) + "\n\n"
        "ห้ามตีความตัวละครหรือเปลี่ยนชื่อใหม่ ให้รักษาชื่อ บทบาท importance is_group สถานที่ และพร็อพตามเดิม. "
        "ตอบ JSON object เท่านั้น ห้าม markdown. ใช้ข้อมูลจากบทจริง; รายละเอียดภาพที่บทไม่ระบุแต่จำเป็นให้สมมุติอย่างสมเหตุผล "
        "คงที่ทั้งเรื่อง และลงท้าย '(สมมุติเพื่อภาพ)'. ระบุยุคสมัยตามบท ห้ามเดาเป็นยุคโบราณถ้าบทเป็นยุคปัจจุบัน. "
        "ห้ามใส่คำบอกวัยหรือประเภทบุคคลต่อท้าย name เว้นแต่แยกช่วงวัยไว้แล้ว. "
        + type_rules + " schema: "
        "{\"version\":3,\"story\":{\"title\":\"\",\"summary\":\"\",\"era\":\"\",\"main_location\":\"\",\"story_type\":\"\","
        "\"story_type_label\":\"\",\"key_places\":[]},"
        "\"characters\":[{\"name\":\"\",\"importance\":\"\",\"is_group\":false,\"อายุ\":\"\",\"เพศ\":\"\",\"บทบาท\":\"\","
        "\"รูปร่าง\":\"\",\"ส่วนสูง\":\"\",\"สีผิว\":\"\",\"ทรงผม\":\"\",\"ใบหน้า\":\"\",\"ดวงตา\":\"\",\"เสื้อผ้า\":\"\","
        "\"visual_identity\":\"\",\"ลักษณะเด่น\":\"\",\"must_include\":[],\"must_not_include\":[],\"assumptions\":[],\"@ref\":null}],"
        "\"locations\":[{\"name\":\"\",\"type\":\"\",\"story_fact\":\"\",\"visual_description\":\"\",\"atmosphere\":\"\"}],"
        "\"props\":[],\"scene_map\":[],\"visual_rules\":{\"tone\":\"\",\"lighting\":{},\"palette\":\"\",\"camera\":{},\"style\":\"\"},"
        "\"forbidden\":[],\"locks\":{}}. เก็บตัวละครทุกคน สถานที่ที่มีเหตุการณ์เกิดจริง และ props สำคัญให้ครบ"
    )


GROUP_WORDS = ("ชาวบ้าน", "ทหาร", "ฝูง", "กลุ่ม", "ผู้คน", "ฝูงชน", "พวก", "หลายคน")


def is_group_character(character: dict) -> bool:
    if character.get("is_group") is True:
        return True
    name = str(character.get("name") or "")
    return any(word in name for word in GROUP_WORDS)


def characters_needing_refs(context: dict, scenes: list) -> list:
    """Characters that appear in the planned scenes, most frequent first.

    The story decides the count: every named individual who is actually
    shown gets one reference image; crowds and groups do not.
    """
    counts = {}
    for scene in scenes:
        for name in scene.get("characters") or []:
            counts[name] = counts.get(name, 0) + 1
    chosen = [
        c for c in context.get("characters", [])
        if c.get("name") in counts and not is_group_character(c)
    ]
    chosen.sort(key=lambda c: -counts[c["name"]])
    return [(c, counts[c["name"]]) for c in chosen]


def character_description(character: dict) -> str:
    keys = ("อายุ", "เพศ", "รูปร่าง", "สีผิว", "ทรงผม", "ใบหน้า", "เสื้อผ้า", "ลักษณะเด่น", "visual_identity")
    # Context marks guessed details "(สมมุติเพื่อภาพ)"; the note itself is noise in a picture prompt.
    parts = [str(character.get(k) or "").replace("(สมมุติเพื่อภาพ)", "").strip() for k in keys]
    return " ".join(p for p in parts if p and p not in ("ไม่ระบุ", "-"))


PACING_NOTE = (
    "จังหวะภาพต้องไม่เท่ากัน: ช่วงเล่าเรื่องเรียบๆ ให้ภาพเดียวแช่ยาวได้ 8–15 วินาที "
    "ส่วนจุดเด่น (เหตุการณ์สำคัญ จุดหักมุม สิ่งที่โผล่ขึ้นมา หรือรายละเอียดที่ควรเห็นชัด) ให้ตัดเป็นภาพสั้น 2–5 วินาทีถี่ๆ "
    "ใส่ภาพแทรกเด่นๆ ที่ช่วยเล่าเรื่องได้ เช่น โคลสอัพสิ่งของ สีหน้า หรือสิ่งที่เคลื่อนออกมา. "
    "ทำเครื่องหมาย highlight=true ให้ภาพที่เป็นจุดเด่นของเรื่อง. "
    "ห้ามวาดคนเล่าเรื่อง/ผู้บรรยาย/เจ้าของช่อง ไมโครโฟน หรือห้องอัดเสียง — ช่วงเปิดเรื่อง ทักทาย หรือปิดท้าย "
    "ให้ใช้ภาพจากในเรื่องแทน: เปิดเรื่องเป็นภาพเหตุการณ์/สถานที่ที่ชวนสงสัยของเรื่อง ปิดท้ายเป็นภาพฉากสำคัญหรือภาพสรุปของเรื่อง. ")
HORROR_NOTE = (
    "เรื่องนี้เป็นเรื่องผี ต้องขายความสยอง: ใส่ภาพแทรกสร้างความหลอน เช่น เงาที่มุมห้อง ดวงตาในความมืด ประตูแง้มเอง "
    "และโคลสอัพสีหน้าตกใจ ในจุดที่บทกำลังเข้มข้น — ภาพแทรกต้องมาจากผี สิ่งของ และสถานที่ที่มีในบทเท่านั้น "
    "ห้ามเพิ่มสัตว์ ผีตัวอื่น หรือสิ่งที่บทไม่ได้พูดถึง (เช่น งู ถ้าบทไม่มีงู). ")


def plan_request(window: list, count: int, names: list, previous: str, era: str, clip_seconds: float = 0,
                 horror: bool = False) -> str:
    lines = "\n".join(f"[{s['start']:.1f}] {s['text']}" for s in window)
    return (
        f"วางแผนภาพประกอบเสียงบรรยายช่วง {fmt_time(window[0]['start'])}–{fmt_time(window[-1]['end'])} "
        f"ประมาณ {count} ภาพ จากประโยคที่ถอดจากเสียงพร้อมเวลาเริ่ม (วินาที) ด้านล่าง. "
        "เลือกจุดเปลี่ยนภาพที่เหตุการณ์ สถานที่ หรือผู้พูดเปลี่ยน ภาพติดกันห้ามซ้ำมุมกล้องเดิม. "
        + PACING_NOTE + (HORROR_NOTE if horror else "") + SCOPE_RULE +
        f"ยุค/บรรยากาศ: {era}. ตัวละครที่ใช้ได้ (ใช้ชื่อตรงตัวเท่านั้น): {', '.join(names) or '-'}. "
        + (f"ภาพก่อนหน้าคือ: {previous}. " if previous else "")
        + "ตอบ JSON เท่านั้น: {\"scenes\":[{\"start\":0.0,\"characters\":[],\"location\":\"\",\"prompt\":\"\",\"motion\":\"\",\"highlight\":false}]} "
        "start = เวลาเริ่มของประโยคที่ภาพนี้เริ่ม (ต้องเป็นตัวเลขในวงเล็บด้านล่าง). "
        "characters = ชื่อตัวละครที่ปรากฏในภาพนี้ (ว่างได้ถ้าเป็นภาพสถานที่). "
        "prompt = คำบรรยายภาพนิ่งภาษาไทย: ใครทำอะไร ที่ไหน เวลา แสง มุมกล้อง อารมณ์ ไม่มีตัวหนังสือในภาพ. "
        f"motion = หนึ่งใน {', '.join(MOTIONS)}. "
        + "\n\n" + lines
    )


DIALOGUE_RE = re.compile(r"(?m)^[ \t]*([^\n:：“”\"]{1,40}?)[ \t]*[:：][ \t]*[“\"](.+?)[”\"]", re.S)
_NOT_MATCHED = re.compile(r"[\s“”\"'‘’.,!?…]")


def script_dialogues(script: str) -> list:
    """[(speaker, line)] for every `ชื่อ : “ … ”` line of the script, in order."""
    return [(m.group(1).strip(), re.sub(r"\s+", " ", m.group(2)).strip()) for m in DIALOGUE_RE.finditer(script)]


def _char_time(seg: dict, k: int, n: int) -> float:
    """Time of character k of n in a sentence: from Whisper word times when kept, else even spread."""
    start, end = float(seg["start"]), float(seg["end"])
    words = [w for w in seg.get("words") or [] if len(w) >= 3 and _NOT_MATCHED.sub("", str(w[2]))]
    if words and float(words[0][0]) < start - 0.3:
        # Transcripts from the GPU (whisper.cpp) route before the fix: word times on the speech-only clock.
        import snapgen_whisper_vulkan
        words = snapgen_whisper_vulkan.on_segment_time(words, start, end)
    if words:
        sizes = [len(_NOT_MATCHED.sub("", str(w[2]))) for w in words]
        target = k / max(1, n) * sum(sizes)
        for (w_start, w_end, _w), size in zip(words, sizes):
            if target < size:  # a letter right after a word belongs to the next word
                return float(w_start) + (float(w_end) - float(w_start)) * target / size
            target -= size
        return float(words[-1][1])
    return start + (end - start) * k / max(1, n)


def _locate(full: str, want: str, cursor: int):
    """(start, end) of ``want`` in ``full`` at/after cursor — exact, else a ≥60 % fuzzy match."""
    if not want:
        return None
    found = full.find(want, cursor)
    if found >= 0:
        return found, found + len(want)
    from difflib import SequenceMatcher
    window = full[cursor:cursor + len(want) * 3 + 200]
    blocks = [b for b in SequenceMatcher(None, window, want, autojunk=False).get_matching_blocks() if b.size >= 2]
    matched = sum(b.size for b in blocks)
    # Narrators sometimes read only the start of a line: accept a clearly heard beginning too.
    if blocks and (matched / len(want) >= 0.6 or (blocks[0].b <= 3 and matched >= 12 and matched / len(want) >= 0.4)):
        return cursor + blocks[0].a, cursor + blocks[-1].a + blocks[-1].size
    return None


def split_dialogue(segments: list, script: str) -> list:
    """Make every spoken line of the script its own sentence with its own start/end time.

    Whisper sentences mix dialogue with the narration around it ("…ปล่อยข้าไปเถิด ” แต่คำอ้อนวอน…").
    Lines are found in the transcript text in script order; their times come
    from Whisper's word times (or an even spread when a transcript has none).
    Dialogue pieces get ``dialogue`` (speaker) and ``line``.
    """
    lines = script_dialogues(script)
    if not lines or not segments:
        return [dict(s) for s in segments]
    chars, times, owner, stops = [], [], [], []
    for i, seg in enumerate(segments):
        text = str(seg["text"]) + " "
        letters = len(_NOT_MATCHED.sub("", text))
        k = 0  # letters before this character (spaces and quotes take no time)
        for ch in text:
            chars.append(ch)
            times.append(_char_time(seg, k, letters))
            owner.append(i)
            k += 0 if _NOT_MATCHED.match(ch) else 1
            # when the voice has said this far (the sentence's own end includes the silence after it)
            if seg.get("spoken_end") is not None and letters:
                stops.append(float(seg["start"]) + (float(seg["spoken_end"]) - float(seg["start"])) * k / letters)
            else:
                stops.append(_char_time(seg, k, letters))
    keep = [p for p, ch in enumerate(chars) if not _NOT_MATCHED.match(ch)]
    full = "".join(chars[p] for p in keep)
    label = [None] * len(chars)
    cursor = 0
    for number, (speaker, line) in enumerate(lines):
        span = _locate(full, _NOT_MATCHED.sub("", line), cursor)
        if not span:
            continue
        cursor = span[1]
        for p in range(keep[span[0]], keep[span[1] - 1] + 1):
            label[p] = number
    out = []
    for p, ch in enumerate(chars):
        key = ("d", label[p]) if label[p] is not None else ("s", owner[p])
        if not out or out[-1]["_key"] != key:
            if out and _NOT_MATCHED.match(ch):
                out[-1]["text"] += ch  # spaces/quotes stay with the piece before; the next starts at a letter
                continue
            piece = {"_key": key, "start": round(times[p], 2), "text": ""}
            if label[p] is not None:
                piece["dialogue"], piece["line"] = lines[label[p]]
            out.append(piece)
        out[-1]["text"] += ch
        if label[p] is not None and not _NOT_MATCHED.match(ch):
            out[-1]["speech_end"] = round(stops[p], 2)
    for a, b in zip(out, out[1:] + [None]):
        a["end"] = b["start"] if b else float(segments[-1]["end"])
        a["text"] = re.sub(r"\s+", " ", a.pop("_key") and a["text"]).strip(" “”\"")
    return [p for p in out if p["text"].strip() and p["end"] > p["start"]]


def video_shots(segments: list, target: float = 8.0, limit: float = SHOT_LIMIT) -> list:
    """Video mode: cut the narration into shots of whole sentences, about 6–11 s each.

    Sentences are joined until the shot reaches ``target`` s, never past
    ``limit`` s; a single sentence longer than ``limit`` stays one shot (it is
    split into continuing shots later).  Shot boundaries are always sentence
    starts, so every clip begins where the narration starts something new.
    """
    shots = []
    for seg in segments:
        if shots:
            shot = shots[-1]
            joined = seg["end"] - shot["start"]
            # A spoken line is always a shot of its own, cut exactly at its words.
            alone = shot.get("dialogue") or seg.get("dialogue")
            if not alone and shot["end"] - shot["start"] < target and joined <= limit:
                shot["end"] = seg["end"]
                shot["text"] += " " + seg["text"]
                continue
        shot = {"start": 0.0 if not shots else seg["start"], "end": seg["end"], "text": seg["text"]}
        if seg.get("dialogue"):
            shot["dialogue"], shot["line"] = seg["dialogue"], seg.get("line") or seg["text"]
            if seg.get("speech_end") is not None:
                shot["speech_end"] = seg["speech_end"]
        shots.append(shot)
    # A spoken line ends when the voice does (+0.5 s): the quiet after it is no longer part of the speaking
    # clip, so the mouth is never asked to keep moving. A narration shot that follows simply starts earlier.
    for shot, after in zip(shots, shots[1:]):
        stop = shot.get("speech_end")
        if shot.get("dialogue") and stop is not None and not after.get("dialogue"):
            ends_at = max(shot["start"] + 1.0, float(stop) + 0.5)
            if ends_at < shot["end"] - 0.5:
                shot["end"] = after["start"] = round(ends_at, 2)
    # A short last shot joins the one before it when that still fits.
    if (len(shots) > 1 and not shots[-1].get("dialogue") and not shots[-2].get("dialogue")
            and shots[-1]["end"] - shots[-1]["start"] < 4 and shots[-1]["end"] - shots[-2]["start"] <= limit):
        last = shots.pop()
        shots[-1]["end"], shots[-1]["text"] = last["end"], shots[-1]["text"] + " " + last["text"]
    return shots


def plan_video(segments: list, duration: float, names: list, era: str, ask, horror: bool = False,
               progress=None, out: list | None = None, batch: int = 20, script: str = "",
               direction: dict | None = None, refs: list | None = None, aspect: str = "16:9",
               economy: bool = False, clip_choice: int = 0,
               video_model: str | None = None) -> list:
    """Video mode plan: program-cut shots, GPT writes each one, every shot gets a clip choice.

    ``ask(prompt) -> dict`` talks to GPT.  Shots GPT skipped are asked again
    once; any still missing reuse the narration text so nothing is left blank.
    Spoken lines of ``script`` become their own shots (no slow motion).
    ``economy``: longer shots (about 14 s, up to 20 s = grok 10 s Slow 2x), fewer cuts, all slowed.
    ``clip_choice``: 6 / 10 / 15 fixes the clip length: shots are cut to about that many seconds, no Slow 2x.
    """
    lines = split_dialogue(segments, script) if script else segments
    if clip_choice:
        economy = False
        shots = video_shots(lines, float(clip_choice), float(clip_choice) * CLIP_STRETCH)
        era = era + (f". ทุกช็อตยาวประมาณ {clip_choice} วินาที เล่นความเร็วปกติ ไม่สโลว์ — เขียนแต่ละช็อตเป็นภาพเดียวต่อเนื่อง "
                     f"ที่เล่าเหตุการณ์ของช่วง {clip_choice} วินาทีนั้นได้ครบ")
    else:
        shots = video_shots(lines, ECONOMY_TARGET, ECONOMY_LIMIT) if economy else video_shots(lines)
    if economy:
        era = era + ECONOMY_NOTE
    model_rule = ("โหมดอัตโนมัติเลือกเฉพาะ Grok/Vela ตามฉาก ห้ามใช้ Muse AI โดยอัตโนมัติ"
                  if video_model in (None, "auto") else
                  "ทุกช็อตรวมถึงช็อตวิวหรือเมืองต้องใช้โมเดลที่เลือก ห้ามสลับโมเดลเองเพื่อประหยัดเครดิต")
    era += (f". โมเดลวิดีโอที่ผู้ใช้เลือก: {VIDEO_MODEL_LABELS.get(video_model or 'auto', SEEDANCE_MODELS.get(video_model, video_model))}"
            f"; ความยาวที่เลือก: {clip_choice or 'อัตโนมัติ'} วินาที. {model_rule}")
    scenes = out if out is not None else []
    # Director pass first: the whole story as film sequences, so shots are directed, not illustrated.
    # ``direction`` is filled in place (the page saves it); a filled one is reused.
    direction = direction if direction is not None else {}
    if not direction.get("sequences"):
        try:
            direction.update(ask(director_request(shots, names, era + aspect_note(aspect), horror, refs)) or {})
        except Exception:
            pass  # still plannable shot by shot
    for first in range(0, len(shots), batch):
        group = shots[first:first + batch]
        previous = (f"{scenes[-1]['prompt'][:200]} / จบคลิปด้วย: {scenes[-1].get('video_prompt', '')[-160:]}"
                    if scenes else "")
        numbers = list(range(first + 1, first + len(group) + 1))
        items = {}
        for _attempt in range(2):
            wanted = [n for n in numbers if n not in items]
            if not wanted:
                break
            reply = ask(video_plan_request([(n, shots[n - 1]) for n in wanted], names, previous, era + aspect_note(aspect), horror,
                                           direction_for(direction, wanted), refs))
            for item in reply.get("scenes") or []:
                if not isinstance(item, dict) or not str(item.get("prompt") or "").strip():
                    continue
                try:
                    number = int(item.get("shot"))
                except (TypeError, ValueError):
                    continue
                if number in wanted:
                    items.setdefault(number, item)
        for n, shot in zip(numbers, group):
            item = items.get(n) or {"prompt": shot["text"], "video_prompt": shot["text"]}
            scene = {
                "start": shot["start"], "text": shot["text"],
                "characters": [c for c in (item.get("characters") or []) if c in names or c in (refs or [])],
                "location": str(item.get("location") or ""),
                "prompt": str(item.get("prompt") or "").strip(),
                "video_prompt": str(item.get("video_prompt") or "").strip(),
                "motion": MOTIONS[len(scenes) % len(MOTIONS)],
                "slow": str(item.get("slow")).lower() == "true",
                "cheap": str(item.get("cheap")).lower() == "true",
                "shot_type": str(item.get("shot_type") or ""),
                "has_people": item.get("has_people") if isinstance(item.get("has_people"), bool) else None,
                "shot_no": n,  # number in the director plan (its sequences use these)
            }
            if str(item.get("transition") or "").strip().lower() in TRANSITIONS:
                scene["transition"] = str(item["transition"]).strip().lower()
            if shot.get("dialogue"):  # must stay in sync with the voice: real speed, full quality
                scene.update(dialogue=shot["dialogue"], line=shot["line"], slow=False, cheap=False)
                if shot.get("speech_end") is not None and shot["speech_end"] > shot["start"]:
                    scene["speech_seconds"] = round(shot["speech_end"] - shot["start"], 1)
            enforce_face_safe_framing(scene)  # guard the GPT director's first draft
            scenes.append(scene)
        if progress:
            progress(min(len(shots), first + batch), len(shots), group[0]["start"])
    apply_continuity(scenes, direction.get("continuity"))  # one scene per shot here: numbers match
    if economy:
        for scene in scenes:
            scene["slow"] = not scene.get("dialogue")
    split = split_long_scenes(scenes, duration, 0, limit_for=lambda scene:
                              float(clip_choice) * CLIP_STRETCH if clip_choice else clip_limit(scene))
    scenes[:] = split
    assign_clips(scenes, duration, economy, clip_choice, video_model)
    return scenes


def verify_script_dialogue_coverage(script: str, scenes: list) -> dict:
    """Prevent paid video creation when the film plan drops a scripted speaker or line.

    Script lines are authoritative; the original narration WAV is never edited.
    The check permits a line to span multiple scenes and does not add dialogue.
    """
    expected = script_dialogues(script)
    if not expected:
        return {"expected": 0, "matched": 0, "missing": []}
    available = [
        (str(s.get("dialogue") or "").strip(),
         re.sub(r"\\s+", "", str(s.get("line") or "").strip()))
        for s in scenes if s.get("dialogue")
    ]
    missing = []
    for speaker, line in expected:
        key = re.sub(r"\\s+", "", str(line or "").strip())
        if not key or not any(
            name == speaker and (key in spoken or spoken in key and len(spoken) >= 12)
            for name, spoken in available
        ):
            missing.append({"speaker": speaker, "line": str(line)[:140]})
    return {"expected": len(expected), "matched": len(expected) - len(missing), "missing": missing}


def speech_note(shot: dict) -> str:
    """How long the voice really speaks in a dialogue shot, and that the mouth must stop after it.

    The clip is at least 6 s but the line is often 1–5 s: "speak the whole clip" makes the mouths keep
    moving after the voice has stopped."""
    seconds = shot.get("speech_seconds")
    if not shot.get("dialogue") or not seconds:
        if shot.get("speech_end") is not None and shot.get("start") is not None and shot.get("dialogue"):
            seconds = round(float(shot["speech_end"]) - float(shot["start"]), 1)
        else:
            return ""
    return (f"พูดจริงยาว {seconds:g} วินาที — เริ่มพูดทันทีตั้งแต่วินาทีที่ 0 (ไม่มีช่วงรอหรือเตรียมก่อนพูด) "
            f"และพูดประโยคนี้จบภายใน {seconds:g} วินาทีแรกของคลิป แล้วปิดปากนิ่ง ไม่พูดต่อ ไม่ขยับปากอีกจนจบคลิป")


def _shot_lines(numbered: list) -> str:
    return "\n".join(f"[{n}] {s['start']:.1f}–{s['end']:.1f} ({s['end'] - s['start']:.0f} วิ) "
                     + (f"บทพูดของ {s['dialogue']}: “{s['line']}” ({speech_note(s)})" if s.get("dialogue") else s["text"])
                     for n, s in numbered)


def aspect_note(aspect: str) -> str:
    """Picture shape for GPT's framing (appended to the era line)."""
    if aspect == "9:16":
        return (". สัดส่วนภาพ 9:16 แนวตั้ง (มือถือ): จัดองค์ประกอบแนวตั้ง ตัวละครหลักอยู่กลางเฟรม "
                "ใช้ช็อตกลาง/ใกล้มากขึ้น ช็อตกว้างให้ใช้ความสูง (ท้องฟ้า ความลึก มุมเงย) แทนความกว้าง "
                "สองตัวละครเผชิญหน้ากันให้ใช้ข้ามไหล่หรือหน้า-หลังแทนการยืนซ้าย-ขวา")
    return ". สัดส่วนภาพ 16:9 แนวนอนแบบภาพยนตร์"


def refs_note(refs) -> str:
    """Attachment names GPT must write exactly, so each picture gets its reference files."""
    if not refs:
        return ""
    return ("ไฟล์แนบรูปอ้างอิง (ตัวละคร/สถานที่/สิ่งของ) ที่มี: " + ", ".join(refs)
            + ". เมื่อสิ่งนั้นอยู่ในภาพ ให้เขียนชื่อตรงตามชื่อไฟล์นี้ทุกตัวอักษรใน characters/location/prompt "
            "ห้ามเปลี่ยนคำ ห้ามย่อ (โปรแกรมแนบรูปตามชื่อนี้). ")


CONTINUITY_RULES = (
    "continuity = บันทึกความต่อเนื่องของหนัง (เหมือนฝ่ายคุมความต่อเนื่องในกองถ่าย): ไล่ทั้งเรื่องแล้วบันทึกทุกสภาพที่เปลี่ยนไป "
    "ของตัวละครแต่ละตัว ที่ต้องเห็นต่อเนื่องในช็อตถัดๆ ไป เช่น บาดแผล (ตำแหน่งบนร่างกาย ขนาด) เลือด เกล็ด/เสื้อผ้าขาด "
    "ความเปียก ฝุ่นโคลน ความอ่อนแรง อวัยวะที่ขาดหรือพิการจากเหตุการณ์ในเรื่อง ร่างที่แปลงไป ของที่ถืออยู่. from_shot = ช็อตที่สภาพนั้นเริ่มเกิด, "
    "to_shot = ช็อตสุดท้ายที่ยังต้องเห็น (ถึงตอนจบเรื่องถ้าไม่หาย); ถ้าสภาพเปลี่ยนอีก (เช่น แผลหนักขึ้น แปลงร่าง) ให้เริ่มรายการใหม่. "
    "ช็อตที่เล่าย้อนเหตุการณ์ก่อนสภาพนั้นจะเกิด (ภาพย้อนอดีต คนอื่นเล่าเหตุการณ์ก่อนหน้า) ต้องไม่อยู่ในช่วง from–to "
    "ให้แยกเป็นหลายรายการเว้นช็อตนั้นไว้ เช่น คนที่ตายแล้วแต่ช็อตนี้เล่าตอนเขายังมีชีวิต ต้องเป็นร่างคนปกติ. "
    "character = ชื่อตัวละครตรงตามรายชื่อ. state = คำบรรยายภาพที่ต้องเห็นจริง สั้นและชัด (เช่น 'แผลฉีกยาวจากดาบที่ลำตัวด้านซ้าย "
    "เกล็ดสีนิลแตก มีเลือดซึม เคลื่อนไหวอ่อนแรง'). "
    "state ต้องเป็นเฉพาะรูปลักษณ์ที่มองเห็นบนตัวในช็อตนั้น (แผล คราบ เสื้อผ้า ความเปียก ร่างกาย) เท่านั้น "
    "ห้ามใส่ประวัติ ความสัมพันธ์ อาชีพ นิสัย อารมณ์ หรือการกระทำ/เหตุการณ์ (เช่น ห้าม 'อาศัยอยู่กับลูก' 'เดินสำรวจบ้านร้าง') "
    "ถ้าตัวละครไม่มีสภาพที่เปลี่ยนจากปกติ ไม่ต้องใส่รายการ. ")


def continuity_request(numbered: list, names: list) -> str:
    """For a plan made before continuity was recorded: the continuity record only (text, one GPT request)."""
    lines = "\n".join(f"[{n}] ตัวละคร: {', '.join(s.get('characters') or []) or '-'} | เสียง: "
                      f"{s.get('line') or s.get('text') or ''} | ภาพ: {str(s.get('prompt') or '')[:160]}"
                      for n, s in numbered)
    return (
        "ช็อตทั้งหมดของหนังเรื่องนี้อยู่ด้านล่าง (เลขช็อต ตัวละคร คำบรรยายเสียง และภาพที่วางไว้). "
        f"ตัวละคร: {', '.join(names) or '-'}. "
        "ตอบ JSON เท่านั้น: {\"continuity\":[{\"character\":\"\",\"from_shot\":1,\"to_shot\":1,\"state\":\"\"}]} "
        + CONTINUITY_RULES + "\n\n" + lines
    )


def apply_continuity(scenes: list, entries, numbers: list | None = None) -> None:
    """Write each scene's continuity state (who looks how in this shot) from the continuity record.

    ``numbers[i]`` is scene i's shot number in the record (default i + 1). A
    character's state applies only to scenes that show that character.
    """
    for i, scene in enumerate(scenes):
        n = numbers[i] if numbers else i + 1
        notes = []
        for entry in entries or []:
            if not isinstance(entry, dict) or not str(entry.get("state") or "").strip():
                continue
            try:
                a, b = int(entry.get("from_shot")), int(entry.get("to_shot") or entry.get("from_shot"))
            except (TypeError, ValueError):
                continue
            who = str(entry.get("character") or "").strip()
            shown = scene.get("characters") or []
            if a <= n <= b and (who in shown if who else True):
                notes.append(f"{who}: {str(entry['state']).strip()}" if who else str(entry["state"]).strip())
        if notes:
            scene["continuity"] = "; ".join(dict.fromkeys(notes))
        else:
            scene.pop("continuity", None)


BOARD_CELLS = 9  # one storyboard sheet = 3 x 3 panels, each the video's own shape


def board_groups(scenes: list, direction: dict | None, pack_in_order: bool = False) -> list:
    """Return scene indices per storyboard sheet.

    Video Auto packs consecutive shots into full 3x3 sheets; Narrate keeps its
    existing director-sequence grouping.
    """
    if pack_in_order:
        return [list(range(start, min(start + BOARD_CELLS, len(scenes))))
                for start in range(0, len(scenes), BOARD_CELLS)]
    sequence_of = {}
    for k, seq in enumerate((direction or {}).get("sequences") or []):
        try:
            a, b = (int(x) for x in (seq.get("shots") or [])[:2])
        except (TypeError, ValueError):
            continue
        for n in range(a, b + 1):
            sequence_of.setdefault(n, k)
    groups, last = [], object()
    for i, scene in enumerate(scenes):
        key = sequence_of.get(scene.get("shot_no"), ("run", i // BOARD_CELLS))
        if groups and key == last and len(groups[-1]) < BOARD_CELLS:
            groups[-1].append(i)
        else:
            groups.append([i])
        last = key
    return groups


def previous_board_sheet(board_dir: Path, first_shot: int) -> str | None:
    """Find the latest saved storyboard sheet that ends before this sheet."""
    candidates = []
    for candidate in board_dir.glob("sheet_*.png"):
        try:
            start_text, end_text = candidate.stem.split("_", 1)[1].split("-", 1)
            start, end = int(start_text), int(end_text)
        except (IndexError, ValueError):
            continue
        if start < first_shot and end < first_shot:
            candidates.append((end, candidate))
    if not candidates:
        return None
    return str(max(candidates, key=lambda item: item[0])[1])


def crop_board(sheet_path, count: int, out_paths: list, inset: float = 0.03) -> None:
    """Cut panels 1..count (left to right, top to bottom) out of a 3 x 3 storyboard sheet."""
    from PIL import Image
    with Image.open(sheet_path) as sheet:
        sheet = sheet.convert("RGB")
        w, h = sheet.size
        cw, ch = w / 3, h / 3
        for k in range(count):
            row, col = divmod(k, 3)
            box = (int(col * cw + cw * inset), int(row * ch + ch * inset),
                   int((col + 1) * cw - cw * inset), int((row + 1) * ch - ch * inset))
            sheet.crop(box).save(out_paths[k])


def ensure_board_template(path, aspect: str) -> str:
    """Create a blank, exact 3 x 3 image grid for image models to fill as a storyboard."""
    from PIL import Image, ImageDraw

    try:
        ratio_w, ratio_h = (int(part) for part in str(aspect).split(":", 1))
        if ratio_w <= 0 or ratio_h <= 0:
            raise ValueError
    except (TypeError, ValueError):
        ratio_w, ratio_h = 16, 9
    scale = max(1, 512 // max(ratio_w, ratio_h))
    cell_w, cell_h = ratio_w * scale, ratio_h * scale
    width, height = cell_w * 3, cell_h * 3
    image = Image.new("RGB", (width, height), (248, 248, 248))
    draw = ImageDraw.Draw(image)
    line = (96, 96, 96)
    for index in (1, 2):
        x, y = index * cell_w, index * cell_h
        draw.line((x, 0, x, height - 1), fill=line, width=6)
        draw.line((0, y, width - 1, y), fill=line, width=6)
    draw.rectangle((0, 0, width - 1, height - 1), outline=line, width=8)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    image.save(target, format="PNG")
    return str(target)


def board_request(numbered: list, aspect: str, live_action: bool = True,
                  grid_template: bool = False, prior_sheet: bool = False) -> str:
    """One storyboard sheet: a 3 x 3 grid, panel k = the k-th listed shot, in story order.

    ``live_action`` False (เล่าภาพ): the sheet follows the story's chosen style instead of film realism.
    """
    shape = {"9:16": "แนวตั้ง 9:16", "1:1": "สี่เหลี่ยมจัตุรัส 1:1"}.get(aspect, "แนวนอน 16:9")
    lines = "\n".join(
        f"ช่อง {k}: ช็อต {n} — {str(s.get('prompt') or '')[:260]}"
        + (f" | สภาพต่อเนื่อง: {s['continuity']}" if s.get("continuity") else "")
        for k, (n, s) in enumerate(numbered, 1))
    empty = BOARD_CELLS - len(numbered)
    separators = "คั่นด้วยเส้นบางตามแม่แบบ" if grid_template else "คั่นด้วยเส้นขาวบางๆ"
    if grid_template:
        reference_rule = (
            "รูปอ้างอิงรูปแรกคือแม่แบบตารางเปล่า 3x3: คงขอบภาพและเส้นแบ่งตรงตำแหน่งเดิม ช่องเท่ากัน "
            "ห้ามครอป ขยับ เอียง หรือเปลี่ยนสัดส่วนตาราง เติมภาพเฉพาะภายในแต่ละช่อง. "
        )
        if prior_sheet:
            reference_rule += (
                "รูปอ้างอิงรูปที่สองคือสตอรี่ชีตช่วงก่อนหน้า ใช้เป็นข้อมูลความต่อเนื่องของเรื่อง "
                "ใบหน้า/รูปลักษณ์ตัวละคร และสไตล์ภาพเท่านั้น ห้ามคัดลอกช่องหรือเหตุการณ์จากชีตก่อน "
                "แต่ละช่องใหม่ต้องยึดช็อตและคำบรรยายที่กำหนดไว้ด้านล่าง. "
                "รูปอ้างอิงที่เหลือใช้เป็นหน้าตา/รูปร่างของตัวละครและสถานที่เท่านั้น. "
            )
        else:
            reference_rule += "รูปอ้างอิงที่เหลือใช้เป็นหน้าตา/รูปร่างของตัวละครและสถานที่เท่านั้น. "
    else:
        reference_rule = "รูปที่แนบมาใช้เป็นหน้าตา/รูปร่างของตัวละครและสถานที่เท่านั้น. "
    return (
        "วาดสตอรี่บอร์ดภาพยนตร์ 1 รูป เป็นตาราง 3 แถว x 3 คอลัมน์ ช่องเท่ากันทุกช่อง "
        f"แต่ละช่องเป็นภาพ{shape} {separators} เรียงช่องจากซ้ายไปขวา บนลงล่าง ตามลำดับช็อตด้านล่าง "
        + ("ทุกช่องต้องทำตามพรอมต์ของช็อตนั้น แม้สถานที่ เวลา แสง และเหตุการณ์จะเปลี่ยนได้ตามแผน. "
           "รักษาหน้าตาและรูปลักษณ์ของตัวละครให้ตรงกัน ใช้ภาพยนตร์สมจริงและสไตล์ภาพโดยรวมให้สม่ำเสมอ; "
           "ต่อเนื่องด้านสภาพตัวละครและทิศทางจอเฉพาะเมื่อพรอมต์ระบุว่าเป็นเหตุการณ์ต่อเนื่อง. " if live_action else
           "ทุกช่องเป็นช็อตต่อเนื่องของเรื่องเดียวกัน: ตัวละครหน้าตาเหมือนกันทุกช่อง สภาพตัวละคร "
           "ต่อเนื่องจากช่องก่อน แสงและโทนสีต่อเนื่องกัน ทิศทางจอสอดคล้องกัน. ")
        + ("ภาพสมจริงแบบภาพนิ่งจากภาพยนตร์ไลฟ์แอ็กชัน ไม่ใช่การ์ตูน ไม่มีตัวหนังสือ ไม่มีตัวเลขในภาพ. " if live_action
           else "ทุกช่องใช้สไตล์ภาพเดียวกันตามที่ระบุท้ายคำสั่ง ไม่มีตัวหนังสือ ไม่มีตัวเลขในภาพ. ")
        + SCOPE_RULE
        + GPT_STORYBOARD_CAMERA_CHOICE
        + "ช็อตที่ GPT กำหนดมุมไว้แล้ว ให้ใช้มุมนั้นในสตอรี่บอร์ด อย่าเปลี่ยนเป็นหน้าตรงเอง. "
        + (f"ช่องท้ายสุด {empty} ช่องที่ไม่มีช็อต ให้เป็นสีดำล้วน. " if empty > 0 else "")
        + reference_rule
        + "\n\n" + lines
    )


def director_request(shots: list, names: list, era: str, horror: bool = False, refs: list | None = None) -> str:
    """Director pass: read the whole narration as a film and break it into sequences before any shot is written."""
    return (
        "คุณคือผู้กำกับภาพยนตร์ ต้องทำเรื่องเล่าด้านล่างให้เป็นหนังสั้นที่ดูเป็นภาพยนตร์จริง ไม่ใช่ภาพประกอบคำบรรยาย. "
        "ภาพทั้งเรื่อง: " + REALISM_NOTE + ". "
        "เสียงบรรยายถูกแบ่งเป็นช็อตแล้ว (เลขช็อต เวลา ความยาว คำบรรยาย) — อ่านทั้งเรื่องก่อน แล้วแตกเป็นซีเควนซ์ "
        "(ช่วงที่เหตุการณ์/สถานที่/อารมณ์ต่อเนื่องกัน) ทุกช็อตต้องอยู่ในซีเควนซ์ใดซีเควนซ์หนึ่ง เรียงต่อกันไม่ข้าม. "
        "คิดแบบผู้กำกับ: แต่ละซีเควนซ์ต้องการบอกอะไร อารมณ์ไต่ระดับอย่างไร ใครอยู่ตรงไหนในฉาก ฝั่งไหนของจอ "
        "จะเปิดด้วยภาพอะไร ไปจบที่ภาพอะไร. ประโยคนามธรรม (ความคิด อดีต คำทำนาย ความรู้สึก ข้อมูลเบื้องหลัง) "
        "ต้องคิดภาพรูปธรรมที่เล่าแทนได้ เช่น ภาพย้อนอดีตโทนสีต่าง โคลสอัพสีหน้า สิ่งของสัญลักษณ์ ปฏิกิริยาของตัวละคร. "
        + (HORROR_NOTE if horror else "")
        + f"ยุค/บรรยากาศ: {era}. ตัวละคร: {', '.join(names) or '-'}. " + refs_note(refs)
        + "ตอบ JSON เท่านั้น: {\"look\":{\"genre_tone\":\"\",\"palette\":\"\",\"lighting\":\"\",\"camera_style\":\"\"},"
        "\"sequences\":[{\"shots\":[1,5],\"name\":\"\",\"location\":\"\",\"time_of_day\":\"\",\"purpose\":\"\","
        "\"emotion\":\"\",\"blocking\":\"\",\"visual_plan\":\"\",\"abstract_lines\":\"\"}],"
        "\"continuity\":[{\"character\":\"\",\"from_shot\":1,\"to_shot\":1,\"state\":\"\"}]} "
        + CONTINUITY_RULES +
        "look = โทนหนังทั้งเรื่อง (แนว โทนสี แสง สไตล์กล้อง) ใช้คงที่ทุกช็อต. "
        "shots = ช็อตแรกและช็อตสุดท้ายของซีเควนซ์. blocking = ตำแหน่งและทิศทางของตัวละครในฉาก (ใครอยู่ซ้าย/ขวาจอ หันไปทางไหน). "
        "visual_plan = ลำดับภาพของซีเควนซ์แบบผู้กำกับ: ถ้าไม่มีตัวละคร เปิดด้วยภาพกว้างสร้างสถานที่ได้; "
        "ถ้ามีตัวละครให้เริ่มระดับกลางและสลับภาพใกล้/ภาพแทรกอารมณ์ โดยเห็นใบหน้าชัด. "
        + GPT_STORYBOARD_CAMERA_CHOICE
        + FACE_SAFE_CAMERA_RULE +
        "abstract_lines = วิธีเล่าประโยคนามธรรมในซีเควนซ์นี้ด้วยภาพ (ว่างได้)."
        "\n\n" + _shot_lines(list(enumerate(shots, 1)))
    )


def direction_for(direction: dict, numbers: list) -> str:
    """The film look plus only the sequences that cover these shot numbers, for the shot request."""
    if not direction:
        return ""
    picked = []
    for seq in direction.get("sequences") or []:
        try:
            a, b = (int(x) for x in (seq.get("shots") or [])[:2])
        except (TypeError, ValueError):
            continue
        if any(a <= n <= b for n in numbers):
            picked.append(seq)
    return json.dumps({"look": direction.get("look") or {}, "sequences": picked}, ensure_ascii=False)


def video_plan_request(numbered: list, names: list, previous: str, era: str, horror: bool = False,
                       direction: str = "", refs: list | None = None) -> str:
    """Ask GPT to direct one AI video clip per given (number, shot) — the cuts are already fixed."""
    lines = _shot_lines(numbered)
    return (
        f"กำกับคลิปวิดีโอ AI {len(numbered)} ช็อตของหนังเรื่องนี้ ตามแผนผู้กำกับ (ถ้ามี) "
        "(เสียงบรรยายแบ่งช็อตไว้แล้วด้านล่าง: เลขช็อต เวลา ความยาว และคำบรรยายของช็อตนั้น). "
        "เขียนให้ครบทุกช็อต ช็อตละ 1 รายการ ห้ามรวม ห้ามข้าม. "
        "หลักการทำให้เป็นหนัง ไม่ใช่ภาพประกอบคำ: "
        "1) แต่ละช็อตเล่าเหตุการณ์/อารมณ์ของคำบรรยายช็อตนั้นด้วยการกระทำที่เห็นได้ ประโยคนามธรรมให้ใช้ภาพรูปธรรมตามแผนผู้กำกับ. "
        "2) ภาษากล้องชัด: ทุก prompt ระบุขนาดภาพ มุมกล้อง เลนส์ โดยเฉพาะช็อตมีตัวละครให้ใบหน้าใหญ่พอเห็นรายละเอียด. "
        "3) ตัดต่อแบบหนัง: สลับมุมสายตา แสง และภาพแทรกได้ แต่ห้ามบังคับเปลี่ยนขนาดภาพจนตัวละครไกล; "
        "ถ้าต้องเปิดซีเควนซ์ด้วยสถานที่ให้เป็นภาพวิวไม่มีคนต่างหาก รักษาทิศทางจอและเส้นสายตาให้ต่อเนื่อง. "
        + FACE_SAFE_CAMERA_RULE +
        "4) ช็อตต่อเนื่อง: ช็อตถัดไปต่อจากจุดที่คลิปก่อนจบ (การเคลื่อนไหว ตำแหน่ง แสง สภาพตัวละคร เช่น บาดแผล ความเปียก). "
        "5) ช็อตที่ใช้ Slow 2× ต้องออกแบบการกระทำที่เห็นได้ตลอดช่วงเสียงจริง วางจุดเริ่มและจุดจบให้ตรงเหตุการณ์ "
        "ห้ามให้ภาพค้างอยู่ที่เหตุการณ์ก่อนหน้าเมื่อเสียงเริ่มเล่าเหตุการณ์ใหม่; หากเนื้อเรื่องเปลี่ยนฉาก ต้องเริ่มช็อตใหม่. "
        "คลิป AI ทำได้ดีเมื่อมีการกระทำหลักเดียวที่ชัด: ช็อตละ 1 การกระทำ ตัวละครหลักในเฟรมไม่เกิน 2 ตน "
        "ตัวละครที่ไม่ใช่คน (เช่น พญานาค สัตว์ ผี) ต้องบอกรูปร่างให้ชัดทุก prompt และ video_prompt "
        "(เช่น 'พญานาคเป็นงูยักษ์ ลำตัวยาวมีเกล็ด ไม่มีแขน ไม่มีขา ไม่มีมือ') และห้ามให้ทำท่าที่ต้องใช้มือ "
        "(ถือดาบ ชี้นิ้ว กำหมัด) — ถ้าบทบอกว่าใช้อาวุธ ให้เล่าด้วยหาง ลำตัว เขี้ยว หรือพลังแทน เว้นแต่ Context ระบุว่ามีมือ. "
        "ฉากต่อสู้ให้แตกเป็นจังหวะเดียวต่อช็อต (ฟาด / หลบ / ปะทะ / ปฏิกิริยา) แทนการต่อสู้ยาวในช็อตเดียว. "
        "6) โทนสี แสง และสไตล์กล้องตาม look เดียวกันทุกช็อต. "
        "7) " + REALISM_NOTE + ". "
        "ห้ามวาดคนเล่าเรื่อง ผู้บรรยาย ไมโครโฟน หรือห้องอัดเสียง. ไม่มีตัวหนังสือในภาพ. "
        "ช็อต 'บทพูดของ X' = ภาพใกล้ระดับอก/ใบหน้าของ X กำลังพูดประโยคนั้น เห็นปากชัด สีหน้าและท่าทางตรงกับคำพูด "
        "(video_prompt ให้ X ขยับปากพูดด้วยความเร็วปกติเฉพาะตามจำนวนวินาทีที่ระบุไว้ใน 'พูดจริงยาว … วินาที' ของช็อตนั้น "
        "แล้วปิดปากนิ่งจนจบคลิป; ห้ามเขียนว่าพูดตลอดคลิป) ช็อตนี้ slow=false cheap=false เสมอ. "
        + (HORROR_NOTE if horror else "")
        + f"ยุค/บรรยากาศ: {era}. ตัวละครที่ใช้ได้ (ใช้ชื่อตรงตัวเท่านั้น): {', '.join(names) or '-'}. "
        + refs_note(refs)
        + (f"แผนผู้กำกับของช่วงนี้: {direction}. " if direction else "")
        + (f"ช็อตก่อนหน้าคือ: {previous}. " if previous else "")
        + "ตอบ JSON เท่านั้น: {\"scenes\":[{\"shot\":1,\"characters\":[],\"location\":\"\",\"prompt\":\"\","
        "\"video_prompt\":\"\",\"slow\":false,\"cheap\":false,\"shot_type\":\"character\",\"has_people\":true,\"transition\":\"dissolve\"}]} "
        "shot_type=scenery เฉพาะวิว/เมือง/สถานที่ที่ไม่มีตัวละครหรือสิ่งมีชีวิตเป็นตัวละครในภาพ; นอกนั้นใช้ character หรือ action. "
        "has_people=true ถ้ามีคนแม้เป็นชาวบ้าน ตัวประกอบ ฝูงชน เงาคน หรือเห็นจากระยะไกล; false เฉพาะไม่มีคนจริง. ห้ามลบคนเพื่อให้ใช้รุ่นฟรี. "
        "transition = การเปลี่ยนภาพเข้าสู่ช็อตนี้ให้ต่อกันเนียนแบบหนัง: dissolve = ภาพจางซ้อนนุ่มๆ (ฉากเดิมต่อเนื่อง); "
        "fadeblack = มืดลงแล้วค่อยสว่างเข้าช็อตนี้ (เปลี่ยนสถานที่ เช่น ใต้น้ำ→ป่า, เปลี่ยนเวลา เช่น กลางวัน→กลางคืน, ข้ามเวลา, ย้อนอดีต, เปิดซีเควนซ์ใหม่); "
        "cut = ตัดเร็ว (จังหวะกระแทกในฉากต่อสู้หรือเหตุการณ์ฉับพลันเท่านั้น). "
        "shot = เลขช็อตในวงเล็บ. characters = ชื่อตัวละครที่ปรากฏในภาพ (ว่างได้ถ้าเป็นภาพสถานที่). "
        "prompt = ภาพแรกของคลิป ภาษาไทย: ขนาดภาพ มุมกล้อง เลนส์ ใครอยู่ตรงไหนของจอทำอะไร ที่ไหน เวลา แสง อารมณ์. "
        "video_prompt = สิ่งที่เกิดตลอดคลิปที่เริ่มจากภาพนั้น ภาษาไทย: การกระทำหลัก 1 อย่าง สีหน้า สิ่งรอบตัว "
        "และกล้องเคลื่อนอย่างไร (ดอลลี่เข้า/ถอย แทร็กตาม เครน แพน ถือกล้องสั่นเล็กน้อยในฉากต่อสู้) ให้เต็มความยาวช็อต ไม่มีบทพูด ไม่มีตัวหนังสือ. "
        "slow = true เมื่อเหมาะกับภาพสโลว์โมชัน 2 เท่า (บรรยากาศ วิว ฉากเงียบ เศร้า ลึกลับ การเคลื่อนไหวช้าๆ); "
        "false เมื่อมีแอ็กชันเร็ว ต่อสู้ วิ่ง หรือท่าทางที่ต้องดูเป็นธรรมชาติ. "
        "cheap = true เฉพาะช็อตง่ายที่ไม่สำคัญ (วิว ทะเล ท้องฟ้า สถานที่ สิ่งของ ขยับน้อย ไม่เห็นหน้าตัวละครชัด) "
        "ใช้โมเดลราคาถูกได้; false เมื่อเห็นตัวละครชัด มีการกระทำหรืออารมณ์สำคัญ."
        "\n\n" + lines
    )


VIDEO_AUDIO_RULE = (
    "This audio rule overrides any conflicting audio instructions elsewhere in the prompt. "
    "AUDIO: Absolutely no music, background music, score, songs, melodies or musical instruments. "
    "Use only natural ambience and diegetic sound effects matching the visible scene and action "
    "(wind, waves, animal calls or footsteps only where appropriate). "
    "Do not invent animals or events just to add sound. Keep scripted dialogue unchanged; "
    "no additional speech. Natural sound effects remain audible in shots without dialogue."
)


def with_video_audio(prompt: str, scene: dict) -> str:
    effects = str(scene.get("sound_effects") or "").strip()
    if effects and "[เสียงเอฟเฟกต์] " + effects not in prompt:
        prompt += "\n[เสียงเอฟเฟกต์] " + effects
    if VIDEO_AUDIO_RULE not in prompt:
        prompt += "\n" + VIDEO_AUDIO_RULE
    return prompt


def motion_request(items: list, era: str, horror: bool = False) -> str:
    """Write each clip's video prompt from its finished first frame (attached in order) and the script.

    items: dicts with shot, seconds, line, characters, before, after, planned,
    continuity, dialogue, bodies, notes (problems already seen in this shot).
    """
    blocks = []
    for k, it in enumerate(items, 1):
        rows = [f"รูปที่ {k} = ช็อต {it['shot']} (คลิปยาว {it.get('seconds') or '?'} วินาที)",
                f"คำบรรยายของช็อตนี้: {it.get('line') or '-'}",
                f"ตัวละครในช็อต: {it.get('characters') or '-'}"]
        if it.get("before"):
            rows.append(f"ช็อตก่อนหน้า: {it['before']}")
        if it.get("after"):
            rows.append(f"ช็อตถัดไป: {it['after']}")
        if it.get("planned"):
            rows.append(f"แผนการเคลื่อนไหวเดิม (ร่างก่อนมีรูป): {it['planned']}")
        if it.get("continuity"):
            rows.append(f"สภาพต่อเนื่องที่ต้องคงไว้: {it['continuity']}")
        # Always stated: a shot without a script line is silent, so the writer never invents speech.
        rows.append(f"บทพูด: {it['dialogue']}" if it.get("dialogue") else "บทพูด: ไม่มีบทพูด — ห้ามใครพูดหรือขยับปาก")
        if it.get("bodies"):
            rows.append(f"ร่างกาย: {it['bodies']}")
        if it.get("notes"):
            rows.append(f"ปัญหาที่เคยเจอในช็อตนี้ (ห้ามเกิดอีก): {it['notes']}")
        blocks.append("\n".join(rows))
    return (
        f"รูปที่แนบมา {len(items)} รูปคือภาพแรกจริงของคลิปวิดีโอ AI แต่ละช็อตของเรื่องนี้ (เรียงตามลำดับด้านล่าง; "
        "ภาพแรกวาดตามสตอรี่บอร์ดแล้ว). เขียนพรอมต์วิดีโอใหม่ของแต่ละช็อตให้ครบทุกด้านและชัดพอที่โมเดลวิดีโอ AI เข้าใจได้ทันที. "
        "video_prompt คือคำสั่งฉบับใช้งานจริง: เขียนเฉพาะช็อตนี้จากรูปจริงและเหตุการณ์จริง ไม่ทวนบททั้งเรื่อง ไม่คัดลอกแม่แบบหรือข้อความตัวอย่างไปวาง. "
        "ให้รายละเอียดพอให้สร้างตรงภาพ: สถานะเริ่มต้นที่เห็น, การกระทำและปฏิกิริยาเป็นจังหวะตามเวลาคลิป, ส่วนร่างกาย/ทิศทางที่ขยับ, "
        "ตำแหน่งและลักษณะที่ต้องคงเดิม, จังหวะจบ, กล้อง/แสง/บรรยากาศ/เสียงที่เข้ากับภาพ. ห้ามย่อจนเหลือคำสั่งกว้างๆ เช่น 'ขยับเล็กน้อย'. "
        "video_prompt เขียนเป็นหัวข้อตามลำดับนี้ทุกช็อต: "
        "[เปิดภาพ] ตรงกับที่เห็นจริงในรูป: ใครอยู่ตรงไหนของจอ หันทางไหน ท่าทางตอนเริ่ม — คลิปเริ่มจากภาพนี้พอดี "
        "ห้ามระบุขนาดภาพ (Wide/Medium/Close-up) เลนส์ มุมกล้อง หรือรูปพรรณหน้าตา เพราะรูปเริ่มต้นกำหนดไว้แล้ว "
        "พรอมต์วิดีโอมีหน้าที่บอกแค่ท่าทาง สีหน้า และการขยับของตัวละคร; "
        + BACK_TURNED_RULE + NO_TALK_RULE +
        "[การแสดง 0–N วินาที] (N = ความยาวคลิปของช็อตนั้นตามที่ระบุในข้อมูลช็อต) แบ่งตามเวลาให้เต็มความยาวคลิป เช่น "
        "'0–3 วินาที: … / 3–7 วินาที: … / 7–10 วินาที: …' เน้นการเปลี่ยนสีหน้าและอารมณ์เล็กๆ (ดวงตา แก้ม มุมปาก ริมฝีปาก) "
        "และท่าทางของแต่ละคนตามเวลา ช็อตที่มีบทพูดให้เริ่มพูดที่วินาที 0 และพูดจบตามเวลาพูดจริงที่ระบุ แล้วปิดปาก; "
        "การกระทำต้องเล่าเหตุการณ์ของคำบรรยายช็อตนี้ ต่อจากช็อตก่อน และพาไปสู่ช็อตถัดไป มีการกระทำหลัก 1 อย่างที่เห็นชัด "
        "บอกว่าใครทำอะไร ด้วยส่วนไหนของร่างกาย ไปทางไหน (ซ้าย/ขวา/เข้าหากล้อง) และผลที่เกิด; "
        "ฉากต่อสู้/แอ็กชัน: ช็อตละ 1 จังหวะ (โจมตี / หลบ / ปะทะ / ล้ม) บอกผู้โจมตี อาวุธหรือส่วนของร่างกาย จุดที่โดน และปฏิกิริยา "
        "ห้ามเขียนแค่ 'ต่อสู้กัน'; "
        "[ร่างกาย] ทุกตัวในเฟรม (คน สัตว์ สิ่งมีชีวิตในตำนาน ผี หุ่น) ขยับได้เฉพาะแบบที่ร่างกายของตัวนั้นทำได้จริงตาม 'ร่างกาย' "
        "ที่ให้ไว้ — ตัวที่ไม่มีมือ/ขาห้ามทำท่าที่ต้องใช้มือ/ขา, สัตว์สี่ขาเดินสี่ขา, คนมี 2 แขน 2 ขา มือละ 5 นิ้ว; "
        "[เสียง] เขียนทุกช็อต: 'ไม่มีบทพูด ทุกคนปากปิด ไม่มีเสียงผู้บรรยายจากวิดีโอ AI ใช้เพียงเสียงบรรยากาศเบาๆ' หรือ "
        "'มีบทพูด: ชื่อ พูดว่า …' ตามข้อมูลบทพูดของช็อตนั้นเท่านั้น; "
        "[การหันหน้า] เขียนทุกช็อตจากรูปจริง: แต่ละคนหันหน้าเข้ากล้อง หันข้าง หรือหันหลัง และคงทิศนั้นตลอดคลิป "
        "(คนที่หันหลังห้ามหันหน้ามา); "
        "[กล้องและแสง] ไม่ต้องเขียนขนาดภาพ มุม หรือเลนส์ (ภาพเริ่มต้นกำหนดไว้แล้ว) เลือกกล้องนิ่งเป็นหลัก "
        "หรือเคลื่อนช้ามากเพียงทิศเดียวเมื่อการกระทำในช็อตได้ประโยชน์ เช่น ดอลลี่ถอยเล็กน้อยเพื่อเผยพื้นที่ที่เกี่ยวกับเรื่อง; "
        "ระบุการเคลื่อนกล้องจากเหตุผลของช็อต ไม่ใส่การเคลื่อนกล้องแบบแม่แบบ; ระบุแสงตามภาพ "
        "ห้ามซูมหรือดอลลี่เข้าใกล้จนภาพกว้างกลายเป็นภาพใกล้ (โมเดลวิดีโอจะตัดหรือละลายภาพไปเป็นภาพใกล้แทน); "
        "[บรรยากาศ] สิ่งรอบตัวที่ขยับ (น้ำ ลม ฝุ่น ไฟ ผม ผ้า) แสงและอารมณ์; "
        "[เสียงเอฟเฟกต์] ระบุเสียงธรรมชาติและเสียงการกระทำที่ตรงกับแต่ละช็อต เช่น ลม คลื่นทะเล "
        "เสียงร้องและฝีเท้าสัตว์ที่อยู่ในฉาก เลือกเฉพาะเสียงที่เหมาะกับภาพและเหตุการณ์ ไม่เพิ่มสัตว์หรือเหตุการณ์เพื่อทำเสียง. "
        "ห้ามมีเสียงเพลงหรือดนตรีประกอบเด็ดขาด แต่ไม่ใช่ปิดเสียงทั้งหมด; "
        "คืน sound_effects เป็นคำบรรยายเสียงเฉพาะช็อตด้วย. " + VIDEO_AUDIO_RULE + " " +
        "[การกำกับอารมณ์] 1–2 ประโยค: อารมณ์ที่ต้องแสดงออกทางสีหน้าและสายตา แบบเก็บๆ ไม่เกินจริง; "
        "[ข้อห้ามและความต่อเนื่อง] ขึ้นต้น 'One continuous N-second shot.' แล้วตามด้วยข้อห้ามเฉพาะช็อตนี้เป็นข้อๆ ขึ้นต้นด้วย '* ห้าม…' "
        "(เช่น ห้ามหันหน้ามองกล้อง ห้ามเดินออกจากตำแหน่ง ห้ามตัวละครอื่นเข้ามา); "
        "[ผลลัพธ์ที่ต้องการ] 1 ประโยค สรุปภาพที่ควรได้. "
        "anatomy = เฉพาะเรื่องร่างกายที่ต้องระวังในเฟรมนี้ (ท่าตอนเริ่ม ส่วนที่เห็น/ถูกบัง ส่วนที่ต้องขยับ) "
        "ไม่ต้องทวน 'ร่างกาย' ที่ให้ไว้. "
        "negative = negative prompt ของช็อตนี้: สิ่งที่ห้ามปรากฏตลอดคลิป คั่นด้วยจุลภาค ระบุเจ้าของเสมอ "
        "(เช่น มือบนตัวพญานาค, ขาที่ห้าบนตัวม้า, นิ้วเกินบนมือคน, ตัวละครใหม่, เปลี่ยนสถานที่, ตัวหนังสือ — "
        "ห้ามเขียนแค่ 'มือ' เฉยๆ เพราะคนในเฟรมยังต้องมีมือ) และสิ่งที่ผิดบทหรือผิดยุคของช็อตนี้. "
        + REALISM_NOTE + ". ไม่มีตัวหนังสือ ไม่มีคนเล่าเรื่อง. "
        + (HORROR_NOTE if horror else "")
        + f"ยุค/บรรยากาศ: {era}. "
        "ตอบ JSON เท่านั้น: {\"shots\":[{\"shot\":1,\"seen\":\"\",\"video_prompt\":\"\",\"sound_effects\":\"\",\"anatomy\":\"\",\"negative\":\"\",\"shot_type\":\"character\",\"has_people\":true}]} "
        "shot_type=scenery เฉพาะภาพวิว/เมืองว่างที่ไม่มีตัวละคร; นอกนั้น character หรือ action. "
        "has_people ต้องตัดสินจากรูปจริง: true ถ้าเห็นคนรวมถึงตัวประกอบหรือเงาคน; false เฉพาะไม่มีคนจริง. "
        "seen = สิ่งที่เห็นในรูปจริงตามตาเห็น (ไม่ใช่ตามบท) 1–2 ประโยค: มีใครบ้าง อยู่ตรงไหน หันหน้า/หันข้าง/หันหลัง "
        "ทำอะไร ถืออะไร มุมกล้อง สถานที่ — ใช้ตรวจว่าคำสั่งตรงกับรูปก่อนส่งเจน.\n\n"
        + "\n\n".join(blocks)
    )


def compact_motion_request(items: list, era: str, horror: bool = False) -> str:
    """Bounded retry payload when ChatGPT explicitly rejects the full motion request as too long."""
    def cut(value, limit):
        return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]

    blocks = []
    for item in items:
        rows = [f"ช็อต {item['shot']} · {item.get('seconds') or '?'} วินาที",
                f"คำบรรยาย: {cut(item.get('line'), 300) or '-'}",
                f"ตัวละคร: {cut(item.get('characters'), 350) or '-'}",
                f"แผนเดิม: {cut(item.get('planned'), 450) or '-'}",
                f"ความต่อเนื่อง: {cut(item.get('continuity'), 250) or '-'}",
                f"บทพูด: {cut(item.get('dialogue'), 250) or 'ไม่มี — ทุกคนปากปิด'}",
                f"ร่างกาย: {cut(item.get('bodies'), 350) or '-'}"]
        if item.get("notes"):
            rows.append("ห้ามเกิดซ้ำ: " + cut(item["notes"], 150))
        blocks.append("\n".join(rows))
    return (
        "ดูภาพแรกที่แนบของแต่ละช็อต แล้วเขียนคำสั่งวิดีโอภาษาไทยให้ตรงรูปและบท: "
        "เริ่มจากตำแหน่ง/ทิศหน้าที่เห็นจริง, การกระทำหลัก 1 อย่างตามช่วงเวลา, สีหน้า, "
        "กล้องนิ่ง, แสงและสิ่งแวดล้อมที่ขยับ. ห้ามเปลี่ยนตัวละคร สถานที่ ร่างกาย เสื้อผ้า "
        "หรือให้คนที่หันหลังหันมาหากล้อง. ไม่มีบทพูดให้ทุกคนปากปิด; มีบทพูดให้พูดเฉพาะข้อความที่ให้. "
        "ระบุเสียงเอฟเฟกต์ธรรมชาติ/การกระทำที่มีในฉาก และห้ามมีเพลงหรือดนตรีเด็ดขาด. "
        f"ยุค/บรรยากาศ: {cut(era, 160) or '-'}; "
        + (cut(HORROR_NOTE, 220) + "; " if horror else "")
        + "ตอบ JSON เท่านั้น: {\"shots\":[{\"shot\":1,\"seen\":\"\",\"video_prompt\":\"\","
          "\"sound_effects\":\"\",\"anatomy\":\"\",\"negative\":\"\","
          "\"shot_type\":\"character\",\"has_people\":true}]}\n\n"
        + "\n\n".join(blocks)
    )


def is_prompt_too_long_error(error) -> bool:
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        message = str(error)
        if "prompt_too_long" in message or re.search(
            r"ข้อความ(?:ที่คุณส่ง)?ยาวเกินไป|(?:your\s+)?message\s+(?:is|was)\s+too\s+long|message.{0,40}too\s+long",
            message, re.IGNORECASE
        ):
            return True
        error = error.__cause__ or error.__context__
    return False


def base_looks_request(described: list) -> str:
    """Once per story: every character's look at their first appearance, without changes that come later."""
    lines = "\n".join(f"- {name}: {look}" for name, look in described)
    return (
        "คำบรรยายตัวละครด้านล่างอาจปนสภาพที่เกิดทีหลังในเรื่อง (เช่น ขาขาดตอนท้าย แผลจากเหตุการณ์ ร่างเละหลังตาย "
        "ผมหงอกตอนแก่) ทำให้รูปช่วงต้นเรื่องผิด. ตามบทในประวัตินี้ เขียนรูปลักษณ์ของแต่ละตัว 'ตอนปรากฏตัวครั้งแรกในเรื่อง' ใหม่: "
        "ตัดทุกอย่างที่เกิดขึ้นทีหลังออก (สิ่งนั้นจะใส่เองเฉพาะช่วงที่เกิดแล้ว) แต่คงสิ่งที่เป็นมาตั้งแต่ต้นเรื่องไว้ "
        "(เช่น พิการแต่กำเนิด แผลเป็นเก่า หรือเป็นผีตั้งแต่แรก). เขียนสั้นและชัดสำหรับวาดภาพ ชื่อตรงตามรายชื่อ. "
        "ตอบ JSON เท่านั้น: {\"looks\":[{\"name\":\"\",\"look\":\"\",\"later\":\"\"}]} "
        "later = สิ่งที่ตัดออกเพราะเกิดทีหลัง (ว่างได้).\n\n" + lines
    )


def same_person_request(names: list) -> str:
    """Once per story: characters that are another form of another character (same face)."""
    return (
        "จากบทในประวัตินี้ ตัวละครในรายชื่อด้านล่าง ตัวไหนเป็น 'คนเดียวกัน' กับอีกตัวแต่อยู่ในอีกร่าง "
        "เช่น ผีหรือวิญญาณของคนที่ตายไปแล้ว ร่างที่ถูกสิง หรือร่างที่แปลงไป (ไม่นับคนละคนที่แค่เกี่ยวข้องกัน). "
        "form = ชื่อร่างอื่น, person = ชื่อตัวละครร่างปกติของคนนั้น (ต้องเป็นชื่อในรายชื่อตรงตัว), "
        "how = ร่างนี้ต่างจากร่างปกติอย่างไรสั้นๆ (เช่น วิญญาณหลังตายจากรถชน ร่างซีดโปร่ง). "
        "ถ้าบทไม่บอกชัดว่าเป็นของใคร ให้เลือกตัวที่บทบอกว่าตายหรือกลายร่างตรงกับร่างนี้ที่สุด. "
        f"รายชื่อ: {', '.join(names)}. "
        "ตอบ JSON เท่านั้น: {\"forms\":[{\"form\":\"\",\"person\":\"\",\"how\":\"\"}]} ถ้าไม่มีให้ตอบ {\"forms\":[]}"
    )


def bodies_request(names: list, era: str) -> str:
    """Once per story: how every character's body is built, moves, and what must never appear on it."""
    return (
        "ทำ 'ใบร่างกาย' ของทุกตัวละครในเรื่องนี้ (ตามบทและ Context ในประวัตินี้) ไว้ใช้คุมรูปและวิดีโอ AI ไม่ให้ร่างกายผิด. "
        "ทุกตัว ทั้งคน สัตว์ สิ่งมีชีวิตในตำนาน ผี ยักษ์ เทวดา หุ่น หรือสิ่งของที่ขยับได้: "
        "kind = ประเภท (คน/สัตว์/สิ่งมีชีวิตในตำนาน/ผี/สิ่งของ ...); "
        "body = ร่างกายจริงสั้นๆ 1 ประโยค: มีอะไร ไม่มีอะไร จำนวนแขน ขา ปีก หาง หัว ผิว/เกล็ด/ขน ขนาด "
        "(ตามความเชื่อไทยหรือตามบท เช่น พญานาค = งูยักษ์มีหงอน ไม่มีแขนขา); "
        "moves = เคลื่อนที่ แสดงอารมณ์ และต่อสู้ด้วยอะไร และท่าที่มักพลาด เช่น 'หมอบ' ของตัวนี้คืออะไร; "
        "negative = สิ่งที่ห้ามมีบนตัวนี้ คั่นด้วยจุลภาค ระบุเจ้าของ (เช่น มือบนตัวพญานาค, นิ้วเกินบนมือนางแก้ว, ปีกบนตัวม้า). "
        "ถ้าบทบอกว่าตัวละครแปลงร่าง ให้ใส่ forms = ร่างแต่ละร่างและช่วงที่ใช้. "
        f"ยุค/บรรยากาศ: {era or '-'}. รายชื่อ: {', '.join(names) or '-'}. "
        "ตอบ JSON เท่านั้น: {\"bodies\":[{\"name\":\"\",\"kind\":\"\",\"body\":\"\",\"moves\":\"\",\"negative\":\"\",\"forms\":\"\"}]}"
    )


# A forbidden item with one of these words means that person must stay where the first frame has them.
STAY_WORDS = ("เดิน", "ก้าว", "วิ่ง", "ออกจากจุดเดิม", "ออกจากตำแหน่ง", "ย้ายตำแหน่ง", "ย้ายไป", "เข้าหา")
# Every clip: things AI video often breaks, whatever the story.
VIDEO_NEGATIVE = ("ตัวหนังสือ, ลายน้ำ, ตัวละครใหม่ที่ไม่มีในภาพเริ่มต้น, หน้าตาหรือร่างกายเปลี่ยนไปเองโดยบทไม่ได้สั่ง, "
                  "แขนขาหรือนิ้วเกินหรือหาย, ร่างกายบิดเบี้ยว, ภาพการ์ตูนหรืออนิเมะ, ฉากเปลี่ยนกะทันหัน, "
                  "ตัดฉาก, ตัดไปช็อตอื่น, เปลี่ยนสถานที่, กิจกรรมอื่นที่ไม่ได้สั่ง")
# First line of every clip request: AI video likes to cut to new scenes inside one clip.
ONE_SHOT_RULE = ("ช็อตเดียวต่อเนื่องตลอดคลิป (one continuous shot): กล้องตัวเดียว สถานที่เดียว เวลาเดียว "
                 "เริ่มจากภาพเริ่มต้นและอยู่ในฉากนั้นจนจบคลิป ห้ามตัดฉาก ห้ามตัดไปช็อตอื่น ห้ามเปลี่ยนสถานที่ "
                 "ห้ามเพิ่มคนหรือกิจกรรมที่ไม่ได้สั่ง ทำเฉพาะการกระทำที่เขียนไว้ด้านล่าง. "
                 "คงองค์ประกอบและขนาดภาพใกล้เคียงภาพเริ่มต้น ห้ามซูมหรือดอลลี่เข้าใกล้จนกลายเป็นภาพใกล้ "
                 "ห้ามเฟดหรือละลายภาพ กล้องนิ่งเป็นหลัก อนุญาตให้เคลื่อนช้ามากอย่างนุ่มนวลเพียงทิศเดียวเมื่อคำสั่งช็อตระบุและจำเป็นต่อการเล่าเรื่อง "
                 "ตัวละครทำเฉพาะการกระทำที่ระบุไว้ใน [จังหวะ] ไม่ตรึงให้อยู่กับที่หากบทสั่งให้เคลื่อนไหว "
                 "(one continuous shot, preserve the starting composition; no cuts, fades, zoom-in or push-in; "
                 "allow only a very slow motivated single-direction camera move; characters perform only the specified action).")
_SIZE_WORDS = (("wide", ("extreme wide", "establishing", "wide shot", "wide", "ภาพกว้าง", "ช็อตกว้าง", "ระยะกว้าง")),
               ("medium", ("medium", "ระดับกลาง", "ภาพกลาง", "ช็อตกลาง")),
               ("close", ("close-up", "close up", "closeup", "ภาพใกล้", "ช็อตใกล้", "ระยะใกล้")))
_SIZE_THAI = {"wide": "ช็อตกว้าง (Wide)", "medium": "ช็อตกลาง (Medium)", "close": "ช็อตใกล้ (Close-up)"}


def shot_size(text: str) -> str:
    """'wide' / 'medium' / 'close': the shot size a request states first (it is named at the start), else ''."""
    head = str(text or "")[:420].lower()
    found = [(head.find(word), name) for name, words in _SIZE_WORDS for word in words if word in head]
    return min(found)[1] if found else ""


def motion_only_prompt(prompt: str) -> str:
    """A video prompt that only says what the people do.

    The start picture already fixes framing, lens and faces. Remove redundant [เปิดภาพ] prose that can
    contradict it, but preserve shot-specific [กล้อง] direction and other action/audio sections. Block push-ins,
    which can make the video model dissolve from a wide shot into a close-up. Prompts without sections stay as-is."""
    import re as _re
    parts = _re.split(r"(?m)^(?=\[[^\]\n]{1,20}\])", str(prompt or "").strip())
    heads = [(_re.match(r"\[([^\]\n]{1,20})\]", p) or [None, ""])[1] for p in parts]
    if not any(h in ("เปิดภาพ", "กล้อง", "กล้องและแสง") for h in heads):
        return str(prompt or "").strip()
    kept = [p.rstrip() for p, h in zip(parts, heads) if h != "เปิดภาพ" and p.strip()]
    # Keep GPT's shot-specific camera/light direction (e.g. a gentle dolly-out); only block push-ins.
    push = _re.compile(r"กล้อง(?:นิ่งหรือ)?(?:ค่อยๆ|เริ่ม)?\s*(?:ดอลลี่|ซูม|เคลื่อน|เลื่อน)(?:กล้อง)?เข้า(?:ไป)?"
                       r"(?:อย่าง)?(?:ช้ามาก|ช้าๆ|ช้า|นุ่มนวล|ต่อเนื่อง)?(?:เพียง)?(?:เล็กน้อย)?")
    kept = [push.sub("กล้องนิ่ง", p) for p in kept]
    fixed = ["[เปิดภาพ] เริ่มจากภาพเริ่มต้นที่แนบมาทุกประการ: องค์ประกอบ ตำแหน่งและหน้าตาตัวละครตามรูป"]
    return "\n".join(fixed + kept)


def reconcile_video_prompt(scene: dict) -> tuple:
    """(video prompt, note). The prompt must open on the same shot size as the picture it starts from.

    Written without seeing the picture, a video prompt may describe a close-up for a wide start image;
    the video model then cross-fades from the picture into the close-up it was told to make."""
    prompt = motion_only_prompt(str(scene.get("video_prompt") or scene.get("prompt") or "").strip())
    picture, said = shot_size(scene.get("prompt")), shot_size(prompt)
    if not picture or not said or picture == said:
        return prompt, ""
    names = ", ".join(str(c) for c in scene.get("characters") or []) or "ตัวละครในภาพ"
    still = ("[เปิดภาพ] ตามภาพเริ่มต้นทุกประการ: " + _SIZE_THAI[picture] + " "
             + str(scene.get("prompt") or "")[:900].strip() + "\n"
             f"[จังหวะ] ตลอดคลิป {names} คงท่าทางและตำแหน่งตามภาพเริ่มต้น เคลื่อนไหวเพียงหายใจเบาๆ ผ้าและผมไหวเล็กน้อย "
             "กะพริบตาอย่างเป็นธรรมชาติ\n"
             f"[กล้อง] กล้องนิ่ง ขนาดภาพ{_SIZE_THAI[picture]}และองค์ประกอบเดิมตลอดคลิป ไม่ซูม ไม่ดอลลี่ ไม่แพน ไม่ตัด ไม่เฟด")
    return still, (f"คำสั่งวิดีโอขึ้นต้นเป็น{_SIZE_THAI[said]} แต่ภาพเริ่มต้นเป็น{_SIZE_THAI[picture]} "
                   "— ใช้คำสั่งนิ่งตามภาพเริ่มต้นแทน กันภาพละลายไปเป็นอีกขนาดภาพ")
CONTINUITY_VERSION = 2  # rules changed: records made before this are built again (text only)
# Someone seen from behind in the first frame has no face there: when AI video turns them round
# it invents a face that is not the character's.
BACK_TURNED_RULE = ("คนที่หันหลังให้กล้องในภาพเริ่มต้น (เห็นแผ่นหลัง ท้ายทอย หรือเป็นไหล่ในมุมข้ามไหล่) ให้เขียนชื่อไว้ใน [เปิดภาพ] "
                    "ว่าหันหลัง และใน [จังหวะ] ว่าคงหันหลังให้กล้องตลอดคลิป ห้ามหันหน้ามาทางกล้อง (หน้าจะไม่ตรงกับตัวละคร); ")
# Narration stories: only a script line `ชื่อ : “…”` is speech; everyone else stays silent on screen.
NO_TALK_RULE = ("ช็อตที่ไม่มีบทพูด ห้ามเขียนให้ใครพูด เปิดปากพูด คุยกัน หรือตะโกน — สื่อด้วยสีหน้า สายตา และท่าทางแทน "
                "(เขียน 'นั่งฟังกันเงียบๆ' แทน 'นั่งพูดคุย'); ")
NO_TALK_LINE = ("ไม่มีบทพูด: ทุกคนในคลิปไม่พูด ปากปิดตลอด ไม่ขยับปากพูด ไม่คุยกัน สื่ออารมณ์ด้วยสีหน้า สายตา ท่าทางเท่านั้น "
                "(NO dialogue, nobody talks, mouths stay closed, no lip movement)")
NO_TALK_NEGATIVE = "คนพูด, ขยับปากพูด, เปิดปากพูด, คุยกัน, ตะโกน, ลิปซิงก์"
BACK_TURNED_WORDS = ("หันหลัง", "ข้ามไหล่", "แผ่นหลัง", "ด้านหลังให้กล้อง", "ท้ายทอย", "over-the-shoulder", "from behind")
# A jump to another scene inside a clip: mean pixel change over half a second (64x36 frames).
# Measured on real grok-lower clips: single continuous shots stay under ~25, scene jumps reach 45-90.
CUT_THRESHOLD = 30
# Checker 1: a separate GPT (temporary chat) reads the full request before any video credit is spent.
PROMPT_CHECK = (
    "คุณคือผู้ตรวจคำสั่งก่อนส่งให้ AI สร้างวิดีโอ {seconds} วินาที จากภาพเริ่มต้นของช็อต (ภาพแรกของคลิป ตามสตอรี่บอร์ด "
    "ซึ่งถูกบรรยายไว้ในส่วน [เปิดภาพ] ของคำสั่ง). "
    "AI วิดีโอทำทุกอย่างที่อ่านเจอ: ถ้าคำสั่งเอ่ยถึงกิจกรรม สถานที่ หรือเหตุการณ์อื่น มันจะตัดฉากไปทำสิ่งนั้นเองกลางคลิป. "
    "ตรวจคำสั่งทั้งหมดด้านล่าง (ทุกบรรทัด รวมบรรทัดร่างกาย ความต่อเนื่อง และ Negative) ตามเช็กลิสต์: "
    "0) [เปิดภาพ] ต้องตรงกับ 'ภาพเริ่มต้นจริง' ในข้อมูลช็อต (คน จำนวนคน หันหน้า/หันข้าง/หันหลัง สิ่งที่ถือ มุมกล้อง สถานที่) "
    "— ถ้าไม่ตรง เช่น คำสั่งบอกหันหลังแต่ในรูปหันข้าง หรือบอกว่าถือของที่ในรูปไม่มี ถือว่าไม่ผ่านร้ายแรง "
    "ให้เขียนคำสั่งใหม่ทั้งหมดจาก 'ภาพเริ่มต้นจริง' + คำบรรยายของช็อตนี้ "
    "(AI วิดีโอเห็นรูปจริง ถ้าคำสั่งบรรยายรูปอื่น มันจะเปลี่ยนคน/ฉากกลางคลิปเพื่อให้ตรงคำสั่ง); "
    "1) เป็นช็อตเดียวต่อเนื่อง สถานที่เดียว เวลาเดียว ตรงกับภาพเริ่มต้น; "
    "2) ทุกการกระทำมาจากคำบรรยายของช็อตนี้ ไม่มีกิจกรรม เหตุการณ์ หรือคนจากช่วงอื่นของเรื่อง (เช่น ทำไร่ อุ้มลูก ฟันไม้ ถ้าช็อตนี้ไม่ได้เล่า); "
    "3) ตัวละครและตำแหน่งตรงกับ [เปิดภาพ] และรายชื่อตัวละครของช็อต; "
    "4) บรรทัดร่างกายและความต่อเนื่องมีแต่รูปลักษณ์ที่มองเห็นบนตัว ไม่มีประวัติ ความสัมพันธ์ นิสัย หรือการกระทำ; "
    "5) ทำได้จริงในเวลาที่มี ไม่ยัดหลายเหตุการณ์; "
    "6) ถ้าช็อตนี้ไม่มีบทพูด (ไม่มีบรรทัด 'บทพูดของ …' ในข้อมูลช็อต) ต้องไม่มีใครพูด คุยกัน เปิดปากพูด หรือตะโกน "
    "(คำอย่าง 'พูดคุย' 'อธิบาย' 'บอก' 'ถาม' ต้องเปลี่ยนเป็นท่าทาง/สีหน้า เช่น 'นั่งฟังกันเงียบๆ'); "
    "7) ถ้า [เปิดภาพ] มีคนหันหลังให้กล้อง เห็นแผ่นหลัง หรือเป็นไหล่ในมุมข้ามไหล่ คำสั่งต้องระบุชื่อคนนั้นว่าคงหันหลังตลอดคลิป "
    "ห้ามหันหน้ามาทางกล้อง และห้ามมีจังหวะที่ให้คนนั้นหันมา (หน้าจะไม่ตรงกับตัวละคร) — ถ้าไม่มี ถือว่าไม่ผ่านและเพิ่มให้; "
    "8) ปัญหาที่ผู้ใช้เคยแจ้งของช็อตนี้ (ถ้ามีในข้อมูลช็อต) ต้องถูกแก้ชัดเจนในคำสั่ง และต้องไม่เหลือการกระทำหรือการเคลื่อนกล้อง "
    "ที่ทำให้ปัญหานั้นเกิดซ้ำ — นี่คือข้อสำคัญที่สุด; "
    "9) ไม่มีคำสั่งขัดกันเอง: [จังหวะ]/[กล้อง] ต้องไม่สั่งสิ่งที่ข้อห้ามห้ามไว้ (เช่น ห้ามเดิน แต่จังหวะให้ก้าวเข้าหาบ้าน "
    "หรือกล้องตามหลังคนเดิน) — ถ้าขัด ให้ตัดการกระทำนั้นออก; "
    "10) คนที่ต้องอยู่กับที่ ให้เขียนเชิงบวกว่า 'ยืน/นั่งอยู่ตรงตำแหน่งเดิม เท้าแนบพื้น ขยับแค่ศีรษะ มือ สีหน้า' "
    "และอย่าเขียนคำกริยาเคลื่อนที่ (เดิน ก้าว เข้าใกล้ เดินไปหา) กับคนนั้นเลยแม้ในรูปปฏิเสธ เพราะ AI วิดีโอทำตามคำที่เห็น; "
    "11) กล้อง: ใช้กล้องนิ่งหรือเคลื่อนช้ามาก 1 ทิศ ถ้ากล้องดอลลี่เข้าหาคนที่ต้องอยู่กับที่ ให้เปลี่ยนเป็นกล้องนิ่ง "
    "(ภาพที่ขยายเข้าทำให้ AI สร้างคนเดินเข้าไป); "
    "12) ชัดและพอสร้างได้: ระบุจังหวะการกระทำ/ปฏิกิริยาให้เฉพาะกับภาพและเวลาคลิป พร้อมกล้อง/แสง/เสียงเท่าที่ช็อตนี้ต้องใช้; "
    "13) การเปลี่ยนร่างของตัวละครต้องคงเป็นบุคคลเดียว ร่างเดียว ศีรษะเดียว จนจบช็อต: ห้ามแยกเป็นสองคน ห้ามร่างเดิมยังยืนอยู่ข้างร่างใหม่ ห้ามโคลนหรือสร้างคนใหม่; ถ้าบทไม่ได้สั่งแปลงร่าง ห้ามแปลงร่างเอง; "
    "14) ตรวจความต่อเนื่องกับช็อตก่อนและหลังอย่างละเอียด โดยไม่ดึงเหตุการณ์หรือท่าทางจากช็อตอื่นเข้ามาในคลิปนี้ และห้ามเปลี่ยนตัวละคร เสื้อผ้า อายุ ฉาก หรือยุคกลางคลิป; "
    "ไม่กำหนดเพดานตัวอักษร ตัดเฉพาะคำซ้ำหรือข้อห้ามซ้ำ ห้ามตัดรายละเอียดจำเป็นหรือเปลี่ยนการกำกับกล้องเฉพาะช็อตเป็นแม่แบบกล้องนิ่ง. "
    "ถ้าผ่านทุกข้อ ตอบ pass=true. ถ้าไม่ผ่าน ใส่ problems และเขียนใหม่: video_prompt = ส่วนหลักของคำสั่ง "
    "(รูปแบบเดิม [เปิดภาพ] [จังหวะ] [ร่างกาย] [กล้อง] [บรรยากาศ] เฉพาะช็อตนี้), anatomy = ร่างกายของคนในเฟรมนี้สั้นๆ (รูปลักษณ์เท่านั้น), "
    "continuity = สภาพที่มองเห็นบนตัวที่ต้องคงไว้ (ว่างได้). "
    "english = คำสั่งฉบับสุดท้ายทั้งหมด (ฉบับที่แก้แล้วถ้าไม่ผ่าน) แปลเป็นภาษาอังกฤษสำหรับโมเดลวิดีโอ: ครบทุกส่วนและทุกข้อห้าม "
    "เขียนกระชับ ชัด เป็นคำสั่งเชิงบวกก่อน (one continuous shot, single location, no dialogue — human mouths closed ถ้าไม่มีบทพูด แต่คงเสียงธรรมชาติและเอฟเฟกต์, "
    "keeps facing away ถ้ามีคนหันหลัง) ชื่อคนไทยเขียนทับศัพท์ และปิดท้ายด้วยบรรทัด 'Negative: ...'; "
    "ถ้ามีบทพูด ให้คงประโยคที่พูดเป็นภาษาไทยตามเดิมในเครื่องหมายคำพูด. "
    "ตอบ JSON เท่านั้น: {{\"pass\":true,\"problems\":[],\"video_prompt\":\"\",\"anatomy\":\"\",\"continuity\":\"\",\"english\":\"\"}}\n\n"
    "ช็อตนี้ในเรื่อง:\n{anchor}\n\nคำสั่งที่จะส่งให้ AI วิดีโอ:\n{request}")
TRANSLATE_REQUEST = (
    "แปลคำสั่งสร้างวิดีโอด้านล่างเป็นภาษาอังกฤษสำหรับโมเดลวิดีโอ AI: ครบทุกส่วนและทุกข้อห้าม ห้ามตัดหรือเพิ่มเนื้อหา "
    "เขียนกระชับ ชัด ข้อห้ามสำคัญเขียนเป็นคำสั่งเชิงบวกก่อน (one continuous shot, no dialogue — human mouths closed แต่คงเสียงธรรมชาติและเอฟเฟกต์, "
    "keeps facing away from the camera สำหรับคนที่หันหลัง) ชื่อคนไทยเขียนทับศัพท์ ประโยคบทพูดคงเป็นภาษาไทยในเครื่องหมายคำพูด "
    "ปิดท้ายด้วยบรรทัด 'Negative: ...'. ตอบ JSON เท่านั้น: {{\"english\":\"\"}}\n\n{request}")
# Checker 2: after the clip, a GPT look at its frames decides whether it can be used.
CLIP_CHECK = (
    "คุณคือผู้ตรวจคุณภาพ (QC) วิดีโอของกองถ่ายภาพยนตร์ ละเอียด เข้มงวด และไม่ปล่อยผ่านสิ่งที่ผิด "
    "หน้าที่คือดูเฟรมจริงทีละเฟรมแล้วตัดสินว่าคลิป AI นี้ใช้ในหนังได้หรือไม่ ห้ามเดาจากคำสั่ง ให้ดูจากภาพเท่านั้น\n\n"
    "รูปที่แนบมี 1 รูป: ด้านบนซ้ายคือภาพเริ่มต้นที่ตั้งใจไว้ (ใช้เทียบ) ด้านล่างคือเฟรมจากคลิปยาว {length} วินาที "
    "เรียงซ้ายไปขวา บนลงล่าง ทุก {step} วินาที (เฟรมที่ k นับจาก 0 = วินาทีที่ k×{step}). "
    "โปรแกรมตรวจภาพกระโดดในเครื่องพบที่วินาที: {cuts}.\n\n"
    "ตรวจทีละข้อ ทุกเฟรม:\n"
    "1) ช็อตเดียวต่อเนื่อง: ไม่ตัดไปฉาก สถานที่ หรือเหตุการณ์อื่น\n"
    "2) ตัวละคร: หน้า ทรงผม เสื้อผ้า อายุ เหมือนภาพเริ่มต้นทุกเฟรม ไม่กลายเป็นคนอื่น ไม่มีคนใหม่โผล่มา\n"
    "3) ร่างกาย: นับแขน ขา มือ นิ้ว ศีรษะ ของทุกคนในทุกเฟรม ต้องครบและไม่เกิน ข้อต่อไม่บิดผิดทาง ไม่ละลาย ไม่ทะลุกัน\n"
    "4) การเคลื่อนไหว: ทำตาม 'สิ่งที่ต้องเกิด' ด้านล่าง และไม่ทำสิ่งที่ห้าม เช่น คนที่ต้องอยู่กับที่ ห้ามเดิน ก้าว หรือเปลี่ยนตำแหน่ง "
    "(เทียบตำแหน่งเท้าและระยะกับฉากหลังในเฟรมแรกกับเฟรมท้าย)\n"
    "5) การพูด: {speech}\n"
    "6) ทิศทาง: คนที่หันหลังในภาพเริ่มต้นต้องหันหลังตลอด\n"
    "7) ไม่มีตัวหนังสือ ลายน้ำ หรือภาพการ์ตูน\n\n"
    "ตัดสิน: pass = ผ่านทุกข้อ; trim = ช่วงแรกผ่านทุกข้อ แต่หลังจากนั้นผิด — use_until = วินาทีสุดท้ายที่ยังผ่านทุกข้อ; "
    "redo = ผิดตั้งแต่ต้น หรือส่วนที่ผ่านสั้นกว่า 2 วินาที. ถ้าไม่แน่ใจว่าผิดหรือไม่ ให้ระบุใน problems และเลือกทางที่เข้มกว่า. "
    "problems = รายการปัญหาที่เห็นจริง พร้อมวินาที (เช่น 'วินาที 6: ทัดก้าวเท้าเดินเข้าหาบ้าน'); reason = สรุปสั้นภาษาไทย. "
    "ตอบ JSON เท่านั้น: {{\"verdict\":\"pass\",\"use_until\":0,\"problems\":[],\"reason\":\"\"}}\n\n"
    "ช็อตนี้ในเรื่อง:\n{anchor}\n\nสิ่งที่ต้องเกิดในคลิป:\n{action}\n\nสิ่งที่ห้ามเด็ดขาด:\n{banned}")


def image_data_url(path, max_side: int = 768) -> str:
    """A small JPEG data URL of one picture for a GPT look."""
    import io
    from PIL import Image
    with Image.open(path) as image:
        pic = image.convert("RGB")
    pic.thumbnail((max_side, max_side))
    buffer = io.BytesIO()
    pic.save(buffer, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def file_digest(path) -> str:
    import hashlib
    return hashlib.md5(Path(path).read_bytes()).hexdigest()


def wait_until_video_decodable(path, timeout_seconds=120):
    """Wait for an accepted download to become complete before copying or probing.

    A completed cloud task can be reported while the local MP4 is still being
    written, including its moov/metadata atom. Never treat a zero-byte copy as a
    completed clip or submit another paid request because of a local file race.
    """
    import ai_slow2x
    source = Path(path)
    ffmpeg = ai_slow2x.ensure_ffmpeg_tool()
    deadline = time.monotonic() + timeout_seconds
    stable_size = 0
    previous_size = -1
    last_error = ""
    while time.monotonic() < deadline:
        try:
            size = source.stat().st_size
            if size > 1024 and size == previous_size:
                stable_size += 1
            else:
                stable_size = 0
            previous_size = size
            if stable_size >= 2:
                ai_slow2x._video_dimensions(ffmpeg, source)
                return str(source)
        except (OSError, RuntimeError, ValueError) as exc:
            last_error = str(exc)
        time.sleep(1)
    raise RuntimeError("ไฟล์วิดีโอดาวน์โหลดไม่สมบูรณ์ก่อนประมวลผล: "
                       + (last_error or f"{source.name} ยังไม่พร้อม"))


def video_first_frame_rgb(path):
    """Decode a paid clip's first frame locally, without another provider call."""
    import io
    import subprocess
    from PIL import Image
    import ai_slow2x
    ffmpeg = ai_slow2x.ensure_ffmpeg_tool()
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(path),
         "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
        capture_output=True, timeout=40)
    if result.returncode or not result.stdout:
        raise RuntimeError("ถอดเฟรมแรกจากคลิปที่ดาวน์โหลดไม่ได้")
    with Image.open(io.BytesIO(result.stdout)) as first:
        return first.convert("RGB")


def assert_video_first_frame_not_other_scene(path, index, scenes):
    """Refuse a paid result that clearly belongs to an adjacent scene.

    Only flag a very strong mismatch; ordinary image-to-video motion and
    similar adjacent stills must never trigger another automatic paid request.
    """
    from PIL import Image, ImageChops, ImageStat
    own = scenes[index].get("image")
    if not own or not Path(own).is_file():
        return
    neighboring = [(j, scenes[j].get("image")) for j in (index - 1, index + 1)
                   if 0 <= j < len(scenes) and scenes[j].get("image")
                   and Path(scenes[j]["image"]).is_file()]
    if not neighboring:
        return
    try:
        frame = video_first_frame_rgb(path).resize((160, 90), Image.Resampling.BILINEAR)
        def distance(image_path):
            with Image.open(image_path) as candidate:
                still = candidate.convert("RGB").resize((160, 90), Image.Resampling.BILINEAR)
            return sum(ImageStat.Stat(ImageChops.difference(frame, still)).mean) / 3
        own_distance = distance(own)
        closest = min(((distance(image_path), j) for j, image_path in neighboring),
                      default=(float("inf"), -1))
    except (OSError, ValueError, RuntimeError):
        return  # A decoder/QA failure must not create a paid retry.
    if own_distance > 30 and closest[0] < 18 and own_distance > closest[0] * 2.2:
        raise RuntimeError(
            f"คลิปฉาก {index + 1} ดูเหมือนภาพของฉาก {closest[1] + 1} "
            f"(ต่างจากรูปตัวเอง {own_distance:.1f}, รูปอีกฉาก {closest[0]:.1f}); "
            "ไฟล์ต้นฉบับยังอยู่ ห้ามส่งสร้างซ้ำอัตโนมัติ")


def operator_visual_review_key(scene: dict) -> str:
    """Fingerprint the actual first frame and every motion-relevant field.

    An AI Operator visual inspection never masquerades as GPT Web's own
    image-review result. Changing the still, prompt, dialogue, model or rules
    invalidates this approval and restores the ordinary GPT verification.
    """
    import hashlib
    image = str(scene.get("image") or "")
    if not image or not Path(image).is_file():
        return ""
    try:
        payload = {field: scene.get(field) for field in (
            "prompt", "dialogue", "line", "clip_model", "clip_seconds", "forbid",
            "fix_forbid", "continuity", "characters", "sound_effects", "seen",
            "clip_no_dialogue")}
        payload["video_prompt"] = with_video_audio(str(scene.get("video_prompt") or ""), scene)
        payload["image_md5"] = file_digest(image)
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                         default=str).encode("utf-8")).hexdigest()
    except (OSError, ValueError, TypeError):
        return ""


def operator_visual_review_valid(scene: dict) -> bool:
    review = scene.get("operator_visual_review") or {}
    if not (review.get("reviewed_by") == "ChatGPT AI Operator"
            and review.get("key") and str(scene.get("seen") or "").strip()
            and str(scene.get("video_prompt") or "").strip()):
        return False
    if review["key"] == operator_visual_review_key(scene):
        return True
    # Same Grok image-to-video family: a runtime Lower -> Lite selection must not
    # invalidate a visual first-frame review of the *same* image and motion prompt.
    # The alternative fingerprint changes ONLY the model; any edited image,
    # dialogue, scene, timing or motion instruction still invalidates the review.
    if scene.get("clip_model") == VIDEO_GROK_LITE_MODEL:
        prior = dict(scene, clip_model=VIDEO_GROK_LOWER_MODEL)
        return review["key"] == operator_visual_review_key(prior)
    return False


def clip_ambience_selected(scene, index):
    """ponytail: prompt heuristic, not audio separation; add separation only if needed."""
    if str(scene.get("dialogue") or "").strip():
        return False
    text = " ".join(str(scene.get(k) or "") for k in ("sound_effects", "seen", "video_prompt" )).lower()
    return index % 3 == 0 and any(word in text for word in
        ("น้ำ", "ลม", "คลื่น", "ฝน", "เดิน", "ช้าง", "นก", "water", "wind", "wave", "rain", "footstep"))


def parse_json_reply(text: str) -> dict:
    text = str(text or "").strip()
    # ChatGPT may wrap code as <CodeBlock language="json" editable={true}>…</CodeBlock>.
    clean = re.sub(r"</?CodeBlock\b[^>]*>", "", text).strip()
    decoder = json.JSONDecoder()
    for candidate in [clean] + re.findall(r"```(?:json)?\s*([\s\S]*?)```", clean):
        start = candidate.find("{")
        for _ in range(50):  # skip a stray "{" (e.g. in a tag) and try the next one
            if start < 0:
                break
            try:
                value, _ = decoder.raw_decode(candidate[start:])
                if isinstance(value, dict):
                    return value
            except ValueError:
                pass
            start = candidate.find("{", start + 1)
    snippet = " ".join(text.split())[:90]
    raise RuntimeError(f"GPT ไม่ได้ตอบเป็น JSON ({len(text)} ตัวอักษร: {snippet or 'ว่าง'})")


def retry_structured_gpt_reply(send, *, label, valid=None, attempts=3, on_retry=None):
    """Retry only a completed GPT answer with malformed JSON or a wrong schema.

    A transport timeout is *not* retried here: the provider may have accepted
    that request, and another submission could duplicate work or credit use.
    send(attempt_number) issues a fresh text/analysis request each time.
    """
    last = None
    for attempt in range(1, max(1, attempts) + 1):
        raw = send(attempt)  # Network/provider errors propagate without resubmission.
        try:
            parsed = parse_json_reply(raw)
            if valid is not None and not valid(parsed):
                raise RuntimeError(f"GPT ตอบ JSON แต่ข้อมูล{label}ไม่ครบหรือไม่ถูกต้อง")
            return parsed
        except (ValueError, RuntimeError, TypeError) as exc:
            last = exc
            if attempt >= attempts:
                break
            if on_retry:
                on_retry(attempt + 1, attempts, str(exc))
    raise RuntimeError(f"GPT ส่งข้อมูล{label}ไม่ถูกต้องหลังลอง {attempts} ครั้ง: {last}")


def auto_monitor_bootstrap_needed(project, video_mode=True, *, host=None):
    """Missing or incomplete first-time monitor binding must be set up once.

    The result is deliberately independent of other done flags: an existing
    film may have completed analysis, images, and paid clips already.
    """
    if not video_mode or not isinstance(project, dict):
        return False
    if not (project.get("done") or {}).get("monitor"):
        return True
    chat = project.get("monitor_chat")
    return not (isinstance(chat, dict) and all(
        chat.get(field) for field in ("url", "cid", "story", "host", "project_key"))
        and (host is None or str(chat["host"]).casefold() == host.casefold()))


def monitor_resume_binding(folder, host, prior):
    """A copied project gets a separate local chat and preserves its old binding."""
    folder = Path(folder)
    path_key = str(folder.resolve()).casefold()
    legacy_key = hashlib.sha256(path_key.encode("utf-8")).hexdigest()
    local_key = hashlib.sha256(f"{host.casefold()}\n{path_key}".encode("utf-8")).hexdigest()
    if not prior:
        return legacy_key, "", False
    if prior.get("story") != folder.name or not prior.get("host"):
        raise RuntimeError("แชตติดตามเดิมไม่ตรงกับเรื่องนี้")
    if str(prior["host"]).casefold() != host.casefold():
        return local_key, "", True
    if prior.get("project_key") not in (legacy_key, local_key):
        raise RuntimeError("แชตติดตามเดิมผูกกับโปรเจกต์อื่น")
    return prior["project_key"], prior.get("url") or "", False


def auto_resume_keys_with_monitor(project, keys, video_mode=True, *, host=None):
    """Prepend only the missing setup, never reset or replay later stages."""
    keys = list(keys)
    if auto_monitor_bootstrap_needed(project, video_mode, host=host):
        return ["monitor"] + [key for key in keys if key != "monitor"]
    return keys


def auto_saved_percent(project, stages):
    """Overall progress from persisted work, including partial media stages.

    A missing done.clips flag must not make 93 existing clips look like 0%.
    This does not mark any stage complete or submit generation requests.
    """
    if not project:
        return 0
    # Old project.json files predate the one-page Context/Ref stages. Keep
    # their formerly reported progress (including partial clip work) stable.
    if stages is VIDEO_STAGES and project.get("auto_progress_version") != "one_page":
        # Monitoring and SFX review are new user handoffs. Preserve historical
        # percent for unfinished legacy projects, rather than moving it back.
        stages = tuple((key, title, weight + (1 if key == "clips" else 0))
                       for key, title, weight in LEGACY_VIDEO_STAGES
                       if key not in ("monitor", "effects"))
    done = project.get("done") or {}
    scenes = project.get("scenes") or []
    total = sum(weight for _key, _title, weight in stages)
    if not total:
        return 0
    amount = 0.0
    for key, _title, weight in stages:
        fraction = 1.0 if done.get(key) else 0.0
        if scenes and key in ("images", "clips"):
            media_key = "image" if key == "images" else "clip"
            fraction = sum(
                bool(scene.get(media_key)) and os.path.isfile(str(scene[media_key]))
                for scene in scenes) / len(scenes)
        elif scenes and key == "motion":
            fraction = sum(bool(str(scene.get("video_prompt") or
                                    scene.get("video_prompt_planned") or "").strip())
                           for scene in scenes) / len(scenes)
        amount += weight * fraction
    return min(100, max(0, int(amount * 100 / total)))


def auto_work_status(busy, completed, *, error="", detail="", elapsed=0, silent_for=0, percent=0):
    """Presentation-only status for the whole Auto page (never controls jobs)."""
    if busy and silent_for >= 12 * 60:
        return ("waiting", "● รอผลนานผิดปกติ · ตรวจสอบงานที่กำลังรอ",
                f"{detail or 'กำลังรอผู้ให้บริการ'} · ทำงานมา {int(elapsed // 60)} นาที",
                "#FEF3C7", "#92400E")
    if busy:
        duration = f"{int(elapsed // 60):02d}:{int(elapsed % 60):02d}"
        return ("working", f"● กำลังทำงานอยู่ · {duration}",
                detail or "กำลังประมวลผล — งานยังไม่เสร็จ", "#DCFCE7", "#166534")
    if error:
        return ("error", "● งานหยุดเพราะเกิดข้อผิดพลาด",
                str(error)[:280], "#FEE2E2", "#991B1B")
    if completed:
        return ("done", "✓ ทำงานเสร็จแล้ว", "วิดีโอพร้อมเปิดตรวจสอบ", "#F1F5F9", "#0F172A")
    return ("idle", "○ หยุดอยู่",
            "กด ▶ ทำต่อ เพื่อเริ่มงานจากจุดที่บันทึกไว้", "#F1F5F9", "#0F172A")


# ── page ──────────────────────────────────────────────────────────────────

def install(g: dict, root: tk.Misc) -> tk.Frame:
    from snapgen_page_builder import build_page
    page, box = build_page(root, "🎞️ เล่าภาพ — ใส่บท + เสียงบรรยาย แล้วกดเริ่ม ได้วิดีโอภาพประกอบทั้งเรื่อง")
    _build(g, root, page, box, mode="image")
    return page


def _ancestors(widget) -> list:
    out = []
    while widget is not None:
        out.append(widget)
        widget = widget.master
    return out


def install_video_auto(g: dict, root: tk.Misc, slot_index: int = 1):
    """Slot 2 is the ออโต้ card on the video page (its own Generate button is covered, so no clip is
    made by mistake). Pressing the card opens ออโต้ as a full page over every Slot; ↩ goes back.
    The clips are still made through Slot 2's video machinery, which stays alive under the card."""
    runtime = g.get("_runtime_g") or g
    prompts = runtime.get("slot_prompts") or []
    if len(prompts) <= slot_index:
        return None
    slot_frame = prompts[slot_index].master.master.master  # Text -> content -> body -> Slot frame
    # The full page covers the area holding every Slot (their closest common parent).
    shared = set.intersection(*({id(w) for w in _ancestors(p.master.master.master.master)} for p in prompts))
    container = next(w for w in _ancestors(slot_frame.master) if id(w) in shared)
    panel = tk.Frame(container, bg="#F8FAFC", highlightthickness=2, highlightbackground="#60A5FA")
    header = tk.Frame(panel, bg="#DBEAFE")
    header.pack(fill="x")
    tk.Label(header, text="🤖 ออโต้ — บท + เสียง → วิดีโอทั้งเรื่อง (GPT เลือกโมเดล/ความยาวต่อช็อต)",
             bg="#DBEAFE", fg="#1E3A8A", font=("TkDefaultFont", 10, "bold")).pack(side="left", padx=10, pady=6)
    body = tk.Frame(panel, bg="#F8FAFC")
    body.pack(fill="both", expand=True)
    controls = _build(g, root, panel, body, mode="video", slot_index=slot_index)

    def show_auto(_event=None):
        panel.place(x=0, y=0, relwidth=1, relheight=1)
        panel.lift()
        controls["refresh_clip_info"]()

    def show_slots():
        panel.place_forget()  # the work goes on; the card shows where it is

    tk.Button(header, text="↩ ย่อกลับ", command=show_slots, relief="flat",
              bg="#FFFFFF", fg="#1E3A8A", cursor="hand2").pack(side="right", padx=8, pady=4)

    # The card lies over Slot 2 itself, so the Slot keeps its place in the layout.
    card = tk.Frame(slot_frame, bg="#EFF6FF", highlightthickness=2, highlightbackground="#60A5FA", cursor="hand2")
    card.place(x=0, y=0, relwidth=1, relheight=1)
    inner = tk.Frame(card, bg="#EFF6FF")
    inner.place(relx=0.5, rely=0.5, anchor="center")
    tk.Label(inner, text="🤖 ออโต้", bg="#EFF6FF", fg="#1E3A8A", font=("TkDefaultFont", 16, "bold")).pack()
    tk.Label(inner, text="บท + เสียง → วิดีโอทั้งเรื่อง", bg="#EFF6FF", fg="#475569").pack()
    tk.Label(inner, textvariable=controls["stage_var"], bg="#EFF6FF", fg="#2563EB",
             font=("TkDefaultFont", 9, "bold")).pack(pady=(4, 0))
    # Keep the entry visibly green even if the global Tk theme repaints
    # widget backgrounds: Canvas rectangle/text colors are item-owned.
    auto_open = tk.Canvas(
        inner, width=204, height=46, bg="#16A34A",
        highlightthickness=0, bd=0, relief="flat",
        cursor="hand2", takefocus=1,
    )
    auto_open_background = auto_open.create_rectangle(
        1, 1, 203, 45, fill="#16A34A", outline="#15803D", width=2,
    )
    auto_open.create_text(
        102, 23, text="เปิดหน้าออโต้", fill="#FFFFFF",
        font=("TkDefaultFont", 11, "bold"),
    )
    auto_open.pack(pady=(8, 0))
    auto_open.bind(
        "<Enter>",
        lambda _event: auto_open.itemconfigure(auto_open_background, fill="#15803D"),
    )
    auto_open.bind(
        "<Leave>",
        lambda _event: auto_open.itemconfigure(auto_open_background, fill="#16A34A"),
    )
    auto_open.bind("<Return>", show_auto)
    auto_open.bind("<space>", show_auto)
    for widget in (card, inner, *inner.winfo_children()):
        if not isinstance(widget, tk.Button):
            widget.bind("<Button-1>", show_auto)
    card.lift()
    runtime["video_auto_panel"] = panel
    runtime["video_auto_show"] = show_auto
    runtime["video_auto_hide"] = show_slots
    return panel


def _build(g: dict, root: tk.Misc, page: tk.Misc, box: tk.Misc, mode: str = "image", slot_index: int = 1) -> dict:
    from snapgen_page_builder import append_log, make_log_box, make_styled_button

    runtime = g.get("_runtime_g") or g
    video_mode = mode == "video"
    stages = VIDEO_STAGES if video_mode else STAGES
    work_dir_name = "วิดีโอออโต้" if video_mode else "เล่าภาพ"
    render_action_label = "ต่อวิดีโอใหม่" if video_mode else "อัปเดตเฉพาะที่แก้"
    bg = box.cget("bg")

    state = {"project": None, "folder": None, "busy": False, "stop": False, "lock": threading.RLock()}
    script_var = tk.StringVar(value="ลากไฟล์มาวาง หรือกดเลือก (.docx / .txt)")
    audio_var = tk.StringVar(value="ลากไฟล์มาวาง หรือกดเลือก (.wav / .mp3 / .m4a)")
    aspect_var = tk.StringVar(value="16:9")
    count_var = tk.StringVar(value="36")
    subtitle_var = tk.BooleanVar(value=False)
    style_var = tk.StringVar(value="ปกติ")
    review_var = tk.BooleanVar(value=False)
    film_var = tk.BooleanVar(value=True)  # เล่าภาพ เรื่องผี: old film look on the video
    economy_var = tk.BooleanVar(value=True)  # ออโต้: Slow 2x on every shot, longer shots, about half the credit
    video_model_var = tk.StringVar(value=VIDEO_MODEL_LABELS[VIDEO_GROK_LITE_MODEL])
    price_line_var = tk.StringVar(value="ราคาวันนี้: กำลังอ่านจากเว็บ SnapGen ...")
    prices = {"data": None}
    clip_labels = {"map": dict(CLIP_CHOICE_LABELS)}  # seconds -> menu text; rebuilt from the website's price list
    clip_choice_var = tk.StringVar(value=CLIP_CHOICE_LABELS[0])
    video_res_var = tk.StringVar(value="1080p")
    image_provider_var = tk.StringVar(value=GPT_WEB_LABEL)
    qwen_2k_var = tk.BooleanVar(value=False)
    upscale_provider_var = tk.StringVar(value=UPSCALE_LABELS["qwen"])
    stage_var = tk.StringVar(value="พร้อม")

    def economy_on() -> bool:
        return bool(video_mode and (state.get("project") or {}).get("economy", economy_var.get()))

    def apply_selected_video_model(project):
        # The selected model is authoritative for every unfinished shot, including scenery.
        # Existing completed clips are preserved to avoid consuming credits twice.
        assign_clips(project.get("scenes") or [], float(project.get("duration") or 0),
                     bool(project.get("economy", True)), economy_auto_clip_choice(project),
                     project.get("video_model"))
    detail_var = tk.StringVar(value="")
    credit_warning_var = tk.StringVar(value="")

    def slot_settings():
        """(model, clip seconds, aspect) from the Slot the auto mode drives."""
        try:
            cfg = runtime["slot_cfg_vars"][slot_index]
            model = str(cfg["model"].get() or "").strip()
            seconds = float(str(cfg["duration"].get() or "8").strip().rstrip("s") or 8)
            aspect = str(cfg["aspect"].get() or "").strip()
        except Exception:
            model, seconds, aspect = "", 8.0, "16:9"
        return model, max(2.0, seconds), aspect if aspect in SIZES else "16:9"

    def attachment_folder():
        folder = ((state.get("project") or {}).get("reference_folder") if state["busy"] else None)
        folder = folder or (runtime.get("img_ref_folder") or [None])[0]
        return folder if folder and os.path.isdir(str(folder)) else None

    def attachment_names() -> list:
        """File names (without extension) of the Image page's attachment folder."""
        folder = attachment_folder()
        if not folder:
            return []
        return sorted(os.path.splitext(n)[0].strip() for n in os.listdir(folder)
                      if os.path.splitext(n)[1].lower() in (".png", ".jpg", ".jpeg", ".webp"))

    def context_beside_attachments():
        """ออโต้: the story's Context JSON sits with the attachment folder (in it or its parent folder)."""
        import snapgen_shared_context
        folder = attachment_folder()
        if not folder:
            return None
        project = state["project"]
        text = read_script(project["script"])
        matches = []
        for place in (Path(folder), Path(folder).parent):
            for path in sorted(place.glob("*" + snapgen_shared_context.SUFFIX)):
                payload = snapgen_shared_context.load(path.with_name(path.name[: -len(snapgen_shared_context.SUFFIX)] + ".docx"))
                if payload and context_matches_script(payload, project["script"], text):
                    matches.append(payload)
        return max(matches, key=lambda p: str(p.get("saved_at") or "")) if matches else None

    def current_team_context():
        import snapgen_shared_context as shared
        project = state["project"]
        text = read_script(project["script"])
        own = shared.load(project["script"])
        if own and context_matches_script(own, project["script"], text):
            return own
        attached = context_beside_attachments()
        if attached:
            return attached
        found = shared.find(project["script"], story_text=text)
        return found if found and context_matches_script(found, project["script"], text) else None

    def sync_auto_context():
        project = state["project"]
        text = read_script(project["script"])
        if project.get("script_hash") and project["script_hash"] != script_hash(text):
            raise RuntimeError("เนื้อหาบทเปลี่ยนหลังเปิดโปรเจกต์ — เลือกไฟล์บทนี้อีกครั้งเพื่อแยกเป็นงานใหม่ "
                               "โปรเจกต์และภาพเดิมจะยังอยู่ ไม่ใช้แผน/ประวัติของบทเก่าปนกัน")
        selected = current_team_context()
        if not selected:
            raise RuntimeError("ไม่พบ Context ที่ยืนยันว่าเป็นของบทที่เลือก — ตรวจไฟล์ Context ข้างบท/โฟลเดอร์เรฟ "
                               "โปรแกรมจะไม่หยิบ Context ของเรื่องเก่ามาแทน")
        if bind_auto_context(project, selected, text, attachment_folder()):
            for key in ("bodies_failed", "history_renewed"):
                state.pop(key, None)
            log(f"ผูก Context กับบทปัจจุบัน: {Path(selected['path']).name} — ใช้ประวัติ GPT ใหม่ เก็บรูปและคลิปเดิมไว้")
        save_project()

    def attachments_for(scene, limit=6):
        """Video flow: the Image page's attachments, matched by name like Image AI does."""
        text = " ".join([str(scene.get("prompt") or ""), " ".join(scene.get("characters") or []), str(scene.get("location") or ""),
                         str(scene.get("text") or "")])
        folder = attachment_folder()
        matcher = runtime.get("img_match_refs_for_text")
        if callable(matcher):
            found = matcher(text)
            # Tests also exercise this nested helper in isolation, outside
            # _build's video_mode closure. Default to legacy matching there.
            try:
                story_folder_only = video_mode
            except NameError:
                story_folder_only = False
            if story_folder_only:
                # Image AI also remembers manual refs from unrelated stories.
                # Auto deliberately uses ONLY the selected same-story folder.
                found = references_from_story_folder(found, folder)
        else:
            found = match_reference_files(text, folder)
        paths = [str(path) for _name, path in found]
        # Character sheets are saved as ref_<name>_<id>.png: attach them by the character names of this shot, not
        # by finding the whole file name in the prompt (GPT writes only "เจ้าหญิงเขมา").
        sheets = character_ref_files(attachment_folder(), scene.get("characters") or [])
        if sheets:
            owned = {reference_character_name(Path(p).stem).casefold() for _n, p in sheets}
            paths = [str(p) for _n, p in sheets] + [
                p for p in paths if reference_character_name(Path(p).stem).casefold() not in owned]
        targets = identity_repair_targets(scene.get("identity_repair"))
        chosen = [p for p in identity_repair_refs(scene.get("identity_repair")) if Path(p).is_file()]
        if chosen:
            names = {t["character"].casefold() for t in targets}
            paths = chosen + [p for p in paths if Path(p).resolve() not in
                              {Path(r).resolve() for r in chosen}
                              and reference_character_name(Path(p).stem).casefold() not in names]
        return paths if limit is None else paths[:limit]

    def desired_count() -> int:
        if not video_mode:
            return int(count_var.get())
        duration = float((state["project"] or {}).get("duration") or 0)
        return max(1, int(-(-duration // VIDEO_AUTO_AVG_SECONDS))) if duration else 0

    def desired_aspect() -> str:
        return aspect_var.get() if aspect_var.get() in SIZES else "16:9"

    def refresh_clip_info():
        if not video_mode:
            return
        _model, _seconds, aspect = slot_settings()
        count = desired_count()
        folder = attachment_folder()
        selected = next((key for key, label in VIDEO_MODEL_LABELS.items()
                         if label == video_model_var.get()), "auto")
        selected = next((key for key, label in SEEDANCE_MODELS.items()
                         if label == video_model_var.get()), selected)
        if selected in SEEDANCE_MODELS:
            model_info = video_model_var.get() + " · ฉาก 1 + Ref ไม่เกิน 3 รูป"
        elif selected == VIDEO_MUSE_MODEL:
            model_info = video_model_var.get() + " · 10 วิ · ดูราคาปัจจุบันด้านล่าง"
        elif selected in (VIDEO_GROK_LOWER_MODEL, VIDEO_GROK_LITE_MODEL):
            model_info = video_model_var.get() + " · ทุกฉาก รวมถึงวิวและเมือง ใช้โมเดลที่เลือก ไม่สลับไป Muse"
        else:
            model_info = "อัตโนมัติ: เลือก Grok/Vela ตามช็อต ไม่ใช้ Muse AI"
        clip_info_var.set(f"ไฟล์แนบ: {Path(folder).name if folder else 'ยังไม่ได้เลือก (เลือกที่หน้ารูป AI)'} · "
                          + model_info
                          + (f" → ประมาณ {count} คลิป" if count else ""))

    # Settings can be folded once a project has scenes, leaving room for the work.
    settings_parent = tk.Frame(box, bg=bg) if video_mode else box
    settings_open = [True]
    if video_mode:
        settings_parent.pack(fill="x")

    def toggle_settings(show=None):
        settings_open[0] = not settings_open[0] if show is None else bool(show)
        if settings_open[0]:
            settings_parent.pack(fill="x", before=run_row)
        else:
            settings_parent.pack_forget()
        settings_button.config(text="ซ่อนตั้งค่า ▴" if settings_open[0] else "ตั้งค่า ▾")

    # ── input row ──
    inputs = tk.Frame(settings_parent, bg=bg)
    inputs.pack(fill="x", padx=8, pady=(4, 0))

    def file_card(parent, title, var, command):
        # One slim line (title · file · button): the plan table needs the room more.
        card = tk.Frame(parent, bg="#FFFFFF", highlightthickness=1, highlightbackground="#CBD5E1")
        card.pack(side="left", fill="x", expand=True, padx=(0, 8))
        tk.Label(card, text=title, bg="#FFFFFF", fg="#0F172A", font=("TkDefaultFont", 9, "bold")).pack(side="left", padx=(8, 4), pady=3)
        tk.Button(card, text="เลือก…", command=command, relief="flat", bg="#E2E8F0", fg="#0F172A",
                  cursor="hand2", padx=8).pack(side="right", padx=4, pady=3)
        tk.Label(card, textvariable=var, bg="#FFFFFF", fg="#475569", anchor="w").pack(side="left", fill="x", expand=True)
        return card

    options = tk.Frame(settings_parent, bg=bg)
    options.pack(fill="x", padx=8, pady=2)
    checkbox_parent = options
    clip_info_var = tk.StringVar(value="")
    if video_mode:
        aspect_var.set(slot_settings()[2])
        tk.Label(options, text="ภาพ", bg=bg).pack(side="left")
        ttk.Combobox(options, textvariable=aspect_var, values=list(SIZES), width=6, state="readonly").pack(side="left", padx=(4, 10))
        tk.Label(options, textvariable=clip_info_var, bg=bg, fg="#1E3A8A").pack(side="left", padx=(0, 14))

        def economy_changed():
            project = state.get("project")
            if project is not None:
                project["economy"] = bool(economy_var.get())
                if project["economy"]:
                    # When economy is checked, GPT decides shot durations and
                    # the clip planner chooses affordable lengths with Slow 2x.
                    project["clip_choice"] = 0
                    project["clip_choice_explicit"] = False
                    clip_choice_var.set(clip_labels["map"][0])
                apply_selected_video_model(project)
                save_project()
                refresh_table()
        video_controls = tk.Frame(settings_parent, bg=bg)
        video_controls.pack(fill="x", padx=8, pady=(0, 2))
        checkbox_parent = video_controls
        tk.Checkbutton(video_controls, text="ประหยัด (สโลว์ 2× · ตัดน้อย)", variable=economy_var,
                       command=economy_changed, bg=bg).pack(side="left", padx=(0, 14))
        def video_model_changed(_event=None):
            project = state.get("project")
            if project is not None:
                selected = next((key for key, label in VIDEO_MODEL_LABELS.items()
                                 if label == video_model_var.get()), None)
                chosen = selected or next((key for key, label in SEEDANCE_MODELS.items()
                                           if label == video_model_var.get()), "auto")
                best = state.get("_video_best_grok_price")
                chosen_price = (state.get("_video_model_prices_720p_10s") or {}).get(chosen)
                ask = getattr(messagebox, "askyesno", None)
                if best and chosen_price is not None and chosen_price > best[1] and callable(ask):
                    if not ask(
                            "โมเดลวิดีโอ",
                            f"ราคาล่าสุด 720p · 10 วินาที รุ่นที่ถูกกว่าระหว่าง Grok Lite/Grok Lower คือ "
                            f"{VIDEO_MODEL_LABELS[best[0]]} ({best[1]:g} เครดิต) แต่รุ่นที่เลือก "
                            f"{video_model_var.get()} ใช้ {chosen_price:g} เครดิต ต้องการใช้รุ่นที่แพงกว่าหรือไม่?",
                            parent=page):
                        previous = str(project.get("video_model") or "auto")
                        video_model_var.set(VIDEO_MODEL_LABELS.get(previous, SEEDANCE_MODELS.get(
                            previous, VIDEO_MODEL_LABELS["auto"])))
                        return
                project["video_model"] = chosen
                apply_selected_video_model(project)
                save_project()
                refresh_table()
            refresh_clip_info()
            try:
                update_price_line()
            except NameError:  # the controls are built after this handler
                pass

        image_provider_row = tk.Frame(settings_parent, bg=bg)
        image_provider_row.pack(fill="x", padx=8, pady=(1, 3))
        tk.Label(image_provider_row, text="สตอรี่บอร์ดผ่าน", bg=bg).pack(side="left")
        provider_menu = ttk.Combobox(
            image_provider_row, textvariable=image_provider_var, width=60, state="readonly",
            values=tuple(VIDEO_AUTO_IMAGE_PROVIDER_MENU_LABELS.values()))
        provider_menu.pack(side="left", padx=6)

        def video_image_provider_changed(_event=None):
            project = state.get("project")
            if project is None:
                return
            if state["busy"]:
                image_provider_var.set(VIDEO_AUTO_IMAGE_PROVIDER_MENU_LABELS.get(
                    project.get("storyboard_provider"), GPT_WEB_LABEL))
                return
            project["storyboard_provider"] = {v: k for k, v in VIDEO_AUTO_IMAGE_PROVIDER_MENU_LABELS.items()}.get(
                image_provider_var.get(), "gpt_web")
            save_project()

        provider_menu.bind("<<ComboboxSelected>>", video_image_provider_changed)
        model_row = tk.Frame(settings_parent, bg=bg)
        model_row.pack(fill="x", padx=8, pady=2)
        tk.Label(model_row, text="โมเดลวิดีโอ", bg=bg).pack(side="left")
        model_menu = ttk.Combobox(model_row, textvariable=video_model_var, width=29, state="readonly",
                                  values=(*VIDEO_MODEL_LABELS.values(), *SEEDANCE_MODELS.values()))
        model_menu.pack(side="left", padx=6)
        model_menu.bind("<<ComboboxSelected>>", video_model_changed)

        def clip_choice_changed(_event=None):
            project = state.get("project")
            if project is not None:
                project["clip_choice"] = next((n for n, label in clip_labels["map"].items()
                                               if label == clip_choice_var.get()), 0)
                project["clip_choice_explicit"] = bool(project["clip_choice"])
                if project["clip_choice"]:
                    # Fixed duration is a conscious alternative to auto/economy.
                    # Never silently turn off Slow 2x while the economy box
                    # continues to appear checked.
                    project["economy"] = False
                    economy_var.set(False)
                apply_selected_video_model(project)
                save_project()  # a plan made for another length is asked about when the run starts
                refresh_table()
            update_price_line()

        def video_res_changed(_event=None):
            project = state.get("project")
            if project is not None:
                project["video_resolution"] = video_res_var.get() if video_res_var.get() in VIDEO_RESOLUTIONS else "1080p"
                save_project()
            update_price_line()

        tk.Label(model_row, text="ความยาวคลิป", bg=bg).pack(side="left", padx=(10, 0))
        clip_menu = ttk.Combobox(model_row, textvariable=clip_choice_var, width=22, state="readonly",
                                 values=tuple(CLIP_CHOICE_LABELS.values()))
        clip_menu.pack(side="left", padx=6)
        clip_menu.bind("<<ComboboxSelected>>", clip_choice_changed)
        tk.Label(model_row, text="ความละเอียด (Grok Lite)", bg=bg).pack(side="left", padx=(6, 0))
        res_menu = ttk.Combobox(model_row, textvariable=video_res_var, width=7, state="readonly", values=VIDEO_RESOLUTIONS)
        res_menu.pack(side="left", padx=6)
        res_menu.bind("<<ComboboxSelected>>", video_res_changed)
        tk.Label(settings_parent, textvariable=price_line_var, bg=bg, fg="#475569", anchor="w", justify="left",
                 wraplength=1100).pack(fill="x", padx=10, pady=(0, 3))

        def remember_video_prices(data):
            if snapgen_prices is None or not data or data.get("stale"):
                state.pop("_video_best_grok_price", None)
                state.pop("_video_model_prices_720p_10s", None)
                return
            rows = data.get("rows") or []
            state["_video_best_grok_price"] = snapgen_prices.cheapest_grok_720p_10s(rows)
            state["_video_model_prices_720p_10s"] = {
                model: price for model in VIDEO_PRICE_MODELS
                if (price := snapgen_prices.cost(rows, model, "720p", 10)) is not None
            }

        def update_price_line():
            data = prices.get("data")
            if not data or snapgen_prices is None:
                return
            project = state.get("project") or {}
            model = project.get("video_model")
            model = model if model in VIDEO_PRICE_MODELS else (
                VIDEO_GROK_LITE_MODEL if not project else VIDEO_AUTO_MODEL)
            seconds = int(project.get("clip_choice") or 0) or 10
            resolution = (project.get("video_resolution") or "1080p") if model in (VIDEO_GROK_LITE_MODEL, VIDEO_GROK_LOWER_MODEL) else (
                "720p" if model in SEEDANCE_MODELS else None)
            price_line_var.set(snapgen_prices.summary(data["rows"], seconds, model, resolution,
                                                      data.get("stale", False), data.get("at", 0)))
            # The menus follow the website: lengths and resolutions it sells for this model, with today's credits.
            resolutions, durations = snapgen_prices.options(data["rows"], model)
            if durations:
                labels = {0: CLIP_CHOICE_LABELS[0]}
                for length in durations:
                    credit = snapgen_prices.cost(data["rows"], model, resolution, length)
                    labels[length] = f"{length} วินาที" + (f" · {credit:g} เครดิต" if credit is not None else "")
                clip_labels["map"] = labels
                clip_menu.configure(values=tuple(labels.values()))
                fixed = int(project.get("clip_choice") or 0)
                if fixed and fixed not in durations:
                    fixed = min(durations, key=lambda d: abs(d - fixed))
                    project["clip_choice"] = fixed
                    save_project()
                clip_choice_var.set(labels.get(fixed, labels[0]))
            res_menu.configure(values=resolutions or VIDEO_RESOLUTIONS)
            if resolutions and video_res_var.get() not in resolutions:
                video_res_var.set(resolutions[0])
                project["video_resolution"] = resolutions[0]
                save_project()

        def refresh_prices():
            def work():
                if snapgen_prices is None:
                    return
                try:
                    cache = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Tidmunz Studio" / "snapgen_data" / "video_prices.json"
                    prices["data"] = snapgen_prices.fetch(cache)
                except Exception:
                    prices["data"] = {"rows": [], "at": 0, "stale": True}

                def apply_current_prices():
                    remember_video_prices(prices["data"])
                    project = state.get("project")
                    # Price information is advisory, never silently changes the selected model.
                    update_price_line()
                    if project is not None and not state.get("busy"):
                        apply_selected_video_model(project)
                        save_project()
                        refresh_table()

                ui(apply_current_prices)
            threading.Thread(target=work, daemon=True).start()

        def apply_price_default_on_open(project):
            remember_video_prices(prices.get("data"))
            update_price_line()

        state["_video_price_default_on_open"] = apply_price_default_on_open
        refresh_prices()
    else:
        tk.Label(options, text="ภาพ", bg=bg).pack(side="left")
        ttk.Combobox(options, textvariable=aspect_var, values=list(SIZES), width=6, state="readonly").pack(side="left", padx=(4, 14))
        tk.Label(options, text="จำนวนรูปทั้งเรื่อง", bg=bg).pack(side="left")
        ttk.Combobox(options, textvariable=count_var, values=IMAGE_COUNTS, width=5, state="readonly").pack(side="left", padx=4)
        tk.Label(options, text="รูปฉาก (+ รูปตัวละครตามเรื่อง)", bg=bg).pack(side="left", padx=(0, 14))
        provider_row = tk.Frame(settings_parent, bg=bg)
        provider_row.pack(fill="x", padx=8, pady=(1, 3))
        tk.Label(provider_row, text="สร้างรูปผ่าน", bg=bg).pack(side="left")
        provider_menu = ttk.Combobox(provider_row, textvariable=image_provider_var, width=29, state="readonly",
                                     values=tuple(IMAGE_PROVIDER_LABELS.values()))
        provider_menu.pack(side="left", padx=6)

        def image_provider_changed(_event=None):
            if state.get("project") is not None:
                if state["busy"]:
                    image_provider_var.set(IMAGE_PROVIDER_LABELS.get(
                        state["project"].get("image_provider"), GPT_WEB_LABEL))
                    return
                state["project"]["image_provider"] = {v: k for k, v in IMAGE_PROVIDER_LABELS.items()}.get(
                    image_provider_var.get(), "gpt_web")
                if state["project"]["image_provider"] == "per_stage":
                    state["project"]["image_stage_providers"] = {}
                save_project()

        def qwen_2k_changed():
            if state.get("project") is not None:
                state["project"]["qwen_2k"] = bool(qwen_2k_var.get())
                save_project()

        provider_menu.bind("<<ComboboxSelected>>", image_provider_changed)
        tk.Checkbutton(provider_row, text="สร้าง 2K ในเครื่อง", variable=qwen_2k_var,
                       command=qwen_2k_changed, bg=bg).pack(side="left", padx=4)
        upscale_menu = ttk.Combobox(provider_row, textvariable=upscale_provider_var, width=23,
                                   values=tuple(UPSCALE_LABELS.values()), state="readonly")
        upscale_menu.pack(side="left", padx=4)

        def upscale_provider_changed(_event=None):
            if state.get("project") is not None:
                if state["busy"]:
                    upscale_provider_var.set(UPSCALE_LABELS.get(state["project"].get("upscale_provider"), UPSCALE_LABELS["qwen"]))
                    return
                state["project"]["upscale_provider"] = next(k for k, v in UPSCALE_LABELS.items() if v == upscale_provider_var.get())
                save_project()

        upscale_menu.bind("<<ComboboxSelected>>", upscale_provider_changed)
        tk.Button(provider_row, text="ลองรูปตัวละคร 1 รูป", command=lambda: start_pipeline(
            only="characters", character_limit=1)).pack(side="right", padx=4)
    tk.Label(options, text="สไตล์", bg=bg).pack(side="left")
    ttk.Combobox(options, textvariable=style_var, values=list(STYLES), width=9, state="readonly").pack(side="left", padx=(4, 14))
    if not video_mode:
        def film_changed():
            if state.get("project") is not None:
                state["project"]["film"] = bool(film_var.get())
                state["project"].get("done", {}).pop("video", None)  # the next video uses the new choice
                save_project()
        tk.Checkbutton(options, text="ฟิลเตอร์ฟิล์มเก่า", variable=film_var,
                       command=film_changed, bg=bg).pack(side="left", padx=(0, 14))
    tk.Checkbutton(checkbox_parent, text="ใส่ซับไตเติล", variable=subtitle_var, bg=bg).pack(side="left", padx=(0, 14))
    tk.Checkbutton(checkbox_parent, text="หยุดให้ตรวจแผนก่อนสร้างรูป", variable=review_var, bg=bg).pack(side="left")

    # ── run row ──
    run_row = tk.Frame(box, bg=bg)
    run_row.pack(fill="x", padx=8, pady=(6, 2))
    start_btn = make_styled_button(run_row, "PRIMARY", "▶ เริ่ม" if video_mode else "▶ เริ่มทำทั้งเรื่อง", command=lambda: start_pipeline())
    start_btn.pack(side="left")
    make_styled_button(run_row, "DANGER", "⏸ หยุด", command=lambda: request_stop()).pack(side="left", padx=6)
    make_styled_button(run_row, "SECONDARY", "เปิดโปรเจกต์", command=lambda: choose_saved_project()).pack(side="left", padx=6)
    if video_mode:
        make_styled_button(run_row, "SECONDARY", "🖼 เรฟตัวละคร",
                           command=lambda: show_auto_reference_gallery()).pack(side="left", padx=4)
    if video_mode:
        settings_button = tk.Button(run_row, text="ซ่อนตั้งค่า ▴", command=toggle_settings, relief="flat", padx=8)
        settings_button.pack(side="left", padx=4)
        tools_menu = tk.Menubutton(run_row, text="เครื่องมือ ▾", relief="flat", padx=8)
        menu = tk.Menu(tools_menu, tearoff=False)
        menu.add_command(label="เปิดโฟลเดอร์งาน", command=lambda: open_path(state.get("folder")))
        menu.add_command(label="เปิดโฟลเดอร์หน้าปก", command=lambda: open_path(
            Path(state["folder"]) / "หน้าปก") if state.get("folder")
            else messagebox.showinfo("หน้าปก", "เปิดโปรเจกต์ก่อน", parent=page))
        menu.add_separator()
        menu.add_command(label="เริ่มประวัติ GPT ใหม่…", command=lambda: reset_history())
        tools_menu.config(menu=menu)
        tools_menu.pack(side="left")
    else:
        make_styled_button(run_row, "SUCCESS", "▶ เปิดวิดีโอ", command=lambda: open_path((state["project"] or {}).get("last_video"))).pack(side="left")

    # Keep a useful three-line Log visible without shrinking the scenes table.
    # Expand it on demand instead of giving the status a second duplicate row.
    log_expanded = tk.BooleanVar(value=False)

    def toggle_log_view():
        expanded = not log_expanded.get()
        log_expanded.set(expanded)
        log_box.configure(height=8 if expanded else 3)
        log_toggle.config(text="▾ ย่อ Log" if expanded else "▴ ขยาย Log")

    log_toggle = tk.Button(run_row, text="▴ ขยาย Log", command=toggle_log_view,
                           relief="flat", bg="#E2E8F0", fg="#0F172A", padx=7)
    log_toggle.pack(side="left", padx=4)
    redo_var = tk.StringVar(value=next((t for k, t, _w in stages if k == "plan"), stages[2][1]))
    make_styled_button(run_row, "SECONDARY", "↺ ทำใหม่ตั้งแต่ขั้น", command=lambda: redo_from(redo_var.get())).pack(side="right")
    ttk.Combobox(run_row, textvariable=redo_var, values=[t for _k, t, _w in stages], width=14,
                 state="readonly").pack(side="right", padx=6)

    # ONE shared status/progress card: no duplicate standalone progress/status row.
    # stage_var/detail_var remain the data source for the card and mobile API.
    status_lane = tk.Frame(box, bg=bg) if video_mode else box
    if video_mode:
        status_lane.pack(fill="x", padx=8, pady=(4, 2))
    status_banner = tk.Frame(status_lane, bg="#F1F5F9", highlightthickness=1,
                             highlightbackground="#CBD5E1")
    if video_mode:
        status_banner.pack(side="left", fill="both", expand=True)
        from snapgen_auto_drop_slow import install as install_auto_slow_drop
        install_auto_slow_drop(status_lane, root)
    else:
        status_banner.pack(fill="x", padx=8, pady=(4, 2))
    status_header = tk.Frame(status_banner, bg="#F1F5F9")
    status_header.pack(fill="x", padx=10, pady=(5, 2))
    status_title_var = tk.StringVar(value="○ พร้อมทำงาน")
    status_detail_var = tk.StringVar(value="กำลังตรวจสถานะโปรเจกต์")
    status_percent_var = tk.StringVar(value="ทั้งโปรเจกต์ 0%")
    status_title_label = tk.Label(
        status_header, textvariable=status_title_var, bg="#F1F5F9", fg="#0F172A",
        font=("TkDefaultFont", 11, "bold"), anchor="w", justify="left")
    status_title_label.pack(side="left")
    status_percent_label = tk.Label(
        status_header, textvariable=status_percent_var, bg="#F1F5F9", fg="#0F172A",
        font=("TkDefaultFont", 11, "bold"), anchor="e")
    status_percent_label.pack(side="right")
    bar = ttk.Progressbar(status_banner, maximum=100)
    bar.pack(fill="x", padx=10, pady=(1, 3))
    status_detail_label = tk.Label(
        status_banner, textvariable=status_detail_var, bg="#F1F5F9", fg="#475569",
        font=("TkDefaultFont", 9), anchor="w", justify="left", wraplength=1180)
    status_detail_label.pack(fill="x", padx=10, pady=(0, 5))
    jobs_var = tk.StringVar(value="")
    jobs_label = tk.Label(status_banner, textvariable=jobs_var, bg="#F1F5F9", fg="#334155",
                          font=("TkDefaultFont", 9), anchor="w", justify="left")
    jobs_label.pack(fill="x", padx=10, pady=(0, 5))
    credit_warning_label = tk.Label(status_banner, textvariable=credit_warning_var,
                                   bg="#F1F5F9", fg="#B91C1C", anchor="w",
                                   justify="left", wraplength=1050)
    stage_row = tk.Frame(box, bg=bg)
    stage_row.pack(fill="x", padx=8, pady=(2, 4))
    stage_labels = {}
    # Ten Auto stages at 125%+ DPI do not fit on one horizontal line.
    # Keep all progress steps readable without clipping either end.
    stage_lines = [tk.Frame(stage_row, bg=bg)]
    if video_mode:
        stage_lines.append(tk.Frame(stage_row, bg=bg))
    for line in stage_lines:
        line.pack(fill="x", pady=(0, 2))
    for index, (key, title, _weight) in enumerate(stages):
        line = stage_lines[min(index // 5, len(stage_lines) - 1)] if video_mode else stage_lines[0]
        label = tk.Label(line, text=f"○ {title}", bg=bg, fg="#94A3B8")
        label.pack(side="left", padx=(0, 14))
        stage_labels[key] = label

    log_box = make_log_box(box)
    # Reserve visible room for diagnostics; reclaimed space comes from merging the status rows.
    log_box.configure(height=3)
    log_box.pack(side="bottom", fill="x", padx=8, pady=(2, 4))

    # ── scenes table ──
    table_tools = tk.Frame(box, bg=bg)
    table_tools.pack(fill="x", padx=8)
    if not video_mode:
        tk.Label(table_tools, text="ฉาก", bg=bg, fg="#334155").pack(side="left", padx=(0, 6))
    if not video_mode:
        tk.Label(table_tools, text="ส่งออก 1080p", bg=bg, fg="#64748B").pack(side="left", padx=(0, 4))
        make_styled_button(table_tools, "SUCCESS", "เฉพาะที่แก้",
                           command=lambda: render_video_selected(force=False)).pack(side="left", padx=2)
        make_styled_button(table_tools, "SECONDARY", "ทั้งหมด",
                           command=lambda: render_video_selected(force=True)).pack(side="left", padx=2)
    if video_mode:
        action_hint = tk.StringVar(value="เลือกช็อตในตารางก่อน · ชี้ปุ่มเพื่อดูหน้าที่ · การสร้างรูป/คลิปอาจใช้เครดิต")
        action_groups = (
            ("รูปภาพ", (
                ("สร้างใหม่", lambda: regenerate_selected(), "สร้างภาพช็อตที่เลือกใหม่จากพรอมต์และเรฟ ใช้เครดิตสร้างรูป"),
                ("แก้รูปเดิม", lambda: edit_current_selected(), "แก้รายละเอียดจากภาพปัจจุบัน โดยรักษาส่วนที่ไม่ได้สั่งแก้"),
                ("แก้ให้ตรงเรฟ", lambda: repair_identity_selected(), "เลือกหลายตัวละครและหลายรูปเรฟ แล้วแก้พร้อมกันในภาพเดียว"),
                ("พรอมต์ภาพ", lambda: edit_prompt(), "แก้คำสั่งสำหรับสร้างรูปเท่านั้น · บันทึกแล้วเจนรูปใหม่จะสร้างภาพใหม่"),
                ("GPT ช่วยแก้", lambda: refine_selected(), "มีรูปแล้ว: GPT ดูภาพและแก้แค่ระยะกล้อง ไม่เปลี่ยนสไตล์/ตัวละคร/เนื้อเรื่อง · รูปยังไม่ผ่าน: ซ่อมพรอมป์เดิม · ถามก่อนสร้างรูป"),
                ("นำเข้ารูป", lambda: use_scene_image(), "เลือกไฟล์รูปสำเร็จมาแทนภาพของช็อตเดียว ไม่เสียเครดิตสร้างรูป"),
            )),
            ("วิดีโอ", (
                ("สร้างคลิป", lambda: remake_clips_selected(), "สร้างวิดีโอใหม่เฉพาะช็อตที่เลือกจากภาพปัจจุบัน ใช้เครดิตวิดีโอ"),
                ("แจ้งปัญหาคลิป", lambda: fix_problem_selected(), "บอกปัญหาคลิปให้ GPT แก้คำสั่ง ไม่แก้ภาพแรก และถามก่อนสร้างคลิป"),
                ("แก้พรอมต์วิดีโอ", lambda: edit_video_prompt(), "แก้คำสั่งสำหรับสร้างคลิปเท่านั้น · บันทึกแล้วไม่สร้างรูปหรือคลิป"),
                ("ทำสโลว์", lambda: reslow_selected(), "ทำสโลว์ 2× จากคลิปที่มีอยู่ ไม่ส่งสร้างวิดีโอใหม่"),
                ("รวมวิดีโอ", lambda: start_pipeline(only="video"), "รวมคลิปที่มีอยู่กับเสียงเป็นวิดีโอ ไม่สร้างรูปหรือคลิปใหม่"),
                ("เปิดวิดีโอ", lambda: open_path((state["project"] or {}).get("last_video")), "เปิดวิดีโอที่รวมเสร็จล่าสุด"),
                ("สร้างหน้าปก", lambda: start_covers_only(), "สร้างภาพปกเปล่า 5 รูป ไม่มีข้อความ ไม่สปอยล์"),
            )),
        )
        for column, (title, buttons) in enumerate(action_groups):
            group = tk.LabelFrame(table_tools, text=title, bg=bg, fg="#334155", padx=4, pady=2)
            group.grid(row=0, column=column, sticky="nsew", padx=(0, 6))
            table_tools.grid_columnconfigure(column, weight=1, uniform="actions")
            for n, (label, command, hint) in enumerate(buttons):
                is_cover = title == "วิดีโอ" and label == "สร้างหน้าปก"
                columns = 4 if title == "วิดีโอ" else 3  # no additional row on compact screens
                button = tk.Button(group, text=label, command=command, relief="flat",
                                   bg="#DC2626" if is_cover else "#E2E8F0",
                                   fg="#FFFFFF" if is_cover else "#0F172A",
                                   activebackground="#B91C1C" if is_cover else "#CBD5E1",
                                   activeforeground="#FFFFFF" if is_cover else "#0F172A",
                                   font=("TkDefaultFont", 9, "bold") if is_cover else ("TkDefaultFont", 9),
                                   padx=3, pady=3, cursor="hand2")
                button.grid(row=n // columns, column=n % columns, sticky="ew", padx=2, pady=2)
                if is_cover:
                    def enforce_cover_red(btn=button):
                        if btn.winfo_exists():
                            btn.configure(bg="#DC2626", fg="#FFFFFF",
                                          activebackground="#B91C1C", activeforeground="#FFFFFF")
                    button._snapgen_cover_red = True
                    button.bind("<Map>", lambda e, fn=enforce_cover_red: fn(), add="+")
                    button.after(1600, enforce_cover_red)
                group.grid_columnconfigure(n % columns, weight=1, uniform="buttons")
                button.bind("<Enter>", lambda e, text=hint: action_hint.set(text))
                button.bind("<FocusIn>", lambda e, text=hint: action_hint.set(text))
        tk.Label(box, textvariable=action_hint, bg=bg, fg="#475569", anchor="w").pack(fill="x", padx=10)
    else:
        make_styled_button(table_tools, "SECONDARY", "เจนรูปใหม่", command=lambda: regenerate_selected()).pack(side="right", padx=4)
        make_styled_button(table_tools, "DANGER", "🛠 แก้รูปพัง", command=lambda: fix_problem_selected()).pack(side="right", padx=6)
        make_styled_button(table_tools, "PRIMARY", "แก้ prompt", command=lambda: refine_selected()).pack(side="right", padx=4)
        make_styled_button(table_tools, "DANGER", "รีเซ็ต GPT", command=lambda: reset_history()).pack(side="right")
    table_frame = tk.Frame(box, bg=bg)
    table_frame.pack(fill="both", expand=True, padx=8, pady=2)
    # Give the selected image a useful viewing width while the table takes the remaining space.
    preview_box = tk.Frame(table_frame, bg="#F1F5F9", width=300 if video_mode else 420)
    preview_box.pack(side="right", fill="y", padx=(8, 0))
    preview_box.pack_propagate(False)
    preview = tk.Label(preview_box, bg="#F1F5F9", text="เลือกฉากเพื่อดูรูป")
    preview.pack(fill="both", expand=True)
    columns = ("no", "time", "chars", "prompt", "status")
    from snapgen_fonts import font_family
    import tkinter.font as tkfont
    table_family = font_family()
    table_font = tkfont.Font(root=table_frame, family=table_family, size=10)
    table_style = ttk.Style(table_frame)
    table_style.configure("Auto.Treeview", font=(table_family, 10),
                          rowheight=max(28, table_font.metrics("linespace") + 8))
    table_style.configure("Auto.Treeview.Heading", font=(table_family, 10, "bold"))
    table = ttk.Treeview(table_frame, columns=columns, show="headings", height=12,
                         selectmode="extended", style="Auto.Treeview")
    table.tag_configure("bad", foreground="#DC2626")
    for key, title, width in (("no", "#", 44), ("time", "เวลา", 64),
                              ("chars", "ตัวละคร / สถานที่" if video_mode else "ตัวละคร", 160 if video_mode else 170),
                              ("prompt", "พรอมต์ภาพ", 560), ("status", "สถานะ", 140 if video_mode else 80)):
        table.heading(key, text=title)
        table.column(key, width=width, stretch=key == "prompt")
    scroll = ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
    table.configure(yscrollcommand=scroll.set)
    table.pack(side="left", fill="both", expand=True)
    scroll.pack(side="left", fill="y")

    # ── small utilities ──
    def log(message):
        message = str(message)
        # The visible banner reflects terminal errors, not mere retry attempts.
        if message.startswith("❌") and not re.search(r"ครั้งที่\s+\d+", message):
            state["last_error"] = message.removeprefix("❌").strip()
        elif message.startswith(("✓", "✅")):
            state.pop("last_error", None)
        try:
            import snapgen_error_reporter
            if message.startswith("❌"):
                snapgen_error_reporter.report_log(message, "เล่าภาพ")
        except Exception:
            pass
        root.after(0, lambda m=message: append_log(log_box, m))

    def ui(fn, *args):
        root.after(0, lambda: fn(*args))

    def export_root() -> Path:
        value = runtime.get("EXPORT_ROOT") or g.get("EXPORT_ROOT")
        return Path(str(value)) if value else Path.cwd() / "export"

    def open_path(path):
        if path and os.path.exists(str(path)):
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            messagebox.showinfo("เล่าภาพ", "ยังไม่มีไฟล์", parent=page)

    def ffmpeg_path() -> str:
        from ai_slow2x import _ffmpeg_bin, ensure_ffmpeg_tool
        found = Path(str(_ffmpeg_bin()))
        if found.is_file():
            return str(found)
        installed = Path(str(ensure_ffmpeg_tool(log) or _ffmpeg_bin()))
        if not installed.is_file():
            raise RuntimeError("ติดตั้ง FFmpeg ไม่สำเร็จ")
        return str(installed)

    def media_duration(path) -> float:
        proc = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", str(path)], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
        if not match:
            raise RuntimeError("อ่านความยาวไฟล์เสียงไม่ได้")
        h, m, s = match.groups()
        return int(h) * 3600 + int(m) * 60 + float(s)

    # ── project persistence ──
    def project_path() -> Path:
        return Path(state["folder"]) / "project.json"

    def save_project():
        with state["lock"]:
            project = state["project"]
            if project is None or not state["folder"]:
                return
            path = project_path()
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temp, path)

    def open_project(script: str):
        try:
            text = read_script(script)
        except Exception as exc:
            messagebox.showerror("เล่าภาพ", f"อ่านไฟล์บทไม่ได้: {exc}", parent=page)
            return
        folder = project_folder_for(export_root() / work_dir_name, script, text)
        folder.mkdir(parents=True, exist_ok=True)
        if video_mode:
            (folder / "หน้าปก").mkdir(exist_ok=True)
        try:
            project = json.loads((folder / "project.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            project = {"version": 2, "conversation": {}, "done": {}, "scenes": [],
                       "image_provider": "gpt_web", "qwen_2k": False}
            log("เรื่องใหม่ — จะเปิดประวัติ GPT ใหม่ของเรื่องนี้เมื่อกดเริ่ม")
        else:
            log("เปิดงานเดิมของเรื่องนี้ — ทำต่อในประวัติ GPT เดิม")
        project["script"] = script
        project["script_hash"] = script_hash(text)
        show_project(folder, project)

    def last_project_file() -> Path:
        return export_root() / work_dir_name / "_last_project.txt"

    def show_project(folder, project):
        state.pop("snapgen_credit_acceptance", None)
        for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
            state.pop(transient, None)
        state["folder"] = str(folder)
        state["project"] = project
        state.pop("last_error", None)
        state.pop("last_notice", None)
        if video_mode:
            toggle_settings(not bool(project.get("scenes")))
        if not video_mode:
            restored = relink_scene_images(project, folder)
            if restored:
                save_project()
                log("พบรูปที่ทำเสร็จแล้ว — เชื่อมฉาก " + ", ".join(map(str, restored)))
        if not video_mode:
            project.setdefault("image_provider", "gpt_web")
            project.setdefault("qwen_2k", False)
            project.setdefault("upscale_provider", "qwen")
        else:
            project.setdefault("image_provider", "gpt_web")
            project["storyboard_provider"] = normalize_video_auto_storyboard_provider(
                project.get("storyboard_provider"))
        try:
            last_project_file().write_text(str(folder), encoding="utf-8")
        except OSError:
            pass
        script_var.set(Path(project.get("script") or Path(folder).name).name)
        if project.get("audio"):
            audio_var.set(f"{Path(project['audio']).name} · {fmt_time(project.get('duration'))}")
        aspect_var.set(project.get("aspect", aspect_var.get()))
        count_var.set(str(project.get("image_count", count_var.get())))
        subtitle_var.set(bool(project.get("subtitles", subtitle_var.get())))
        if video_mode:
            economy_var.set(bool(project.get("economy", True)))
            image_provider_var.set(VIDEO_AUTO_IMAGE_PROVIDER_MENU_LABELS.get(
                project.get("storyboard_provider"), GPT_WEB_LABEL))
            if "clip_choice" not in project:
                # Never select a paid fixed duration behind the user's back.
                # A new story uses a variable-length, credit-saving plan.
                fresh = not project.get("scenes") and not project.get("done", {}).get("plan")
                project["clip_choice"] = 0
                if fresh and not project.get("video_model"):
                    project["video_model"], project["video_resolution"] = VIDEO_GROK_LITE_MODEL, "1080p"
            if migrate_legacy_economy_default(project):
                log("แก้ค่าเริ่มต้นเก่า 10 วินาทีเป็นโหมดประหยัดอัตโนมัติ "
                    "เฉพาะช็อตที่ยังไม่มีคลิป — เก็บช็อต/รูป/คลิปเดิมทั้งหมด")
            video_model = str(project.get("video_model") or "auto")
            video_model_var.set(VIDEO_MODEL_LABELS.get(video_model, SEEDANCE_MODELS.get(
                video_model, VIDEO_MODEL_LABELS["auto"])))
            clip_choice_var.set(clip_labels["map"].get(int(project.get("clip_choice") or 0), CLIP_CHOICE_LABELS[0]))
            video_res_var.set(project.get("video_resolution") or "1080p")
            apply_price_default = state.get("_video_price_default_on_open")
            if callable(apply_price_default):
                apply_price_default(project)
            apply_selected_video_model(project)
            save_project()
        else:
            image_provider_var.set(IMAGE_PROVIDER_LABELS.get(
                project.get("image_provider"), GPT_WEB_LABEL))
            qwen_2k_var.set(bool(project.get("qwen_2k", False)))
            upscale_provider_var.set(UPSCALE_LABELS.get(project.get("upscale_provider"), UPSCALE_LABELS["qwen"]))
        film_var.set(bool(project.get("film", STYLES.get(project.get("style_mode") or "ปกติ", {}).get("film", False))))
        style_var.set(project.get("style_mode") if project.get("style_mode") in STYLES else last_style())
        save_project()
        refresh_all()
        refresh_clip_info()

        refresh_snapgen_credit_warning()

    def load_saved_project(folder, quiet=False) -> bool:
        """Reopen a story's work folder (project.json) as it was, without needing the script file."""
        folder = Path(folder)
        try:
            project = json.loads((folder / "project.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            if not quiet:
                messagebox.showerror("เล่าภาพ", f"เปิดโปรเจกต์ไม่ได้ (ไม่มี project.json): {exc}", parent=page)
            return False
        if video_mode:
            (folder / "หน้าปก").mkdir(exist_ok=True)
        show_project(folder, project)
        log(f"เปิดโปรเจกต์เดิม: {folder.name} — ทำต่อ/แก้ฉากได้เลย")
        return True

    def choose_saved_project():
        if state["busy"]:
            return
        base = export_root() / work_dir_name
        base.mkdir(parents=True, exist_ok=True)
        folder = filedialog.askdirectory(parent=page, title="เลือกโฟลเดอร์โปรเจกต์ที่ทำไว้", initialdir=str(base))
        if folder:
            load_saved_project(folder)

    def choose_script(path=None):
        if state["busy"]:
            return
        path = path or filedialog.askopenfilename(parent=page, title="เลือกไฟล์บท",
                                                  filetypes=[("บท", "*.docx *.txt *.md"), ("All files", "*.*")])
        if path:
            open_project(path)
            log(f"บท: {Path(path).name} → โฟลเดอร์งาน {state['folder']}")

    def choose_audio(path=None):
        if state["busy"]:
            return
        if not state["project"]:
            messagebox.showinfo("เล่าภาพ", "เลือกไฟล์บทก่อน", parent=page)
            return
        path = path or filedialog.askopenfilename(parent=page, title="เลือกไฟล์เสียงบรรยาย",
                                                  filetypes=[("เสียง", "*.wav *.mp3 *.m4a *.aac *.flac *.ogg"), ("All files", "*.*")])
        if not path:
            return
        project = state["project"]
        if project.get("audio") and os.path.normcase(project["audio"]) != os.path.normcase(path):
            # A different narration invalidates timing-dependent stages.
            for key in ("transcribe", "plan", "storyboard", "images", "motion", "clips", "effects", "video"):
                project["done"].pop(key, None)
            project.pop("effect_selected_clips", None)
            project["scenes"] = []
            project["relink_unassigned_images"] = False
            project["images_verified"] = False
        try:
            duration = media_duration(path)
        except Exception as exc:
            messagebox.showerror("เล่าภาพ", str(exc), parent=page)
            return
        project.update({"audio": path, "duration": round(duration, 2)})
        save_project()
        audio_var.set(f"{Path(path).name} · {fmt_time(duration)}")
        if video_mode:
            refresh_clip_info()
            log(f"เสียงยาว {fmt_time(duration)} → {desired_count()} คลิป (คลิปละ {slot_settings()[1]:g} วินาที)")
        else:
            log(f"เสียงยาว {fmt_time(duration)} → {count_var.get()} รูป เปลี่ยนภาพเฉลี่ยทุก {duration / int(count_var.get()):.0f} วินาที")

    file_card(inputs, "📄 บท", script_var, choose_script)
    file_card(inputs, "🎙 เสียง", audio_var, choose_audio)

    def enable_drop(widget, handler):
        try:
            from tkinterdnd2 import DND_FILES
        except Exception:
            return

        def on_drop(event):
            paths = widget.tk.splitlist(event.data)
            if paths:
                handler(paths[0])
            return "break"
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", on_drop)
            for child in widget.winfo_children():
                child.drop_target_register(DND_FILES)
                child.dnd_bind("<<Drop>>", on_drop)
        except Exception:
            pass
    cards = inputs.winfo_children()
    enable_drop(cards[0], choose_script)
    enable_drop(cards[1], choose_audio)

    # ── display ──
    table_refresh = {"fingerprint": None, "last": 0.0}

    def refresh_table():
        scenes = (state["project"] or {}).get("scenes", [])
        # Large films can have 100+ remote/Drive assets. Rebuilding the entire
        # Treeview and checking every file on EVERY status update stalls Tk.
        # Refresh immediately on scene mutations, otherwise at most every 2 s
        # to detect an image/clip finishing without a path change.
        fingerprint = tuple((
            scene.get("start"), scene.get("image"), scene.get("clip"),
            scene.get("prompt"), scene.get("error"), scene.get("bad"),
            scene.get("clip_error"), scene.get("clip_use_until"),
            tuple(scene.get("characters") or ()), scene.get("location"),
            (scene.get("clip_review") or {}).get("verdict"),
            (scene.get("clip_review") or {}).get("reason"))
            for scene in scenes)
        now = time.monotonic()
        if (fingerprint == table_refresh["fingerprint"]
                and now - table_refresh["last"] < 2.0):
            return
        table_refresh["fingerprint"], table_refresh["last"] = fingerprint, now
        selected, focused, scroll = table.selection(), table.focus(), table.yview()
        table.delete(*table.get_children())
        for i, scene in enumerate(scenes):
            image = scene.get("image")
            status = "✓" if image and os.path.isfile(image) else "—"
            if scene.get("error"):
                status = "เจนไม่ได้: " + error_reason(scene["error"])
            if scene.get("bad"):
                status = "ต้องเจนใหม่: " + scene["bad"]
            if video_mode:
                clip = scene.get("clip")
                verdict = (scene.get("clip_review") or {}).get("verdict") if clip and os.path.isfile(clip) else None
                status = (f"รูป{status} คลิป{clip_label(scene)}"
                          + ("✓" if clip and os.path.isfile(clip) else ("✗" if scene.get("clip_error") else "—"))
                          + {"pass": " ตรวจผ่าน", "trim": f" ✂ใช้ถึง {scene.get('clip_use_until', '-')}วิ",
                             "redo": " ⚠ควรเจนใหม่"}.get(verdict, ""))
                if verdict == "redo":
                    status += ": " + str((scene.get("clip_review") or {}).get("reason") or "")[:60]
            who = ", ".join(scene.get("characters") or [])
            if video_mode:
                who = ", ".join(dict.fromkeys([*(scene.get("characters") or []),
                                               *([str(scene["location"])] if scene.get("location") else [])])) or "—"
            redo = video_mode and (scene.get("clip_review") or {}).get("verdict") == "redo"
            table.insert("", "end", iid=str(i), tags=("bad",) if scene.get("bad") or scene.get("error") or redo else (), values=(
                i + 1, fmt_time(scene.get("start")), who,
                scene.get("prompt", "").replace("\n", " "), status))
        kept = [iid for iid in selected if table.exists(iid)]
        if kept:
            table.selection_set(kept)
        if focused and table.exists(focused):
            table.focus(focused)
        if scroll:
            table.yview_moveto(scroll[0])

    def refresh_stages(active=None):
        done = (state["project"] or {}).get("done", {})
        for key, title, _w in stages:
            if done.get(key):
                stage_labels[key].config(text=f"✓ {title}", fg="#16A34A")
            elif key == active:
                stage_labels[key].config(text=f"● {title}", fg="#2563EB")
            else:
                stage_labels[key].config(text=f"○ {title}", fg="#94A3B8")

    def refresh_all():
        refresh_table()
        refresh_stages()
        if state["busy"]:
            return
        # Count persisted partial images, motion prompts and clips too.
        # Otherwise a paused 93/115-clip run misleadingly drops back to 40%.
        percent = auto_saved_percent(state.get("project"), stages)
        bar.configure(value=percent)
        if state.get("last_error"):
            stage_var.set(f"หยุดแล้ว · พบข้อผิดพลาด · ทำไปแล้ว {percent}%")
            detail_var.set(str(state["last_error"])[:280])
        elif percent == 100:
            stage_var.set("เสร็จแล้ว 100% — กด ▶ เปิดวิดีโอ")
            detail_var.set("วิดีโอพร้อมเปิดดู")
        elif percent:
            stage_var.set(f"หยุดอยู่ · ทำไปแล้ว {percent}% — กด ▶ ทำต่อ")
            detail_var.set(str(state.get("last_notice") or "ไม่มีงานกำลังรันในขณะนี้")[:280])
            start_btn.config(text="▶ ทำต่อ")
        else:
            stage_var.set("พร้อมเริ่มงาน — ยังไม่ได้รัน")
            detail_var.set(str(state.get("last_notice") or "")[:280])

    # UI-only heartbeat: one timer for all Auto operations, including GPT
    # repair, manual redraw, clip QC, 3D/reference edits and full pipeline.
    status_clock = {"was_busy": False, "began": time.monotonic(),
                    "last_change": time.monotonic(), "observed": None}

    def refresh_work_banner():
        if not status_banner.winfo_exists():
            return
        now = time.monotonic()
        running = bool(state["busy"])
        if running and not status_clock["was_busy"]:
            status_clock["began"] = now
            status_clock["last_change"] = now
            status_clock["observed"] = None
            # New work clears any error from the previous operation.
            state.pop("last_error", None)
            state.pop("last_notice", None)
        current = (stage_var.get(), detail_var.get(), state.get("detail", ""))
        if running and current != status_clock["observed"]:
            status_clock["observed"] = current
            status_clock["last_change"] = now
        status_clock["was_busy"] = running
        try:
            percent = float(bar.cget("value") or 0)
        except (tk.TclError, ValueError):
            percent = 0.0
        finished = bool((state.get("project") or {}).get("done", {}).get("video"))
        description = str(detail_var.get() or state.get("detail") or "")[:210]
        kind, title, extra, background, foreground = auto_work_status(
            running, finished, error=state.get("last_error") or "",
            detail=description, elapsed=now - status_clock["began"],
            silent_for=now - status_clock["last_change"], percent=percent)
        status_title_var.set(title)
        status_percent_var.set(f"ทั้งโปรเจกต์ {int(percent)}%")
        if running:
            # Show the action and its detail in the same card, without repeating
            # a separate progress row or overwriting state used by the mobile API.
            step = re.sub(r"\s*\.\.\.\s*\d+%\s*$", "", str(stage_var.get()).strip())
            summary = f"{step} — {description}" if step and description and step != description else (description or step)
            status_detail_var.set(summary[:280] if kind != "waiting" else extra)
        elif kind in ("error", "done"):
            status_detail_var.set(extra)
        else:
            status_detail_var.set(str(state.get("last_notice") or detail_var.get() or extra)[:280])
        status_banner.configure(bg=background, highlightbackground=foreground)
        with state["lock"]:
            rows = []
            if not running:
                state.pop("visible_jobs", None)
            for kind, title in (("images", "รูป"), ("videos", "วิดีโอ")):
                tasks = (state.get("visible_jobs") or {}).get(kind, {})
                active = [n for n, phase in tasks.items() if phase == "active"]
                queued = [n for n, phase in tasks.items() if phase == "queued"]
                waiting = state.get("redraw_queue" if kind == "images" else "clip_redo_queue") or []
                queued = list(dict.fromkeys(queued + [i + 1 for i in waiting]))
                if kind == "videos":
                    provider_progress = state.get("clip_generation_pct_by_scene") or {}
                    rows.extend(_video_job_progress_line(n, provider_progress.get(n)) for n in active)
                else:
                    rows.extend(f"{title} · ช็อต {n} · กำลังทำงาน" for n in active)
                if queued:
                    rows.append(f"{title} · รอคิว {len(queued)} งาน · ถัดไปช็อต {queued[0]}")
            pending = state.get("auto_video_postprocess_pending") or []
            for item in pending:
                future = item.get("job", {}).get("future")
                if future and not future.done():
                    rows.append(f"อัปสเกล · ช็อต {item['index'] + 1} · " +
                                ("กำลังทำงาน" if future.running() else "รอคิว"))
        jobs_var.set("\n".join(rows))
        jobs_label.configure(bg=background, wraplength=max(200, status_banner.winfo_width() - 26))
        status_header.configure(bg=background)
        status_title_label.configure(bg=background, fg=foreground)
        status_percent_label.configure(bg=background, fg=foreground)
        credit_warning_label.configure(bg=background)
        status_detail_label.configure(
            bg=background, fg=foreground,
            wraplength=max(200, status_banner.winfo_width() - 26))
        root.after(1000, refresh_work_banner)

    root.after(200, refresh_work_banner)

    def set_progress(stage_key, fraction, detail=""):
        done_weight = 0
        total = sum(w for _k, _t, w in stages)
        for key, title, weight in stages:
            if key == stage_key:
                stage_percent = int((done_weight + weight * max(0.0, min(1.0, fraction))) * 100 / total)
                # A one-shot redraw or clip repair must not make 93 saved clips
                # look like the whole story regressed from 81% back to 20%.
                percent = max(stage_percent, auto_saved_percent(state.get("project"), stages))
                ui(lambda p=percent, t=title: (bar.configure(value=p), stage_var.set(f"{t} ... {p}%")))
                break
            done_weight += weight
        state["detail"] = detail
        ui(detail_var.set, detail)

    def set_manual_progress(label, detail):
        """A one-shot GPT/manual action must not reset whole-film progress to 20%."""
        state["detail"] = detail
        percent = auto_saved_percent(state.get("project"), stages)
        ui(lambda: (bar.configure(value=percent),
                    stage_var.set(f"{label} · ทั้งโปรเจกต์ {percent}%"),
                    detail_var.set(detail)))

    def json_retry_notice(label, attempt, total, reason):
        """Show recoverable malformed GPT answers in the main Auto status."""
        check_stop()
        message = f"GPT {label}: คำตอบ JSON ไม่ถูกต้อง · กำลังลองใหม่ {attempt}/{total}"
        state["detail"] = message
        ui(detail_var.set, message)
        log(f"↻ {message} ({reason[:90]})")

    def check_stop():
        if state["stop"]:
            raise Stopped()

    # ── Bridge calls (this story's own GPT history) ──
    def queued_bridge(send, what="GPT"):
        """Take the shared GPT queue, then send — the page always says what it waits for, and ⏸ หยุด works.

        Before, a busy queue (another page holding it) or a Bridge that never answered looked like a
        frozen "วางแผนช่วง 1/6": nothing changed for up to 30 minutes and Stop waited for it too.
        The queue is released only when the request really ends, so requests never overlap.
        """
        lock = g.get("_bridge_queue_lock") or threading.Lock()
        base = state.get("detail") or ""
        started, told = time.time(), False
        while not lock.acquire(timeout=1):
            check_stop()
            waited = int(time.time() - started)
            owner = g.get("_bridge_queue_owner") or "งานหน้าอื่น (รูป AI / วิดีโอ / Prompt-Ref)"
            if waited % 5 == 0:
                ui(detail_var.set, f"{base} · รอคิว GPT: {owner} ใช้อยู่ {fmt_time(waited)} — กด ⏸ หยุด ได้")
            if waited >= 60 and not told:
                told = True
                log(f"⏳ รอคิว GPT นานแล้ว 1 นาที: {owner} ยังใช้อยู่ — รอให้เสร็จ หรือหยุดงานนั้นก่อน")
        from uuid import uuid4
        operation_id = uuid4().hex
        result, done, cancelled = {}, threading.Event(), threading.Event()

        def check_cancelled():
            if cancelled.is_set() or state["stop"]:
                raise Stopped()

        def cooldown(seconds, attempt):
            result["cooldown_until"] = time.monotonic() + seconds
            log(f"⏳ Chrome ยังอ่านแชตเดิมไม่ได้ (429) — ยังไม่ส่งพรอมต์ รอ {int(seconds)} วินาทีแล้วลองต่อ (รอบ {attempt})")

        def worker():
            thread = threading.current_thread()
            thread._tidmunz_operation_id = operation_id
            thread._tidmunz_cancelled = cancelled
            try:
                result["value"] = run_bridge_with_cooldown(send, check_cancelled, cancelled.wait, cooldown)
            except BaseException as exc:  # handed to the waiting thread
                result["error"] = exc
            finally:
                del thread._tidmunz_operation_id
                del thread._tidmunz_cancelled
                g["_bridge_queue_owner"] = None
                lock.release()
                done.set()
        g["_bridge_queue_owner"] = f"{work_dir_name} ({what})"
        threading.Thread(target=worker, daemon=True).start()
        asked, warned = time.time(), False
        while not done.wait(1):
            waited = int(time.time() - asked)
            if waited % 5 == 0:
                left = max(0, int(result.get("cooldown_until", 0) - time.monotonic()))
                if left:
                    ui(detail_var.set, f"{base} · ยังไม่ส่งพรอมต์: Chrome อ่านแชตไม่ได้ (429) รออีก {left} วินาที")
                else:
                    phase = ""
                    try:
                        import snapgen_chrome_relay
                        if snapgen_chrome_relay.RELAY.port:
                            phase = snapgen_chrome_relay.RELAY.status().get("active_phase") or ""
                    except Exception:
                        pass
                    description = {"queued": "รอส่วนขยายรับงาน — ยังไม่ส่งเข้า GPT",
                                   "received": "ส่วนขยายรับงานแล้ว",
                                   "opening": "กำลังเปิดหน้าทำงาน GPT",
                                   "sending": "กำลังใส่และส่งพรอมต์เข้า GPT",
                                   "waiting": f"ส่งแล้ว รอ {what} ตอบ"}.get(phase, f"กำลังเชื่อมต่อ {what}")
                    ui(detail_var.set, f"{base} · {description} {fmt_time(waited)}")
            if waited >= 180 and not warned:
                warned = True
                log(f"⏳ {what} ยังไม่ตอบ 3 นาที — ระบบรอคำตอบของงานเดิมและทำต่อให้อัตโนมัติ กด ⏸ หยุด ได้")
            if state["stop"]:
                cancelled.set()
                import snapgen_chrome_relay
                snapgen_chrome_relay.RELAY.cancel(operation_id)
                raise Stopped()  # the request ends in the background and frees the queue itself
        ui(detail_var.set, base)
        if "error" in result:
            raise result["error"]
        return result.get("value")

    def open_bridge(request) -> dict:
        """POST to the Bridge; an error says what the Bridge said, not just "HTTP Error 409: Conflict"."""
        try:
            stamp_bridge_operation(request)
            # The local relay enforces inactivity timeout; a live 429 cooldown may outlast 10 minutes.
            with urllib.request.urlopen(request, timeout=None) as response:
                return json.loads(response.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            limited = bridge_rate_limit(exc.code, detail)
            if limited is not None:
                raise limited from exc
            try:
                error = json.loads(detail).get("error") or {}
                if error.get("code") == "chatgpt_conversation_not_found" and not json.loads(
                        request.data.decode("utf-8")).get("metadata"):
                    # Even a brand-new chat is refused: the account's capture no longer matches ChatGPT.
                    raise RuntimeError(
                        "ChatGPT ไม่รับแชตใหม่จากบัญชีนี้ (404) — เปิด ⚙ Bridge Manager แล้วกด "
                        "🔑 ล็อกอิน ChatGPT (ช่องทางใหม่ผ่าน Codex)") from exc
                detail = error.get("message") or detail
            except (ValueError, AttributeError):
                pass
            raise RuntimeError(f"Bridge HTTP {exc.code}: {detail[:400]}") from exc

    def chat(content: str, files=None) -> str:
        project = state["project"]
        conversation = project.setdefault("conversation", {})
        body = {"model": "auto", "chatgpt_image_intercept": False, "temperature": 0.2,
                "messages": [{"role": "user", "content": content}]}
        if files:
            body["input_files"] = files
        if conversation.get("conversation_id") and conversation.get("parent_message_id"):
            body["metadata"] = {"conversation_id": conversation["conversation_id"],
                                "parent_message_id": conversation["parent_message_id"]}
            if conversation.get("account_alias"):
                body["chatgpt_account"] = conversation["account_alias"]
        request = urllib.request.Request(
            g["_chatgpt_api_base"]() + "/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer local-dev-key", "Content-Type": "application/json; charset=utf-8"},
            method="POST")
        def send():
            wait_free = g.get("_wait_bridge_free")
            if callable(wait_free):
                wait_free(log_fn=log)
            try:
                stamp_bridge_operation(request)
                with urllib.request.urlopen(request, timeout=None) as response:
                    return json.loads(response.read().decode("utf-8", errors="replace")), False
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                if "codex history moved" in detail and body.get("metadata"):
                    return {}, True
                if exc.code == 429:
                    raise bridge_rate_limit(exc.code, detail) from exc
                raise RuntimeError(f"Bridge HTTP {exc.code}: {detail[:600]}") from exc
        data, moved = queued_bridge(send)
        if moved:
            # ChatGPT now goes through Codex, which cannot open a history made on the ChatGPT
            # website: the story starts its Codex history (script and Context first), then asks again.
            log("ประวัติ GPT ของเรื่องนี้อยู่บนเว็บ ChatGPT — เริ่มประวัติใหม่ผ่าน Codex "
                "ส่งบทและ Context ให้ก่อน แผน รูป และคลิปที่ทำแล้วยังอยู่ครบ")
            project["conversation"] = {}
            project["history_seeded"] = False
            save_project()
            ensure_story_in_history()
            return chat(content)
        if data.get("error"):
            raise RuntimeError(json.dumps(data["error"], ensure_ascii=False)[:600])
        conversation_id, parent_id = g["_extract_bridge_cursor"](data)
        if conversation_id and parent_id:
            with state["lock"]:
                conversation.update({"conversation_id": str(conversation_id), "parent_message_id": str(parent_id)})
                if data.get("chatgpt_account"):
                    conversation["account_alias"] = str(data["chatgpt_account"])
            save_project()
        message = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        if isinstance(message, list):
            message = "".join(str(p.get("text") or "") if isinstance(p, dict) else str(p) for p in message)
        return str(message)

    def refresh_snapgen_credit_warning():
        project = state.get("project") or {}
        warning = project.get("snapgen_credit_warning")
        if warning:
            text = credit_warning_text(warning)
            if not credit_consent_required(project, state.get("snapgen_credit_acceptance")):
                text += "\nยอมรับค่าใช้จ่ายเฉพาะรอบทำงานนี้แล้ว"
            credit_warning_var.set(text)
            credit_warning_label.pack(fill="x", pady=(4, 0))
        else:
            credit_warning_var.set("")
            credit_warning_label.pack_forget()

    def confirm_snapgen_credit_warning():
        project = state["project"]
        if not credit_consent_required(project, state.get("snapgen_credit_acceptance")):
            return "snapgen"
        answer, event = {}, threading.Event()

        def ask():
            warning = project["snapgen_credit_warning"]
            win = tk.Toplevel(page)
            win.title("SnapGen — ยืนยันเครดิตก่อนทำต่อ")
            win.transient(root)
            win.resizable(False, False)
            tk.Label(win, text=credit_warning_text(warning), fg="#B91C1C", wraplength=600,
                     justify="left", font=("TkDefaultFont", 11, "bold")).pack(padx=24, pady=(20, 10))
            tk.Label(win, text="งาน API ที่ส่งไปแล้วอาจหักเครดิตต่อได้ กดทำต่อไม่ข้ามคำเตือนนี้\n"
                     "GPT Chrome ใช้ช่องทางเดิมของโปรแกรม", justify="left").pack(padx=24, pady=8)
            consent = tk.BooleanVar(master=win, value=False)

            def choose(provider):
                if provider == "snapgen":
                    if not consent.get():
                        return
                    state["snapgen_credit_acceptance"] = {
                        "ceiling": warning.get("used_credit") or 0,
                        "allow_unknown": warning.get("used_credit") is None or bool(warning.get("unverified")),
                    }
                answer["provider"] = provider
                refresh_snapgen_credit_warning()
                win.destroy()

            cost = warning.get("used_credit")
            consent_text = ("ฉันอ่านแล้ว และยอมรับให้ API ทำต่อในรอบนี้ทั้งที่ยังยืนยันราคาต่อรูปไม่ได้"
                            if cost is None or warning.get("unverified") else
                            f"ฉันอ่านแล้ว และยอมรับราคา {cost:g} เครดิตต่อรูป สำหรับรอบนี้")
            api = tk.Button(win, text="ยอมรับและใช้ SnapGen API ต่อ", state="disabled", width=42,
                            command=lambda: choose("snapgen"))
            tk.Checkbutton(win, text=consent_text, variable=consent,
                           command=lambda: api.config(state="normal" if consent.get() else "disabled")).pack(padx=24, pady=8)
            api.pack(padx=24, pady=5)
            tk.Button(win, text="เปลี่ยนเป็น GPT Chrome", width=42,
                      command=lambda: choose("gpt_web")).pack(padx=24, pady=5)
            tk.Button(win, text="หยุดไว้ก่อน", command=win.destroy).pack(pady=(8, 16))
            win.bind("<Destroy>", lambda e: event.set() if e.widget == win else None)
            win.grab_set()

        root.after(0, ask)
        event.wait()
        if not answer.get("provider"):
            raise Stopped()
        return answer["provider"]

    def image_provider_for(stage="images"):
        # YouTube covers are always generated by GPT using the project\u0027s own reference pictures.
        if video_mode and stage == "covers":
            return "gpt_web"
        project = state["project"]
        if video_mode:
            if stage == "storyboard":
                provider = project.get("storyboard_provider", "gpt_web")
                return provider if provider in VIDEO_AUTO_IMAGE_PROVIDER_LABELS else "gpt_web"
            if stage != "images":
                return "gpt_web"
        labels = VIDEO_AUTO_SCENE_PROVIDER_LABELS if video_mode else IMAGE_PROVIDER_LABELS
        supported = tuple(key for key in labels if key != "per_stage")
        provider = "per_stage" if video_mode else project.get("image_provider", "gpt_web")
        if provider != "per_stage":
            return provider if provider in supported else "gpt_web"
        choices = project.setdefault("image_stage_providers", {})
        if choices.get(stage) in supported:
            if video_mode and choices[stage] == "snapgen" and credit_consent_required(
                    project, state.get("snapgen_credit_acceptance")):
                choices[stage] = confirm_snapgen_credit_warning()
                save_project()
            return choices[stage]
        answer, event = {}, threading.Event()
        title = {"characters": "รูปตัวละคร", "storyboard": "สตอรี่ชีต", "images": "รูปฉาก"}.get(stage, "รูปฉาก")

        def ask():
            win = tk.Toplevel(page)
            win.title(f"เลือกผู้สร้างรูป — {title}")
            win.transient(root)
            win.resizable(False, False)
            tk.Label(win, text=f"ขั้น {title} จะสร้างรูปผ่านอะไร?", font=("TkDefaultFont", 12, "bold")).pack(padx=24, pady=(18, 8))
            note = ("ใช้กับฉากที่เหลือในรอบนี้ กดทำต่อครั้งใหม่จะถามอีกครั้ง\n"
                    "SnapGen ใช้ API Key เดิม · ส่งพร้อมกันสูงสุด 5 งาน · ใช้เครดิตตามรุ่น"
                    if video_mode else "ใช้กับทุกรูปในขั้นนี้ ถามอีกครั้งเมื่อเปลี่ยนหัวข้อ")
            tk.Label(win, text=note).pack(padx=24, pady=(0, 12))

            def choose(value):
                answer["provider"] = value
                win.destroy()

            for value, label in labels.items():
                if value == "per_stage":
                    continue
                tk.Button(win, text=label, width=50 if video_mode else 38,
                          command=lambda v=value: choose(v)).pack(padx=24, pady=5)
            tk.Button(win, text="หยุดไว้ก่อน", command=win.destroy).pack(pady=(8, 16))
            win.bind("<Destroy>", lambda e: event.set() if e.widget == win else None)
            win.grab_set()

        root.after(0, ask)
        event.wait()
        if not answer.get("provider"):
            raise Stopped()
        if video_mode and answer["provider"] == "snapgen":
            answer["provider"] = confirm_snapgen_credit_warning()
        choices[stage] = answer["provider"]
        save_project()
        log(f"{title}: เลือก {labels[answer['provider']]}")
        return answer["provider"]

    def ask_image_limit_fallback(stage, error):
        """Offer an explicitly confirmed API after a GPT image limit or known pre-send failure."""
        limited = getattr(error, "image_generation", False)
        not_delivered = isinstance(error, ImageProviderError) and gpt_image_prompt_not_delivered(error)
        if not video_mode or not (limited or not_delivered) or stage not in ("storyboard", "images"):
            return False
        project = state["project"]
        if stage == "storyboard":
            if project.get("storyboard_provider", "gpt_web") != "gpt_web":
                return False
        else:
            if image_provider_for("images") != "gpt_web":
                return False
        api_provider = "snapgen"
        api_label = SNAPGEN_LABEL
        api_ready = bool(_snapgen_api_key_value(g, runtime))

        answer, event = {}, threading.Event()

        def ask():
            win = tk.Toplevel(page)
            win.title("เปลี่ยนผู้สร้างรูป")
            win.transient(root)
            win.resizable(False, False)
            title_text = ("ChatGPT Web ติดลิมิตสร้างรูป" if limited else
                          "ChatGPT Web ยังไม่ได้ส่ง prompt เข้าแชต")
            tk.Label(win, text=title_text,
                     font=("TkDefaultFont", 12, "bold"), fg="#B91C1C").pack(padx=24, pady=(18, 8))
            tk.Label(win, text=("งานที่ทำเสร็จแล้วจะเก็บไว้ ถ้าเลือก API จะทำต่อเฉพาะรูปที่ยังขาด\n"
                                "ระบบจะแสดงคำยืนยันราคา/เครดิตก่อนส่งงานไป API\n\n"
                                + str(error)[:500]), wraplength=600, justify="left").pack(padx=24, pady=8)

            def choose(value):
                answer["provider"] = value
                win.destroy()

            api_text = f"เปลี่ยนเป็น API: {api_label}" if api_ready else f"API ยังใช้ไม่ได้ — ตั้งค่าก่อน: {api_label}"
            tk.Button(win, text=api_text, width=66, state="normal" if api_ready else "disabled",
                      command=lambda: choose("api")).pack(padx=24, pady=5)
            tk.Button(win, text="ใช้ ChatGPT Web ต่อ (หยุดรอจนลิมิตรีเซ็ต)", width=66,
                      command=lambda: choose("web")).pack(padx=24, pady=5)
            win.bind("<Destroy>", lambda e: event.set() if e.widget == win else None)
            win.protocol("WM_DELETE_WINDOW", lambda: choose("web"))
            win.grab_set()

        root.after(0, ask)
        event.wait()
        if answer.get("provider") != "api":
            return False

        if stage == "storyboard":
            previous = project.get("storyboard_provider", "gpt_web")
            project["storyboard_provider"] = api_provider
            save_project()
            ui(lambda: image_provider_var.set(VIDEO_AUTO_IMAGE_PROVIDER_MENU_LABELS[api_provider]))
            if confirm_snapgen_credit_warning() != "snapgen":
                project["storyboard_provider"] = previous
                save_project()
                ui(lambda: image_provider_var.set(VIDEO_AUTO_IMAGE_PROVIDER_MENU_LABELS.get(previous, GPT_WEB_LABEL)))
                raise Stopped()
        else:
            if confirm_snapgen_credit_warning() != "snapgen":
                raise Stopped()
            project.setdefault("image_stage_providers", {})["images"] = api_provider
            save_project()

        log(f"ChatGPT ติดลิมิต — เปลี่ยนขั้น {stage} ไปใช้ {api_label}; ทำเฉพาะรูปที่ยังขาด")
        return True

    def generate_via_snapgen(prompt, refs, out_dir, name, aspect, api_context=None):
        if video_mode and credit_consent_required(state["project"], state.get("snapgen_credit_acceptance")):
            raise ImageProviderError(credit_warning_text(state["project"]["snapgen_credit_warning"]))
        api_key = (str(api_context.get("api_key") or "").strip() if api_context is not None else
                   _snapgen_api_key_value(g, runtime))
        fetch = None if api_context is not None else (runtime.get("fetch_available_credit") or g.get("fetch_available_credit"))

        def balance():
            try:
                return float(str(fetch()).replace(",", "")) if callable(fetch) else None
            except Exception:
                return None

        before = balance()
        log(f"{name}: SnapGen API · GPT Image 2.5 Lower · แนบไฟล์ {len(refs)} รูป"
            + (f" · เครดิตก่อน {before:g}" if before is not None else ""))
        def on_credit(record):
            with state["lock"]:
                warning = record_image_billing(state["project"], name, record)
                save_project()
            if record["used_credit"] is not None:
                log(f"{name}: เครดิตงานนี้จาก History {record['task_id'] or '-'} = {record['used_credit']:g}")
            if warning:
                ui(refresh_snapgen_credit_warning)

        def confirm_resubmit(job_name):
            # Parallel jobs share one explicit decision for this worker run.
            with state.setdefault("snapgen_resume_lock", threading.Lock()):
                if "snapgen_resubmit_confirmed" in state:
                    if state["snapgen_resubmit_confirmed"]:
                        return True
                    raise Stopped()
                accepted = ask_on_ui("SnapGen — ตรวจ History ก่อนส่งซ้ำ",
                    f"งาน {job_name} เคยส่งแล้ว แต่ไม่ได้เลขงานกลับมา\n"
                    "งานอาจสร้างสำเร็จและหักเครดิตไปแล้ว ตรวจ SnapGen History ก่อน\n"
                    "ถ้ามีรูปแล้ว ให้หยุดและนำรูปนั้นมาใช้ หรือกดทำต่อแล้วเลือก GPT Chrome\n\n"
                    "คุณตรวจ History แล้ว และยอมรับให้ส่งงานที่สถานะไม่ชัดเจนในรอบนี้ใหม่ใช่ไหม?\n"
                    "การส่งใหม่อาจหักเครดิตซ้ำ กดไม่ใช่เพื่อหยุด")
                state["snapgen_resubmit_confirmed"] = accepted
                if not accepted:
                    raise Stopped()
                return True

        try:
            # Migrate timeouts saved by versions predating request receipts.
            old_error = next((str(scene.get("error") or "")
                              for i, scene in enumerate(state["project"].get("scenes") or [])
                              if name == f"scene_{i + 1:03d}"), "")
            if "SnapGen" in old_error and "HTTP 524" in old_error and not any(
                    Path(out_dir).glob(f".{name}_snapgen_*.json")):
                confirm_resubmit(name)
            image = snapgen_image(prompt, refs, str(out_dir), name, aspect, api_key,
                                  confirm_resubmit=confirm_resubmit,
                                  **({"on_credit": on_credit} if video_mode else {}))
        except Stopped:
            raise
        except Exception as exc:
            # A timed-out request may already be processing; do not auto-submit another paid job.
            detail = str(exc)
            retry_hint = (" — ตรวจ History ก่อนยืนยันส่งซ้ำ"
                          if "HTTP 502" in detail or "HTTP 503" in detail else " — ตรวจ History ก่อนลองใหม่")
            raise ImageProviderError(f"SnapGen API: {detail}{retry_hint}") from exc
        if api_context is not None:
            return image  # Overlapping balance deltas cannot measure one image's charge.
        after = balance()
        measured = before - after if before is not None and after is not None else None
        state["project"]["last_snapgen_image_credit"] = {"name": name, "before": before,
                                                           "after": after, "deducted": measured}
        save_project()
        if measured is not None and measured > 0:
            log(f"{name}: เครดิตหักจริง {measured:g} ({before:g} → {after:g})")
        else:
            log(f"{name}: ได้รูปแล้ว แต่ยังยืนยันเครดิตที่หักไม่ได้ — ดูยอดใน SnapGen History")
        return image

    def make_image(prompt, refs, out_dir, name, aspect, board=None, identity=False, api_context=None,
                   grid_template=False, identity_repair=None, fresh_chat=False, parallel_images=False, exact_identity_refs=False):
        imgmod = runtime.get("_imgmod") or g.get("_imgmod")
        project = state["project"]
        provider = "snapgen" if api_context is not None else image_provider_for(state.get("active_image_stage", "images"))
        if imgmod is None and provider not in ("snapgen", "qwen"):
            raise RuntimeError("ระบบสร้างรูปยังไม่พร้อม")
        targets = identity_repair_targets(identity_repair)
        mandatory = identity_repair_refs(identity_repair)
        if targets and any(not t["references"] for t in targets):
            raise ImageProviderError("ตัวละครที่เลือกยังไม่มีเรฟ — หยุดก่อนใช้เครดิต")
        if mandatory:
            available = {Path(p).resolve() for p in refs if Path(p).is_file()}
            if any(Path(p).resolve() not in available for p in mandatory):
                raise ImageProviderError("ยังไม่ได้แนบเรฟที่เลือกสำหรับแก้ตัวละคร — หยุดก่อนใช้เครดิต")
            capacity = (16 if provider in ("snapgen", "qwen") else 6) - bool(board)
            if len(mandatory) > capacity:
                raise ImageProviderError(f"เลือกเรฟเกินจำนวนที่ผู้สร้างรูปรับได้ ({capacity} รูปเมื่อรวมรูปฉาก)")
            refs = mandatory + [p for p in refs if Path(p).resolve() not in
                                {Path(r).resolve() for r in mandatory}]
        if exact_identity_refs:
            if board or not mandatory or list(map(lambda p: Path(p).resolve(), refs)) != list(map(lambda p: Path(p).resolve(), mandatory)):
                raise ImageProviderError("Identity repair requires exactly the selected references, without the previous shot")
            if len({file_digest(p) for p in refs}) != len(refs):
                raise ImageProviderError("Duplicate identity reference files")
        identity_refs = list(refs)
        if board:
            # Image 1 = this shot's storyboard panel (layout to follow), then identity references.
            refs = [board, *refs] if provider in ("snapgen", "qwen") else [board, *refs][:6]
        face_ref_limit = 16 if provider in ("snapgen", "qwen") else 6
        for target in targets:
            face_reference = target.get("face_reference")
            if not exact_identity_refs and face_reference and Path(face_reference).is_file() and len(refs) < face_ref_limit:
                refs.append(face_reference)
        if provider == "snapgen" and len(refs) > 16:
            raise ImageProviderError("ฉากนี้มีไฟล์เรฟเกิน 16 รูปที่ API รองรับ — หยุดก่อนส่งเพื่อไม่ให้เรฟตัวละครตกหล่น")
        if provider == "qwen" and len(refs) > 16:
            raise ImageProviderError("Qwen รับเรฟได้สูงสุด 16 รูป — หยุดเพื่อไม่ให้เรฟตกหล่น")
        encoded = [base64.b64encode(Path(p).read_bytes()).decode("ascii") for p in refs if Path(p).is_file()]
        if exact_identity_refs and len(encoded) != len(mandatory):
            raise ImageProviderError("Selected identity reference count changed before dispatch")
        if exact_identity_refs:
            log(f"{name}: exact identity attachments = {len(encoded)}")
        if board:
            prompt += (
                "\n\nImage 1 is the STORYBOARD PANEL of this shot: follow its composition, camera angle, framing, "
                "character positions, action and each character's condition (wounds, blood, wet, transformed) exactly, "
                + ("but redraw it as a full-resolution photorealistic live-action film frame with real detail. "
                   if video_mode else "but redraw it as a full-resolution finished picture in the style stated above. ")
                +
                "No panel borders, no shot numbers, no text."
                + ("\nOther attached images are ONLY each character's identity (face, body, outfit):\n"
                   + "\n".join(f"Image {i}: {Path(p).stem}" for i, p in enumerate(refs[1:], 2)) if len(refs) > 1 else ""))
        elif grid_template:
            prompt += (
                "\n\nImage 1 is the blank 3x3 storyboard grid template. Preserve its exact outer frame, "
                "aspect ratio, straight dividers and nine equal cells; fill the cells only. Do not crop, rotate, "
                "tilt, move or redraw the grid."
                + ("\nImages 2 onward are character and location identity references only:\n"
                   + "\n".join(f"Image {i}: {Path(p).stem}" for i, p in enumerate(refs[1:], 2))
                   if len(refs) > 1 else "")
            )
        elif refs and identity:
            # A character's other form (e.g. their ghost): a reference picture of the same person.
            prompt += ("\n\nThe attached image is the SAME PERSON in normal form: keep the exact face, facial "
                       "structure, body, height and hair; change only what the prompt says this form changes.")
        elif refs and video_mode and fresh_chat:
            prompt += (
                "\n\nATTACHED REFERENCES are matched by their file names to the characters or locations named in the prompt. "
                "Use character references for that character's face, body, outfit and identifying details; "
                "use location references only for that place's environment. They do not control composition. "
                "Follow the prompt for this new shot's framing, action and atmosphere; do not copy a reference pose, "
                "plain background, framing or layout. Never output a reference sheet or a person on a plain backdrop.\n"
                + "\n".join(f"Image {i}: {Path(p).stem}" for i, p in enumerate(refs, 1))
            )
        elif refs:
            prompt += (
                "\n\nATTACHED REFERENCES are ONLY for each character's identity (face, body, outfit):\n"
                + "\n".join(f"Image {i}: {Path(p).stem}" for i, p in enumerate(refs, 1))
                + "\nDraw a completely NEW scene picture as described above, with its own setting, background, "
                "lighting, camera angle and action. Do NOT copy the references' standing pose, plain gray background, "
                "framing or layout, and never output a character reference sheet or a person on a plain backdrop.")
        for target in targets:
            master = Path(target["references"][0]).resolve()
            face_reference = target.get("face_reference")
            number = next((i for i, p in enumerate(refs, 1) if Path(p).resolve() == master), None)
            if number is None or not master.is_file():
                raise ImageProviderError("ยังไม่ได้แนบเรฟที่เลือกสำหรับแก้ตัวละคร — หยุดก่อนใช้เครดิต")
            face_number = next((i for i, p in enumerate(refs, 1)
                                if face_reference and Path(p).resolve() == Path(face_reference).resolve()), None)
            additional = [i for i, p in enumerate(refs, 1) if
                          Path(p).resolve() in {Path(r).resolve() for r in target["references"][1:]}]
            if len(additional) != len(target["references"]) - 1:
                raise ImageProviderError("เรฟที่เลือกแนบไม่ครบ — หยุดก่อนใช้เครดิต")
            prompt += (
                f"\n\nIDENTITY CORRECTION — highest priority for {target['character']}: "
                f"Image {number} is the selected MASTER identity reference. Match its exact face, facial structure, "
                "skin tone, hair/hairline, body proportions and outfit. Correct these features even when they differ "
                "from the old scene or storyboard; do NOT preserve the incorrect identity in those images. "
                + ("The GPT-written prompt describes the analyzed framing, placement, action and setting; no old scene or storyboard image is attached. "
                   if fresh_chat else "The old scene/storyboard controls camera, placement, action and setting ONLY. ")
                + ("Additional identity views for this SAME character: " + ", ".join(f"Image {i}" for i in additional)
                   + ". Never swap identities. " if additional else "")
                + "Preserve people not selected for correction "
                "and unrelated details. Do not copy the master's background or neutral standing pose. "
                "When assumed visual descriptions in the old prompt/Context conflict with the master, the master wins. "
                "Keep story-required injuries/transformations only when explicitly specified for this scene.\n"
                + (f"Image {face_number} is a close crop made directly from the selected master; use it to match the exact face, eyes, nose, mouth, skin detail and hairline. It is the SAME character, not a second reference. Use the full master for body, hair shape and outfit.\n" if face_number else "")
                +
                f"Context for this character from THIS project:\n{json.dumps(target['context'], ensure_ascii=False)}\n"
                f"User's specific correction: {target.get('notes') or 'แก้ตัวละครให้ตรงกับรูปเรฟที่เลือก'}")
        import hashlib
        old = {hashlib.md5(Path(s["image"]).read_bytes()).hexdigest()
               for s in project.get("scenes") or [] if s.get("image") and os.path.isfile(s["image"])}
        if not video_mode:
            old.update(project.get("rejected_hashes") or [])
        old.update(hashlib.md5(Path(p).read_bytes()).hexdigest() for p in refs if Path(p).is_file())
        protected_images = {Path(p).resolve() for p in [*refs, *(s.get("image") for s in project.get("scenes") or [])] if p}
        # Pictures go into short chats of IMAGES_PER_CHAT, not the story chat: it grows ~2 MB per picture
        # and, once it held a few dozen, every new picture there took 3-8 minutes (the page and GPT re-read
        # it all). A short chat still lets GPT see the previous few shots; faces stay consistent through
        # the attached references and the look written into the prompt.
        chat_state = project.setdefault("image_chat", {}) if provider == "gpt_web" and not fresh_chat else {}
        if int(chat_state.get("count") or 0) >= IMAGES_PER_CHAT:
            chat_state.clear()

        def generate_base(temporary=False):
            if provider == "qwen":
                log(f"{name}: Qwen 2.1 ในเครื่อง · แนบไฟล์ {len(refs)} รูป · ไม่ใช้เครดิต SnapGen")
                try:
                    return qwen_generate_image(prompt, refs, str(out_dir), name, aspect,
                                               high_res=bool(project.get("qwen_2k")))
                except Exception as exc:
                    raise ImageProviderError(f"Qwen สร้างรูปไม่สำเร็จ: {exc}") from exc
            if provider == "snapgen":
                signature = hashlib.sha256((prompt + "\n" + aspect).encode("utf-8") + b"".join(
                    hashlib.sha256(Path(p).read_bytes()).digest() for p in refs if Path(p).is_file())).hexdigest()
                cached = (project.get("image_bases") or {}).get(name) or {}
                if cached.get("signature") == signature and Path(cached.get("file") or "").is_file():
                    log(f"{name}: ใช้ภาพฐาน API ที่เก็บไว้ — ไม่ส่งคำขอสร้างรูปซ้ำ")
                    return cached["file"]
                image = generate_via_snapgen(prompt, refs, out_dir, name, aspect, api_context=api_context)
                with state["lock"]:
                    project.setdefault("image_bases", {})[name] = {"signature": signature, "file": image}
                    save_project()
                return image
            image = imgmod.generate_image(
                prompt, output_dir=str(out_dir), name_hint=name, is_edit=bool(encoded),
                ref_images=encoded or None, aspect_ratio=aspect, save_sidecar=False,
                conversation_state=chat_state, conversation_save_fn=None if parallel_images else save_project,
                temporary_chat=bool(temporary or fresh_chat),
                **({"parallel_images": True} if parallel_images else {}),
            )
            chat_state["count"] = int(chat_state.get("count") or 0) + 1
            if not parallel_images:
                save_project()
            return image

        def maybe_qwen(image):
            if provider == "qwen":
                return image  # Native output already uses the requested size.
            if not video_mode and project.get("qwen_2k"):
                if project.get("upscale_provider") in UPSCALE_MODELS:
                    try:
                        return local_ai_upscale_2k(image, aspect, str(out_dir), name,
                                                   UPSCALE_MODELS[project["upscale_provider"]])
                    except Exception as exc:
                        raise ImageProviderError(f"AI Upscale 2K ไม่สำเร็จ: {exc} — ภาพ API เก็บอยู่ที่ {image}") from exc
                if len(identity_refs) > 2:
                    log(f"{name}: Qwen 2.1 แนบเรฟตัวละครแยกไฟล์ครบ {len(identity_refs)} รูป")
                try:
                    return qwen_image_to_image_2k(image, identity_refs, prompt, aspect, str(out_dir), name)
                except Exception as exc:
                    if provider == "snapgen":
                        raise ImageProviderError(f"Qwen 2K ไม่สำเร็จ: {exc} — ภาพ API เก็บอยู่ที่ {image}") from exc
                    raise
            return image

        if video_mode and name.startswith("scene_"):
            for previous in Path(out_dir).glob(f"{name}.*"):
                if previous.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                    archive_scene_image(previous)
        out = maybe_qwen(generate_base())
        if hashlib.md5(Path(out).read_bytes()).hexdigest() in old:
            if provider in ("snapgen", "qwen"):
                labels = VIDEO_AUTO_IMAGE_PROVIDER_LABELS if video_mode else IMAGE_PROVIDER_LABELS
                raise ImageProviderError(f"{labels.get(provider, provider)} ส่งภาพซ้ำ — เก็บภาพไว้แล้ว ตรวจผลก่อนสั่งสร้างใหม่")
            if parallel_images:
                raise ImageProviderError("GPT ส่งภาพซ้ำ — เก็บไฟล์ไว้ ตรวจผลก่อนสร้างใหม่")
            # An old picture came back (GPT drew nothing new): ask once more in another fresh chat.
            log(f"{name}: ได้รูปเก่าซ้ำกลับมา — สร้างใหม่ในแชตใหม่")
            if Path(out).resolve() not in protected_images:
                Path(out).unlink(missing_ok=True)
            out = maybe_qwen(generate_base(temporary=True))
            if hashlib.md5(Path(out).read_bytes()).hexdigest() in old:
                if Path(out).resolve() not in protected_images:
                    Path(out).unlink(missing_ok=True)
                raise RuntimeError("GPT ส่งรูปเก่าซ้ำกลับมา ไม่ได้สร้างรูปใหม่")
        target = Path(out_dir) / f"{name}{Path(out).suffix or '.png'}"
        for old in Path(out_dir).glob(f"{name}.*"):
            if old.resolve() != Path(out).resolve():
                old.unlink(missing_ok=True)
        if Path(out).resolve() != target.resolve():
            shutil.move(str(out), str(target))
        if provider == "snapgen":
            with state["lock"]:
                project.get("image_bases", {}).pop(name, None)
                save_project()
        return str(target)

    def error_cause(exc) -> str:
        """The part of a Bridge error that says what really went wrong (it sits after 'Raw error:')."""
        text = str(exc)
        if "Raw error:" in text:
            return text.split("Raw error:", 1)[1].strip().rstrip('"}').strip()
        return text

    def with_retries(label, action, attempts=3):
        last = None
        for attempt in range(1, attempts + 1):
            check_stop()
            try:
                return action()
            except (Stopped, RateLimited, ImageProviderError):
                raise
            except Exception as exc:
                last = exc
                text = str(exc).lower()
                if "image rate limit" in text or "ratelimitexception" in text or "ถึงลิมิต" in str(exc):
                    # ChatGPT quota is used up: retrying only wastes time.
                    friendly = runtime.get("_snapgen_friendly_bridge_error") or g.get("_snapgen_friendly_bridge_error")
                    message = friendly(str(exc)) if callable(friendly) else str(exc)
                    limited = RateLimited(message)
                    limited.image_generation = label.startswith(("รูปตัวละคร ", "สตอรี่ชีต ", "ฉาก "))
                    raise limited from exc
                if "401" in str(exc) and ("ChatGPT" in str(exc) or "Provider status" in str(exc)):
                    # The account this story's history lives on has to log in again; retrying cannot help.
                    alias = ((state["project"] or {}).get("conversation") or {}).get("account_alias") or "บัญชีที่ใช้อยู่"
                    raise RuntimeError(
                        f"บัญชี ChatGPT ({alias}) ใช้ไม่ได้ (401 ต้องล็อกอินใหม่) — "
                        "กด Use บัญชีที่ใช้ได้ใน Bridge แล้วกด ▶ ทำต่อ เรื่องจะย้ายไปบัญชีนั้นเอง "
                        "(หรือล็อกอินบัญชีนี้ใหม่ถ้าอยากใช้ประวัติเดิม)") from exc
                log(f"❌ {label} ครั้งที่ {attempt}: {error_cause(exc)[:240]}")
                if is_prompt_too_long_error(exc) or "file_upload_unavailable" in text:
                    raise  # Replaying the same oversized payload cannot make it fit.
                if "GPT said:" in str(exc) or "safety policy" in text:
                    # GPT refused this prompt: asking the same thing again only burns time.
                    raise
                if any(marker in text for marker in ("no assistant text came back", "no message reached the chat",
                                                     "chatgpt page did not answer")):
                    raise  # Replaying an unanswered Web request does not repair the provider.
                if gpt_relay_timed_out(exc):
                    raise  # The sent request may still finish in GPT; never duplicate it.
                if "conversation_not_found" in text or ("conversation" in text and ("not found" in text or "404" in text)):
                    # The chat is gone from the account Chrome is logged into (chats deleted, or another
                    # account). Nothing is lost: the story and Context live in files, so a new chat in the
                    # current account gets them again and the work goes on (once per run).
                    if state.get("history_renewed"):
                        raise HistoryLost(
                            "ประวัติ GPT ของเรื่องนี้หายไป และเริ่มประวัติใหม่แล้วก็ยังใช้ไม่ได้ — "
                            "ดูว่า ChatGPT ใน 🌐 ChatGPT ล็อกอินอยู่ แล้วกดเริ่มอีกครั้ง") from exc
                    state["history_renewed"] = True
                    project = state["project"]
                    project["conversation"] = {}
                    project["image_chat"] = {}
                    project["history_seeded"] = False
                    save_project()
                    log("ประวัติ GPT เดิมของเรื่องนี้ไม่มีในบัญชีที่ล็อกอินอยู่ (ถูกลบหรือเปลี่ยนบัญชี) — "
                        "เริ่มประวัติใหม่ในบัญชีนี้ ส่งบทและ Context ให้ก่อน แผน รูป และคลิปที่ทำแล้วยังอยู่ครบ")
                    ensure_story_in_history()
                    continue
                time.sleep(3 * attempt)
        raise RuntimeError(f"{label} ไม่สำเร็จ: {last}")

    def active_bridge_account() -> str:
        """There is no account switch any more: ChatGPT is whatever account the program's Chrome is signed in to.
        (This used to read CHATGPT_ACCOUNT from the old Bridge's .env, and a leftover file made every story
        look 'moved to another account' and start a new history.)"""
        return ""

    def follow_active_account():
        """Pressing Use on another account moves this story there: a ChatGPT chat lives in one account only,
        so the story starts a new history in the chosen account (script and Context are sent first;
        plan, pictures and clips are kept)."""
        project = state["project"]
        conversation = project.get("conversation") or {}
        bound = str(conversation.get("account_alias") or "").strip()
        active = active_bridge_account()
        if bound and active and bound.casefold() != active.casefold():
            project["conversation"] = {}
            project["history_seeded"] = False
            log(f"ใช้ {active} ตามที่กด Use (เดิมเรื่องนี้อยู่ใน {bound}) — เริ่มประวัติ GPT ของเรื่องใหม่ในบัญชีนี้ "
                "ส่งบทและ Context ให้ก่อน แผน รูป และคลิปที่ทำแล้วยังอยู่ครบ")

    def ensure_story_in_history():
        """Make sure this story's GPT history has the script and Context.

        A Context reused from the team file was built elsewhere, so the first
        request of this history would otherwise know nothing about the story.
        """
        project = state["project"]
        if project.get("history_seeded"):
            return
        part = story_script()
        full = ""
        if project.get("full_script"):
            try:
                full = read_script(project["full_script"])
            except Exception as exc:
                log(f"อ่านบทเต็มไม่ได้ ({exc}) — ส่งเฉพาะช่วงที่ทำ")
        signature, document = story_history_seed_document(project.get("context") or {}, full, part)
        _, messages = story_history_seed_messages(project.get("context") or {}, full, part)
        progress = project.get("history_seed_progress") or {}
        progress_mode = progress.get("mode") or "chunks"
        expected_total = 1 if progress_mode == "file" else len(messages)
        if (progress.get("signature") != signature
                or int(progress.get("total") or 0) != expected_total):
            # Never append a changed story to a half-seeded conversation.
            if progress or (project.get("conversation") or {}).get("conversation_id"):
                project["conversation"] = {}
            progress = {"signature": signature, "mode": "file", "next": 0, "total": 1}
            project["history_seed_progress"] = progress
            save_project()
        if progress.get("mode") == "file":
            conversation = project.get("conversation") or {}
            if conversation.get("conversation_id") and conversation.get("parent_message_id"):
                # chat() saves its cursor before returning. This is the restart window after
                # ChatGPT accepted the file but before this function could mark seeding complete.
                project["history_seeded"] = True
                project.pop("history_seed_progress", None)
                save_project()
                return
            set_progress("plan", 0.0, "แนบไฟล์บทและ Context เข้า GPT ...")
            attachment = {"filename": "story_context.txt", "mime_type": "text/plain; charset=utf-8",
                          "file_data": base64.b64encode(document.encode("utf-8")).decode("ascii")}
            try:
                with_retries("แนบไฟล์บทและ Context",
                             lambda: chat("อ่านไฟล์บทและ Context ที่แนบให้ครบ เก็บไว้ใช้กับงานนี้ แล้วตอบ STORY_READY เท่านั้น",
                                          files=[attachment]))
            except Exception as exc:
                if "file_upload_unavailable" not in str(exc).lower():
                    raise
                log("GPT Web แนบไฟล์ไม่ได้ — ใช้การแบ่งข้อความสั้นเป็นทางสำรอง")
                project["conversation"] = {}
                progress = {"signature": signature, "mode": "chunks", "next": 0,
                            "total": len(messages)}
                project["history_seed_progress"] = progress
                save_project()
            else:
                project["history_seeded"] = True
                project.pop("history_seed_progress", None)
                save_project()
                return
        next_part = max(0, min(int(progress.get("next") or 0), len(messages)))
        log(f"ส่งบทและ Context เข้า GPT แบบแบ่ง {len(messages)} ส่วน เริ่มที่ส่วน {next_part + 1}")
        for index in range(next_part, len(messages)):
            number = index + 1
            set_progress("plan", index / len(messages),
                         f"ส่งบทและ Context เข้าประวัติ GPT ส่วน {number}/{len(messages)} ...")
            with_retries(f"ส่งบทเข้าประวัติส่วน {number}/{len(messages)}",
                         lambda text=messages[index]: chat(text))
            progress["next"] = number
            project["history_seed_progress"] = progress
            save_project()
        project["history_seeded"] = True
        project.pop("history_seed_progress", None)
        save_project()

    def team_context_file():
        """The shared Context sidecar this story uses (next to the attachments, or found by story name)."""
        project = state["project"]
        if video_mode:
            selected = current_team_context()
            return Path(selected["path"]) if selected else None
        if project.get("context_file") and os.path.isfile(project["context_file"]):
            return Path(project["context_file"])
        import snapgen_shared_context
        folder = attachment_folder()
        for place in ([Path(folder), Path(folder).parent] if folder else []):
            for path in sorted(place.glob("*" + snapgen_shared_context.SUFFIX)):
                return path
        found = snapgen_shared_context.find(project["script"])
        return Path(found["path"]) if found and found.get("path") else None

    def story_time_note() -> str:
        """Lock this part's time of day to the team's timeline (made once from the whole story)."""
        import snapgen_story_timeline as timeline_mod
        project = state["project"]
        path = team_context_file()
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path else {}
        except (OSError, ValueError):
            data = {}
        shared = data.get("context") if isinstance(data.get("context"), dict) else data
        full = ""
        if project.get("full_script"):
            try:
                full = read_script(project["full_script"])
            except Exception:
                full = ""
        full = full or story_script()
        timeline = (shared or {}).get("timeline") or (project.get("context") or {}).get("timeline") or []
        if not timeline:
            log("Context ของทีมยังไม่มีเส้นเวลา (กลางวัน/กลางคืนของแต่ละช่วง) — ให้ GPT อ่านทั้งเรื่องแล้วเขียนครั้งเดียว")
            timeline_reply = with_retries("เส้นเวลาเรื่อง", lambda: parse_json_reply(gpt_text(timeline_mod.request(full))))
            timeline = timeline_mod.parse(timeline_reply)
            if timeline and path:
                try:
                    if timeline_mod.add_to_sidecar(path, timeline):
                        log(f"บันทึกเส้นเวลาลง Context ของทีมแล้ว ({len(timeline)} ช่วง): {path.name}")
                    else:  # another PC wrote one first: everyone uses that one
                        data = json.loads(path.read_text(encoding="utf-8"))
                        timeline = (data.get("context") or data).get("timeline") or timeline
                except OSError as exc:
                    log(f"เขียนเส้นเวลาลง Context ของทีมไม่ได้ ({exc}) — ใช้ในงานนี้อย่างเดียว")
        if not timeline:
            return ""
        project.setdefault("context", {})["timeline"] = timeline
        rows = timeline_mod.sections_for(timeline, full, story_script())
        if rows:
            log("เวลาในเรื่องของท่อนนี้: " + " → ".join(r["time"] for r in rows))
        return timeline_mod.note(rows)

    # ── stages ──
    def stage_monitor_chat(*, wake=False):
        """Bind one actual ChatGPT chat and both real apps BEFORE script analysis.

        Uses the existing Chrome relay worker queue, never an extra watcher.
        Chat creation is idempotent by project key and all ambiguous first
        messages are held for reconciliation rather than submitted twice.
        """
        import hashlib
        import socket
        from urllib.parse import quote
        from urllib.request import Request, urlopen
        project = state["project"]
        if not video_mode:
            return
        story = Path(state["folder"]).name
        host = socket.gethostname().upper()
        prior = project.get("monitor_chat") or {}
        project_key, existing_url, moved = monitor_resume_binding(state["folder"], host, prior)
        # Read the existing pair file: the relay may run in another module
        # instance/process, so RELAY.port in a fresh import can be zero.
        from snapgen_chrome_relay import data_dir as chrome_data_dir
        try:
            relay_link = json.loads((chrome_data_dir() / "chrome_relay.json").read_text(encoding="utf-8"))
            relay_port = int(relay_link["port"])
            relay_token = str(relay_link["token"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("Chrome Extension ยังไม่เชื่อมต่อ กรุณาเปิด Chrome ของ Tidmunz Studio") from exc
        if not 1000 <= relay_port <= 65535 or len(relay_token) < 12:
            raise RuntimeError("Chrome relay pairing ไม่ถูกต้อง หยุดก่อนส่งแชต")
        job = {
            "type": "monitor_bootstrap",
            "story": story, "host": host, "project_key": project_key,
            "existing_url": existing_url,
            "wake": bool(wake),
        }
        request = Request(
            "http://127.0.0.1:" + str(relay_port) + "/job?token=" +
                quote(relay_token, safe=""),
            data=json.dumps(job, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        log("กำลังสร้าง/ตรวจแชตติดตามประจำเรื่อง และเลือกแอปจริง 2 ตัวใน Chrome")
        try:
            with urlopen(request, timeout=150) as response:
                outcome = json.load(response)
        except (OSError, ValueError) as exc:
            raise RuntimeError(
                "สถานะแชตติดตามยังยืนยันไม่ได้ ห้ามเปิดแชตใหม่ซ้ำ ให้ตรวจ Chrome/History ก่อน") from exc
        if not outcome.get("ok") or not outcome.get("url") or not outcome.get("cid"):
            raise RuntimeError("ยังสร้าง/ผูกแชตติดตามจริงไม่ได้: " +
                               str(outcome.get("error") or "ไม่ทราบสาเหตุ")[:180])
        if int(outcome.get("real_apps") or 0) != 2:
            raise RuntimeError("ไม่พบแอปจริงครบสองตัวในแชตติดตาม ห้ามเริ่มวิเคราะห์บท")
        if moved or (prior.get("cid") and prior["cid"] != outcome["cid"]):
            project.setdefault("previous_monitor_chats", []).append(dict(prior))
        project["monitor_chat"] = {
            "url": outcome["url"], "cid": outcome["cid"],
            "story": story, "host": host, "project_key": project_key,
        }
        project.setdefault("done", {})["monitor"] = True
        save_project()
        set_progress("monitor", 1.0, "แชตติดตามประจำเรื่องพร้อม · ผูกแอปจริงสองตัวแล้ว")

    def stage_auto_analysis():
        """Validate the selected original story before the shared Prompt-Ref workflow."""
        project = state["project"]
        source = Path(str(project.get("script") or ""))
        audio = Path(str(project.get("audio") or ""))
        if not source.is_file() or not audio.is_file():
            raise RuntimeError("ออโต้ต้องมีไฟล์บทและเสียงของเรื่องนี้ก่อน")
        text = read_script(source)
        if not _squash(text):
            raise RuntimeError("ไฟล์บทที่เลือกไม่มีเนื้อหา")
        if project.get("script_hash") and project["script_hash"] != script_hash(text):
            raise RuntimeError("บทเปลี่ยนหลังเปิดโปรเจกต์ — ไม่ใช้ Context ของบทเก่า")
        set_progress("analysis", 1.0, f"ตรวจบทเต็มและเสียงแล้ว: {source.name}")

    def ensure_auto_prompt_ref_context():
        """Use the REAL Prompt-Ref story/Context builder without navigating to that page.

        Only a same-story shared Context may be reused. The Prompt-Ref Bridge
        lock serializes all GPT history changes; never mix the previous story.
        """
        project = state["project"]
        source = Path(str(project["script"])).resolve()
        from snapgen_shared_context import matches_story
        story_reader = g.get("_read_story_upload")
        story = story_reader(str(source)) if callable(story_reader) else read_script(source)
        if not str(story or "").strip():
            raise RuntimeError("อ่านบทต้นฉบับไม่ได้")
        shared = current_team_context()
        if shared and not matches_story(shared, story):
            # DOCX whitespace can differ: current_team_context already proved
            # exact source identity using its own DOCX-aware validation.
            if not context_matches_script(shared, str(source), read_script(source)):
                shared = None
        required = ("_save_prompt_ref_source_file", "_prompt_ref_history_ready",
                    "_reset_prompt_ref_conversation", "_ingest_prompt_ref_story",
                    "_build_prompt_ref_context_in_history", "_write_context_master",
                    "_attach_loaded_context_to_history")
        missing = [key for key in required if not callable(g.get(key))]
        if missing:
            raise RuntimeError("Prompt-Ref ยังไม่พร้อมใช้งานจาก Auto: " + ", ".join(missing))
        lock = g.get("_bridge_queue_lock")
        if lock is None:
            raise RuntimeError("ไม่พบคิว GPT เดียวกับหน้า Prompt-Ref")
        base = Path(g["BASE"])
        while not lock.acquire(timeout=1):
            check_stop()
            ui(detail_var.set, "รอคิว GPT ของ Prompt-Ref ที่กำลังทำงานอยู่ ...")
        try:
            check_stop()
            g["_save_prompt_ref_source_file"](str(source))
            (base / "prompt_ref_source.txt").write_text(str(story).strip() + "\n", encoding="utf-8")
            if shared:
                set_progress("context", 0.35, "พบ Context ของบทนี้แล้ว — ผูกกับประวัติ Prompt-Ref")
                master = g["_write_context_master"](data=shared["context"], invent=False)
                if not g.get("_prompt_ref_context_history_ready", lambda *_: False)(story):
                    g["_attach_loaded_context_to_history"](master)
            else:
                set_progress("context", 0.15, "ส่งบททั้งเรื่องเข้า Prompt-Ref และวิเคราะห์ Context ...")
                if not g["_prompt_ref_history_ready"](story):
                    g["_reset_prompt_ref_conversation"]()
                    g["_ingest_prompt_ref_story"](story, str(source))
                set_progress("context", 0.55, "Prompt-Ref กำลังสร้าง Context ตัวละครและสถานที่ ...")
                raw = g["_build_prompt_ref_context_in_history"]()
                master = g["_write_context_master"](data=raw, invent=False)
            (base / "prompt_ref_context.json").write_text(
                json.dumps(master, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        finally:
            lock.release()
        checked = current_team_context()
        if not checked:
            raise RuntimeError("Prompt-Ref สร้าง Context แล้วแต่ยังไม่มีไฟล์ Context ที่ยืนยันว่าตรงกับบท — ยังไม่สร้างรูป")
        set_progress("context", 0.95, "ตรวจสอบ Context ของเรื่องนี้ผ่านแล้ว")
        return checked

    def stage_context():
        project, folder = state["project"], Path(state["folder"])
        shared = None
        try:
            import snapgen_shared_context
            # "ทำใหม่ตั้งแต่วิเคราะห์บท" asks GPT again in เล่าภาพ; ออโต้ always takes Prompt-Ref's Context.
            if video_mode:
                shared = current_team_context()
            elif not project.pop("force_new_context", False):
                shared = snapgen_shared_context.find(project["script"])
        except Exception:
            pass
        if video_mode:
            # A single Auto Start owns the complete Prompt-Ref preparation.
            # This creates a missing same-story Context, or binds the validated
            # existing one, before any reference/image/video credit is used.
            shared = ensure_auto_prompt_ref_context()
        if shared:
            context = shared["context"]
            log("ใช้ Context ของเรื่องนี้จากหน้า Prompt-Ref — ไม่วิเคราะห์บทใหม่")
            if shared.get("path"):
                project["context_file"] = str(shared["path"])  # the team's file: the timeline is kept there
            if video_mode:
                # The whole story sits next to the Context (the file it was built from).
                source = str(shared.get("source_name") or "")
                full = Path(str(shared.get("path") or "")).with_name(source) if source else None
                if full and full.is_file():
                    project["full_script"] = str(full)
                    log(f"บทเต็มทั้งเรื่อง: {full.name}")
        else:
            # Same two-step method as Prompt-Ref: facts with evidence first,
            # then the full SnapGen Context built only from those facts.
            script = story_script()
            set_progress("context", 0.2, "GPT กำลังอ่านบทและหาหลักฐานตัวละคร ...")
            readings = []
            if not video_mode:
                # เล่าภาพ: three heads — two independent readers in chats of their own, then a judge in this
                # story's history settles the facts against the script (one reading alone still misses things).
                for n, label in enumerate(("A", "B")):
                    set_progress("context", 0.1 + 0.1 * n, f"ด่าน {label}: ผู้วิเคราะห์อิสระอ่านบท (แชตแยก) ...")
                    try:
                        reading = parse_json_reply(gpt_text(analysis_request(script)))
                        if isinstance(reading, dict) and isinstance(reading.get("characters"), list):
                            readings.append((label, reading))
                    except Exception as exc:
                        log(f"ด่าน {label} ใช้ไม่ได้ ({str(exc)[:120]}) — ทำต่อด้วยด่านที่เหลือ")
            if readings:
                set_progress("context", 0.3, "ด่าน 3: ผู้ตัดสินเทียบคำตอบกับบท ...")
                analysis = with_retries("ตัดสินผลวิเคราะห์บท",
                                        lambda: parse_json_reply(chat(judge_request(script, readings))))
                for item in analysis.get("disagreements") or []:
                    if isinstance(item, dict) and item.get("topic"):
                        log(f"ผู้วิเคราะห์เห็นต่างเรื่อง {item.get('topic')} → เลือก: {str(item.get('decision'))[:80]}")
            else:
                analysis = with_retries("วิเคราะห์บท", lambda: parse_json_reply(chat(analysis_request(script))))
            project["history_seeded"] = True  # the full script is now in this story's history
            if not isinstance(analysis.get("characters"), list) or not analysis["characters"]:
                raise RuntimeError("GPT วิเคราะห์บทไม่ครบ: ไม่มีรายชื่อตัวละคร")
            (folder / "story_analysis.json").write_text(json.dumps(analysis, ensure_ascii=False, indent=2), encoding="utf-8")
            set_progress("context", 0.6, "GPT กำลังสร้าง Context ตัวละครและสถานที่ ...")
            context = with_retries("สร้าง Context", lambda: parse_json_reply(chat(context_from_analysis_request(analysis))))
            if not isinstance(context.get("characters"), list) or not context["characters"]:
                raise RuntimeError("GPT คืน Context ไม่ครบ")
            if not video_mode:  # ออโต้ takes faces, hair and outfits from the attached reference pictures
                set_progress("context", 0.8, "สไตลิสต์ออกแบบหน้าตา ทรงผม และชุดตัวละคร ...")
                try:
                    import snapgen_distinct_looks
                    style = STYLES.get(project.get("style_mode") or "ปกติ", STYLES["ปกติ"])["prompt"]
                    changed = snapgen_distinct_looks.merge(
                        context, parse_json_reply(chat(snapgen_distinct_looks.request(
                            context, "ภาพถ่ายสมจริงแบบภาพยนตร์" + (f" — {style}" if style else "")))))
                    log(f"สไตลิสต์ออกแบบตัวละครแล้ว — ปรับหน้าตา/ทรงผม/ชุดให้ต่างกันชัด {changed} ตัว")
                except Exception as exc:
                    log(f"ตรวจหน้าตาตัวละครไม่ได้ ({str(exc)[:120]}) — ใช้ Context ตามเดิม")
            try:
                from snapgen_context_tools import normalize_context_master
                extras = {c.get("name"): c for c in context["characters"] if isinstance(c, dict)}
                context = normalize_context_master(folder, context)
                for character in context.get("characters", []):  # keep page-only flags
                    source = extras.get(character.get("name")) or {}
                    for key in ("importance", "is_group"):
                        if key in source:
                            character[key] = source[key]
            except Exception as exc:
                log(f"จัดรูปแบบ Context ไม่ได้ ใช้ตามที่ GPT ตอบ: {exc}")
            try:
                import snapgen_shared_context
                # Never replace a team Context (pictures may already use its names).
                if snapgen_shared_context.find(project["script"]) is None:
                    snapgen_shared_context.save(project["script"], context, script)
                    log("บันทึก Context ไว้ข้างไฟล์บทแล้ว — หน้า Prompt-Ref และคนในทีมใช้ต่อได้")
            except Exception:
                pass
        if video_mode and shared:
            # Establish the exact script/context identity before any Ref work.
            # Ref folder is assigned only after the sheets are verified.
            bind_auto_context(project, shared, read_script(project["script"]), None)
        (folder / "context.json").write_text(json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8")
        project["context"] = context
        labels = []
        for c in context.get("characters", []):
            if c.get("name"):
                tag = "กลุ่ม" if is_group_character(c) else {"main": "หลัก", "supporting": "รอง", "minor": "ประกอบ"}.get(c.get("importance"), "")
                labels.append(f"{c['name']}" + (f" ({tag})" if tag else ""))
        log(f"✓ ตัวละคร {len(labels)}: {', '.join(labels)}")
        research_ghosts()

    def research_ghosts():
        """Ghost stories: learn how each Thai ghost looks before any picture is drawn."""
        project = state["project"]
        if "ghosts" in project:
            return
        script = story_script()
        if not (GHOST_HINT.search(script) or project.get("style_mode") == "เรื่องผี"):
            project["ghosts"] = []
            return
        set_progress("context", 0.9, "GPT กำลังค้นข้อมูลผีในเรื่องก่อนสร้างรูป ...")
        try:
            reply = with_retries("ค้นข้อมูลผี", lambda: parse_json_reply(chat(ghost_research_request(script))))
            ghosts = [g_ for g_ in reply.get("ghosts") or [] if isinstance(g_, dict) and g_.get("name") and g_.get("look")]
        except (Stopped, HistoryLost, RateLimited, ImageProviderError):
            raise
        except Exception as exc:
            log(f"ค้นข้อมูลผีไม่สำเร็จ ใช้ข้อมูลผีไทยในโปรแกรมแทน: {exc}")
            ghosts = []
        try:  # GPT may still write gore words; the image model refuses those
            from snapgen_page_story_face import soften_injury_text
            for g_ in ghosts:
                g_["look"] = soften_injury_text(g_["look"]).replace("ไส้", "สายโปร่งแสงเรืองแสง").replace("อวัยวะ", "สายโปร่งแสง")
        except Exception:
            pass
        project["ghosts"] = ghosts
        known = [name for name, _look in find_ghosts(script)]
        names = sorted({g_["name"] for g_ in ghosts} | set(known))
        log("✓ ผีในเรื่อง: " + (", ".join(names) if names else "ไม่พบ"))
        save_project()

    def audio_stamp(path) -> str:
        """Size and time of the narration file: a re-cut file with the same name gets a new stamp."""
        try:
            info = os.stat(str(path))
            return f"{info.st_size}:{int(info.st_mtime)}"
        except OSError:
            return ""

    def audio_changed() -> bool:
        """The narration file was replaced (e.g. cut again) after this project transcribed it."""
        project = state["project"]
        if not project.get("done", {}).get("transcribe") or not project.get("audio"):
            return False
        stamp = audio_stamp(project["audio"])
        if project.get("audio_stamp"):
            return bool(stamp) and stamp != project["audio_stamp"]
        transcript = Path(state["folder"]) / "transcript.json"
        try:  # projects from before the stamp: a transcript older than the audio file is stale
            return os.path.getmtime(str(project["audio"])) > transcript.stat().st_mtime
        except OSError:
            return False

    def show_auto_reference_gallery():
        """Auto's own reference viewer; Ref-page gallery is for manual Ref work."""
        from PIL import Image, ImageTk
        folder = Path(state.get("folder") or "") / "refs"
        win = tk.Toplevel(page)
        win.title("Auto — ภาพเรฟของโปรเจกต์นี้")
        win.geometry("760x560")
        win.transient(root)
        top = tk.Frame(win)
        top.pack(fill="x", padx=12, pady=8)
        tk.Label(top, text="ภาพเรฟของเรื่องนี้", font=("TkDefaultFont", 12, "bold")).pack(side="left")
        tk.Button(top, text="เปิดโฟลเดอร์", command=lambda: open_path(folder)).pack(side="right")
        canvas = tk.Canvas(win, highlightthickness=0)
        scrollbar = ttk.Scrollbar(win, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        frame = tk.Frame(canvas)
        item = canvas.create_window((0, 0), window=frame, anchor="nw")
        frame.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(item, width=e.width))
        win._auto_ref_images = []
        files = ([p for p in sorted(folder.iterdir()) if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")]
                 if folder.is_dir() else [])
        if not files:
            tk.Label(frame, text="ยังไม่มีภาพเรฟของโปรเจกต์นี้ — ระบบ Auto จะสร้างไว้ที่โฟลเดอร์ refs").pack(padx=20, pady=30)
            return
        for n, path in enumerate(files):
            panel = tk.Frame(frame, padx=8, pady=8, relief="groove", bd=1)
            panel.grid(row=n // 4, column=n % 4, padx=6, pady=6, sticky="n")
            try:
                with Image.open(path) as opened:
                    picture = opened.convert("RGB")
                    picture.thumbnail((155, 155))
                photo = ImageTk.PhotoImage(picture, master=win)
                win._auto_ref_images.append(photo)
                tk.Label(panel, image=photo).pack()
            except (OSError, ValueError):
                tk.Label(panel, text="ไม่สามารถเปิดรูป").pack()
            tk.Label(panel, text=path.stem[:24], wraplength=165).pack()

    # Auto refs are owned by this story, never by the independent Ref-page history.
    g["auto_ref_project_folder"] = lambda: (
        str(Path(state["folder"]) / "refs") if video_mode and state.get("folder") else None)

    def stage_auto_ref_characters():
        """Make all missing same-story Ref sheets with the existing Ref engine.

        The Ref page already owns image generation, per-item success receipts,
        and resuming missing names. Auto waits for each batch before moving on,
        then selects the resulting folder on the Image AI page.
        """
        project = state["project"]
        context = project.get("context") or {}
        characters = list(dict.fromkeys(
            str(c.get("name") or "").strip() for c in (context.get("characters") or [])
            if isinstance(c, dict) and str(c.get("name") or "").strip()))
        locations = list(dict.fromkeys(
            str(c.get("name") or "").strip() for c in (context.get("locations") or [])
            if isinstance(c, dict) and str(c.get("name") or "").strip()))
        if not characters and not locations:
            raise RuntimeError("Prompt-Ref Context ไม่มีตัวละครหรือสถานที่สำหรับสร้าง Ref")
        run_refs = g.get("_run_ref_jobs")
        ref_folder = g.get("ref_folder_for_auto")
        if not callable(run_refs) or not callable(ref_folder):
            raise RuntimeError("หน้า Ref ยังไม่พร้อมให้ Auto เรียกใช้งาน")
        folder = Path(ref_folder())
        if (g.get("ref_job_running") or [False])[0] or (g.get("auto_ref_running") or [False])[0]:
            raise RuntimeError("Ref กำลังสร้างรูปอีกงานหนึ่งอยู่ — ไม่เริ่มงานซ้อน")
        total = len(characters) + len(locations)
        completed = 0

        def run_batch(names, kind):
            nonlocal completed
            if not names:
                return
            finished, started = threading.Event(), threading.Event()
            result = {"error": None}

            def on_item(name, index, count, output):
                fraction = (completed + index) / max(1, total)
                label = "ตัวละคร" if kind == "character" else "สถานที่"
                set_progress("ref_characters", fraction, f"สร้างเรฟ{label} {index}/{count}: {name}")

            def on_complete(error):
                result["error"] = error
                finished.set()

            def launch():
                try:
                    run_refs(names, auto=True, entity_kind=kind,
                             automatic_provider="gpt_web", on_item=on_item,
                             on_complete=on_complete)
                except Exception as exc:
                    on_complete(exc)
                finally:
                    started.set()

            ui(launch)
            while not started.wait(0.5):
                check_stop()
            while not finished.wait(0.5):
                if state["stop"]:
                    stop = g.get("stop_auto_ref")
                    if callable(stop):
                        ui(stop)
                    raise Stopped()
            if result["error"] is not None:
                raise RuntimeError(f"สร้างเรฟ {kind} ไม่สำเร็จ: {result['error']}")
            completed += len(names)

        # Make character identities first, then the environments they inhabit.
        run_batch(characters, "character")
        run_batch(locations, "location")
        ledger = folder / "_ref_done.json"
        try:
            payload = json.loads(ledger.read_text(encoding="utf-8"))
            items = payload["items"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("ตรวจผลรูปอ้างอิงไม่ได้: ไม่พบทะเบียน Ref ของเรื่องนี้") from exc
        missing = [name for kind, names in (("character", characters), ("location", locations))
                   for name in names
                   if not Path(str(items.get(f"{kind}:{name}") or "")).is_file()]
        if missing:
            raise RuntimeError("ยังมีเรฟที่ไม่เสร็จ: " + ", ".join(missing[:10]))
        if not folder.is_dir():
            raise RuntimeError("ไม่พบโฟลเดอร์ Ref หลังสร้างรูป")
        select_folder = runtime.get("set_image_ref_folder")
        if not callable(select_folder):
            raise RuntimeError("หน้าสร้างรูป AI ยังไม่พร้อมเลือกโฟลเดอร์ Ref")
        selected, event = {}, threading.Event()

        def bind_folder():
            try:
                selected["count"] = select_folder(str(folder))
            except Exception as exc:
                selected["error"] = exc
            finally:
                event.set()

        ui(bind_folder)
        while not event.wait(0.5):
            check_stop()
        if selected.get("error") is not None or not selected.get("count"):
            raise RuntimeError("เลือกโฟลเดอร์เรฟในหน้าสร้างรูป AI ไม่สำเร็จ: "
                               + str(selected.get("error") or "ไม่พบรูป"))
        project["reference_folder"] = str(folder)
        # Re-read the same-story shared Context with Image AI's real Ref folder
        # so subsequent storyboard/image stages cannot pick another story's refs.
        sync_auto_context()
        save_project()
        log(f"✓ สร้างเรฟแล้ว {len(characters)} ตัวละคร · {len(locations)} สถานที่ "
            f"· ผูกโฟลเดอร์รูป AI: {folder}")
        set_progress("ref_characters", 1.0, "สร้างเรฟครบและเลือกโฟลเดอร์ภาพอ้างอิงแล้ว")

    def stage_transcribe():
        project, folder = state["project"], Path(state["folder"])
        # The same narration may already be transcribed by the other page
        # (เล่าภาพ / Slot 2 ออโต้): reuse it instead of running Whisper again.
        same_audio = os.path.normcase(os.path.abspath(project["audio"]))
        for other in (export_root() / "เล่าภาพ", export_root() / "วิดีโอออโต้"):
            for candidate in other.glob("*/project.json") if other.is_dir() else []:
                if candidate.parent == folder:
                    continue
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                transcript = candidate.parent / "transcript.json"
                if video_mode and transcript.is_file() and '"words"' not in transcript.read_text(encoding="utf-8")[:20000]:
                    continue  # older transcript without word times: dialogue cuts need them
                if (data.get("done", {}).get("transcribe") and transcript.is_file()
                        and os.path.normcase(os.path.abspath(str(data.get("audio") or ""))) == same_audio
                        and data.get("audio_stamp") == audio_stamp(project["audio"])):  # same name, same cut
                    shutil.copy2(transcript, folder / "transcript.json")
                    log(f"ใช้ข้อความถอดเสียงที่ทำไว้แล้วจาก {candidate.parent.parent.name}/{candidate.parent.name}")
                    return
        project["audio_stamp"] = audio_stamp(project["audio"])
        set_progress("transcribe", 0.02, "กำลังเปิด Whisper ...")
        names = [c.get("name") for c in (project.get("context") or {}).get("characters", []) if c.get("name")]
        segments, duration, backend = [], float(project.get("duration") or 1), ""
        # Whisper runs in its own low-priority process: the GPU does the model,
        # but audio decoding/features use the CPU and must not freeze the PC.
        for item in transcribe_in_background(project["audio"], ("ชื่อในเรื่อง: " + ", ".join(names)) if names else "",
                                             should_stop=lambda: state["stop"], words=video_mode):
            if "log" in item:
                log(item["log"])
                continue
            if "backend" in item:
                backend = item["backend"]
                continue
            text = item["text"].strip().replace("ํา", "ำ")  # ํา → ำ
            if text:
                segments.append({"start": round(item["start"], 2), "end": round(item["end"], 2), "text": text})
                if item.get("words"):  # Slot 2 ออโต้ only: word times place dialogue cuts
                    segments[-1]["words"] = item["words"]
            set_progress("transcribe", item["end"] / duration, f"ฟังเสียง {fmt_time(item['end'])} / {fmt_time(duration)} ({backend})")
        check_stop()
        if not segments:
            raise RuntimeError("Whisper ไม่ได้ยินเสียงพูดในไฟล์")
        # A whole story chosen as the script: take only the part this narration covers.
        project.pop("part_text", None)
        whole = story_script()
        part = cut_part_from_full(whole, " ".join(s["text"] for s in segments))
        if part:
            project["full_script"] = project.get("full_script") or project["script"]
            project["part_text"] = part
            (Path(state["folder"]) / "บท_ท่อนนี้.txt").write_text(part, encoding="utf-8")
            save_project()
            log(f"บทที่เลือกเป็นบทเต็ม — ตัดเฉพาะท่อนที่ตรงกับเสียงให้แล้ว ({len(part)} ตัวอักษร จาก {len(whole)}) "
                "ดูได้ที่ บท_ท่อนนี้.txt")
        segments = drop_duplicate_segments(segments)
        try:
            corrected = correct_with_script(segments, story_script())
            changed = sum(1 for a, b in zip(segments, corrected) if a["text"] != b["text"])
            log(f"แก้คำที่ฟังผิดตามบท {changed} ประโยค")
            segments = corrected
        except Exception as exc:
            log(f"แก้คำตามบทไม่ได้ ใช้ข้อความจากเสียงแทน: {exc}")
        if video_mode:  # dialogue cuts need every spoken line present
            try:
                segments = recover_missing_speech(segments, story_script(),
                                                  speech_runs(project["audio"], ffmpeg_path()), log)
            except Exception as exc:
                log(f"กู้เสียงพูดที่ถูกข้ามไม่ได้: {exc}")
        (folder / "transcript.json").write_text(json.dumps(segments, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"✓ ถอดเสียงได้ {len(segments)} ประโยค")

    def character_refs():
        refs_dir = Path(state["folder"]) / "refs"
        refs_dir.mkdir(exist_ok=True)
        found = {}
        ledger = {}
        try:
            ledger = json.loads((refs_dir / "_ref_done.json").read_text(encoding="utf-8")).get("items") or {}
        except (OSError, ValueError, AttributeError):
            pass
        for character in (state["project"].get("context") or {}).get("characters", []):
            name = str(character.get("name") or "").strip()
            known = Path(str(ledger.get("character:" + name) or ""))
            if name and known.is_file() and known.parent.resolve() == refs_dir.resolve():
                found[name] = str(known)
                continue
            for ext in (".png", ".jpg", ".jpeg", ".webp"):
                path = refs_dir / f"{safe_name(name)}{ext}"
                if name and path.is_file():
                    found[name] = str(path)
                    break
        return found

    def style_text():
        context = state["project"].get("context") or {}
        rules = context.get("visual_rules") or {}
        era = (context.get("story") or {}).get("era") or ""
        style = str(rules.get("style") or "").strip() or DEFAULT_STYLE
        mood = STYLES.get(state["project"].get("style_mode") or "ปกติ", STYLES["ปกติ"])["prompt"]
        if mood:
            # The chosen story style overrides the Context's general look.
            style = mood
        thai = (" ฉาก บ้านเรือน วัด ร้านค้า เครื่องแต่งกาย และผู้คนเป็นแบบไทยของประเทศไทย "
                "ห้ามออกเป็นแบบจีน ญี่ปุ่น เกาหลี หรือตะวันตก เว้นแต่บทระบุว่าอยู่ต่างประเทศ.")
        if video_mode:
            style = REALISM_NOTE + ". " + style
        return (f"สไตล์: {style}. ยุค/บรรยากาศ: {era}." if era else f"สไตล์: {style}.") + thai

    def ensure_base_looks():
        """Once per story: each character's look at first appearance (later injuries come from continuity)."""
        project = state["project"]
        if project.get("base_looks") is not None:
            return
        described = [(c["name"], character_description(c)) for c in (project.get("context") or {}).get("characters", [])
                     if c.get("name") and character_description(c)]
        looks = {}
        if described:
            ensure_story_in_history()
            try:
                reply = with_retries("รูปลักษณ์ตอนต้นเรื่อง", lambda: parse_json_reply(chat(base_looks_request(described))),
                                     attempts=2)
                names = {n for n, _l in described}
                for item in reply.get("looks") or []:
                    name, look = str(item.get("name") or "").strip(), str(item.get("look") or "").strip()
                    if name in names and look:
                        looks[name] = look
                        if str(item.get("later") or "").strip():
                            log(f"{name}: ไม่ใส่ในรูปตั้งแต่ต้นเรื่อง (เกิดทีหลัง) — {str(item['later']).strip()[:120]}")
                            # The later change now lives only in the continuity record: build it again (text only).
                            project["continuity_done"] = False
            except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                raise
            except Exception as exc:
                log(f"ทำรูปลักษณ์ตอนต้นเรื่องไม่สำเร็จ ({str(exc)[:120]}) — ใช้คำบรรยายตัวละครเดิม")
        project["base_looks"] = looks
        save_project()

    def look_of(character) -> str:
        """How a character looks before anything in the story changes them."""
        looks = state["project"].get("base_looks") or {}
        return looks.get(character.get("name")) or character_description(character)

    def ensure_same_person():
        """Once per story: which characters are another form (ghost, spirit, transformed) of another one."""
        project = state["project"]
        if project.get("same_person") is not None:
            return project["same_person"]
        names = [c.get("name") for c in (project.get("context") or {}).get("characters", [])
                 if c.get("name") and not is_group_character(c)]
        found = {}
        if len(names) > 1:
            ensure_story_in_history()
            try:
                reply = with_retries("หาร่างอื่นของตัวละคร", lambda: parse_json_reply(chat(same_person_request(names))),
                                     attempts=2)
                for item in reply.get("forms") or []:
                    form, person = str(item.get("form") or "").strip(), str(item.get("person") or "").strip()
                    if form in names and person in names and form != person:
                        found[form] = {"person": person, "how": str(item.get("how") or "").strip()}
            except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                raise
            except Exception as exc:
                log(f"หาร่างอื่นของตัวละครไม่สำเร็จ ({str(exc)[:120]}) — ทำรูปตัวละครแยกกันตามเดิม")
        project["same_person"] = found
        save_project()
        if found:
            log("คนเดียวกันคนละร่าง: " + ", ".join(f"{f} = {v['person']}" for f, v in found.items()))
        return found

    def forms_to_remake(existing) -> list:
        """Form pictures (e.g. a ghost) drawn before they were tied to their person: draw them again from the person."""
        project = state["project"]
        same = project.get("same_person") or {}
        tied = set(project.get("form_refs") or [])
        return [f for f, v in same.items() if f in existing and f not in tied and v["person"] in existing]

    def stage_characters(limit=None):
        project = state["project"]
        ensure_story_in_history()
        ensure_base_looks()
        same = ensure_same_person()
        refs_dir = Path(state["folder"]) / "refs"
        needed = characters_needing_refs(project.get("context") or {}, project.get("scenes") or [])
        characters = [c for c, _count in needed]
        existing = character_refs()
        for form in forms_to_remake(existing):
            # Keep the old picture as a backup; the new one is drawn from the person's own picture.
            old = Path(existing.pop(form))
            old.replace(old.with_name(old.stem + "_สำรอง" + old.suffix))
            log(f"ทำรูป {form} ใหม่จากหน้าของ {same[form]['person']} (รูปเดิมเก็บเป็น _สำรอง)")
        todo = [c for c in characters if c["name"] not in existing]
        todo.sort(key=lambda c: c["name"] in same)  # each person before their other forms
        if limit:
            todo = todo[:limit]
        for n, character in enumerate(todo, 1):
            check_stop()
            name = character["name"]
            set_progress("characters", (n - 1) / max(1, len(todo)), f"ทำรูปตัวละคร {n}/{len(todo)}: {name}")
            base = same.get(name)
            base_ref = character_refs().get(base["person"]) if base else None
            prompt = (
                f"ภาพอ้างอิงตัวละคร '{name}' ตอนปรากฏตัวครั้งแรกในเรื่อง: {look_of(character)}. "
                + (f"'{name}' คือ '{base['person']}' คนเดียวกันในอีกร่าง ({base['how'] or 'ร่างผี/วิญญาณ'}): "
                   f"ใช้หน้าตา โครงหน้า รูปร่าง ส่วนสูง และทรงผมของ '{base['person']}' จากรูปที่แนบให้เหมือนเดิมทุกจุด "
                   "เปลี่ยนเฉพาะสิ่งที่ร่างนี้ต่างไป. " if base_ref else "")
                + "".join(f"ลักษณะผีตามความเชื่อไทย (ต้องวาดตามนี้): {look}. "
                          for _n, look in find_ghosts(name, project.get("ghosts") or []))
                +
                "ภาพเรฟตัวละครสำหรับยึดหน้าตา รูปร่าง และเครื่องแต่งกาย ไม่ใช่ภาพฉากในเรื่อง. "
                "ภาพถ่ายสมจริงเต็มตัวยืนตรง หันหน้าเข้ากล้อง เห็นใบหน้าและศีรษะถึงเท้าชัดครบ "
                "พื้นหลังสตูดิโอสีขาวล้วน ไม่มีฉาก สถานที่ เฟอร์นิเจอร์ หรือของตกแต่ง "
                "มีเฉพาะเครื่องแต่งกายและสิ่งของประจำตัวที่ระบุในรูปลักษณ์เท่านั้น. "
                "แสงขาวกลางนุ่มสม่ำเสมอ สมดุลแสงขาวเป็นกลาง เปิดเผยรายละเอียดหน้า ผิว ผม และเนื้อผ้าชัด "
                "แสดงสีผิว สีผม สีตา และสีเสื้อผ้าจริงของตัวละครตามคำบรรยาย ไม่ย้อมสีภาพ. "
                "ห้ามฟิลเตอร์สี โทนหนัง โทนผี แสงสีเขียว/ฟ้า แสงดราม่า เงามืด หมอก ออร่า "
                "แสงเรือง เอฟเฟกต์หลอน ขอบมืด ตัวหนังสือ และลายน้ำ. "
                "หากคำบรรยายกล่าวถึงบรรยากาศ สถานที่ หรือแสงสีของฉาก ให้ละเว้นสิ่งเหล่านั้นในรูปเรฟนี้ "
                "แต่คงอัตลักษณ์ เชื้อชาติ อายุ ลักษณะร่างกาย ชุด และสีที่เป็นลักษณะจริงของตัวละคร "
                "รวมถึงกายวิภาคเฉพาะของร่างผีหรือสิ่งมีชีวิตตามบท ห้ามเปลี่ยนให้เป็นคนละตัวละคร."
            )
            with_retries(f"รูปตัวละคร {name}",
                         lambda p=prompt, nm=safe_name(name), r=base_ref: make_image(
                             p, [r] if r else [], refs_dir, nm, "1:1", identity=bool(r)))
            if base_ref:
                project.setdefault("form_refs", []).append(name)
                save_project()
            log(f"✓ รูปตัวละคร {name}" + (f" (หน้าเดียวกับ {base['person']})" if base_ref else ""))
        if limit:
            log(f"✓ ทดลองสร้างรูปตัวละคร {len(todo)} รูป (ไฟล์อยู่ที่ {refs_dir})")
        else:
            log(f"✓ รูปตัวละครครบ {len(characters)} ตัว ตามที่ปรากฏในฉาก (เปลี่ยนรูปได้ที่ {refs_dir})")

    def check_script_matches_audio():
        """Stop before GPT or picture credits when the script and the narration are different stories."""
        project = state["project"]
        transcript = Path(state["folder"]) / "transcript.json"
        if not transcript.is_file():
            return
        score = script_audio_match(json.loads(transcript.read_text(encoding="utf-8")), story_script())
        if score < 0.6:
            raise RuntimeError(
                f"ไฟล์บทกับไฟล์เสียงไม่ใช่เรื่องเดียวกัน (ตรงกันแค่ {score:.0%}) — "
                f"บท: {Path(project['script']).name} / เสียง: {Path(project['audio']).name}. "
                "เลือกไฟล์บทของเสียงนี้ใหม่ (จะได้โปรเจกต์ใหม่ของเรื่องนั้น) หรือเลือกเสียงของบทนี้")

    def stage_plan():
        project, folder = state["project"], Path(state["folder"])
        check_script_matches_audio()
        project["relink_unassigned_images"] = False
        ensure_story_in_history()
        set_progress("plan", 0.0, "GPT รับบทและ Context แล้ว — เตรียมวางแผนฉาก")
        segments = json.loads((folder / "transcript.json").read_text(encoding="utf-8"))
        segments, repaired = repair_transcript(segments, story_script())
        if repaired:
            (folder / "transcript.json").write_text(json.dumps(segments, ensure_ascii=False, indent=2), encoding="utf-8")
            log("ข้อความถอดเสียงเดิมยาวเกินเสียงจริง (ช็อตจะมาก่อนเสียง) — จับคู่กับบทใหม่แล้ว")
        if video_mode and project.get("audio") and os.path.isfile(str(project["audio"])):
            # Also fixes a transcript saved earlier: no need to listen again, only compare it with the script.
            try:
                before = json.dumps(segments, ensure_ascii=False)
                fixed = drop_duplicate_segments(segments)
                fixed = correct_with_script(fixed, story_script())
                fixed = recover_missing_speech(fixed, story_script(),
                                               speech_runs(project["audio"], ffmpeg_path()), log)
                if json.dumps(fixed, ensure_ascii=False) != before:
                    segments = fixed
                    (folder / "transcript.json").write_text(json.dumps(segments, ensure_ascii=False, indent=2),
                                                            encoding="utf-8")
                    log("แก้ข้อความถอดเสียงให้ตรงกับบท (ตัดประโยคซ้ำ / แก้คำที่ฟังผิด / ใส่บทพูดที่ขาด) แล้ว")
            except Exception as exc:
                log(f"เทียบข้อความถอดเสียงกับบทไม่ได้ ใช้ของเดิม: {exc}")
        context = project.get("context") or {}
        names = [c.get("name") for c in context.get("characters", []) if c.get("name")]
        era = (context.get("story") or {}).get("era") or ""
        if video_mode:
            era += story_time_note()  # day / night of this part, the same on every PC of the team
            planning_requests = 0
            planning_fraction = 0.0
            def ask(prompt):
                nonlocal planning_requests
                check_stop()
                planning_requests += 1
                def request_plan():
                    set_progress("plan", planning_fraction,
                                 f"GPT วางแผนฉาก · คำขอที่ {planning_requests} · บันทึกแล้ว {len(scenes_so_far)} ฉาก")
                    try:
                        return parse_json_reply(chat(prompt))
                    except RuntimeError as exc:
                        if "ไม่ได้ตอบเป็น JSON" not in str(exc):
                            raise
                    check_stop()
                    set_progress("plan", planning_fraction,
                                 f"GPT จัดคำตอบเป็น JSON · คำขอที่ {planning_requests} · แผนที่บันทึกแล้ว {len(scenes_so_far)} ฉาก")
                    log("GPT ตอบไม่เป็น JSON — ขอให้จัดคำตอบล่าสุดเป็น JSON ตามคำสั่งเดิมอัตโนมัติ")
                    repaired = chat(
                        "คำตอบก่อนหน้าของคุณสำหรับคำขอวางแผนล่าสุดยังไม่ใช่ JSON ที่ถูกต้อง "
                        "โปรดดูคำสั่งและคำตอบล่าสุดในแชตนี้ แล้วแก้เฉพาะรูปแบบคำตอบเดิมให้เป็น JSON object "
                        "ตาม schema และข้อกำหนดเดิมให้ครบ ห้ามตัดหรือแต่งเนื้อหาใหม่ "
                        "ส่ง JSON อย่างเดียว ไม่ใส่ Markdown หรือคำอธิบาย")
                    return parse_json_reply(repaired)
                return with_retries("วางแผนคลิป", request_plan)

            def progress(done, total, start):
                nonlocal planning_fraction
                planning_fraction = done / total
                set_progress("plan", planning_fraction, f"วางแผนคลิป {done}/{total} ({fmt_time(start)})")
                project["scenes"] = scenes_so_far
                save_project()
                ui(refresh_table)
            if script_dialogues(story_script()) and not any(s.get("words") for s in segments):
                log("⚠ ข้อความถอดเสียงนี้ไม่มีเวลาของแต่ละคำ จุดตัดบทพูดอาจคลาดได้ราว 1 วินาที")
            # Preserve a fully saved plan after the speech audit detected a
            # metadata omission; redo the audit and cinematographer pass only.
            _prior = project.get("scenes") or []
            _audit = project.get("speech_coverage_audit") or {}
            _reuse_complete_plan = bool(
                not project.get("done", {}).get("plan")
                and _audit.get("missing")
                and len(_prior) >= 100
                and all(isinstance(s, dict) and s.get("prompt")
                        and s.get("video_prompt") and s.get("clip_seconds")
                        and s.get("start") is not None for s in _prior)
                and abs(float(_prior[0]["start"])) < 2
                and float(project.get("duration") or 0) - float(_prior[-1]["start"]) < 20
            )
            if _reuse_complete_plan:
                scenes_so_far = _prior
                log(f"ใช้แผนฉากเดิม {len(scenes_so_far)} ช็อต — ตรวจบทพูดซ้ำ (ไม่ส่ง GPT วางแผนใหม่)")
            else:
                scenes_so_far = []
                plan_video(segments, float(project["duration"]), names, era, ask,
                           horror=project.get("style_mode") == "เรื่องผี", progress=progress, out=scenes_so_far,
                           script=story_script(), direction=project.setdefault("direction", {}),
                           refs=attachment_names(), aspect=desired_aspect(), economy=economy_on(),
                           clip_choice=economy_auto_clip_choice(project),
                           video_model=project.get("video_model") or VIDEO_AUTO_MODEL)
            if video_mode:
                speech_audit = verify_script_dialogue_coverage(story_script(), scenes_so_far)
                project["speech_coverage_audit"] = speech_audit
                save_project()
                if speech_audit["missing"]:
                    missed = " / ".join(
                        f'{item["speaker"]}: {item["line"][:55]}'
                        for item in speech_audit["missing"][:5])
                    raise RuntimeError(
                        f'บทพูดในแผนไม่ครบ {speech_audit["matched"]}/{speech_audit["expected"]} '
                        f'— หยุดก่อนสร้างวิดีโอเพื่อป้องกันคำพูดผิดคนหรือหาย: {missed}')
                if speech_audit["expected"]:
                    log(f'✓ ตรวจบทพูดกับแผนตรงกัน {speech_audit["matched"]}/{speech_audit["expected"]} ประโยค')
            project["planned_clip_choice"] = economy_auto_clip_choice(project)
            if project["direction"]:
                (folder / "director_plan.json").write_text(
                    json.dumps(project["direction"], ensure_ascii=False, indent=2), encoding="utf-8")
            # The director pass already recorded continuity; otherwise it is asked for before pictures.
            project["continuity_done"] = bool(project["direction"].get("continuity"))
            project["continuity_v"] = CONTINUITY_VERSION
            project["scenes"] = scenes_so_far
            apply_selected_video_model(project)
            project.pop("dop_done", None)
            save_project()
            log(f"✓ วางแผน {len(scenes_so_far)} คลิป ({clip_summary(scenes_so_far)})")
            cinematographer_pass()
            return
        windows = plan_windows(segments)
        planned = project.setdefault("planned_windows", 0)
        scenes = project["scenes"] if planned else []
        if not planned:
            project.pop("dop_done", None)  # a new plan gets its own director-of-photography pass
        for w in range(planned, len(windows)):
            check_stop()
            window = windows[w]
            span = window[-1]["end"] - window[0]["start"]
            target = int(project.get("image_count", 50))
            count = max(1, round(target * span / float(project["duration"])))
            set_progress("plan", w / len(windows), f"วางแผนช่วง {w + 1}/{len(windows)} ({fmt_time(window[0]['start'])})")
            previous = scenes[-1]["prompt"][:200] if scenes else ""
            reply = with_retries("วางแผนฉาก", lambda: parse_json_reply(
                chat(plan_request(window, count, names, previous, era,
                                  float(project.get("clip_seconds") or 0) if video_mode else 0,
                                  horror=project.get("style_mode") == "เรื่องผี"))))
            items = [s for s in reply.get("scenes") or [] if isinstance(s, dict) and str(s.get("prompt") or "").strip()]
            window_start = 0.0 if w == 0 else window[0]["start"]
            seg_starts = [s["start"] for s in window]
            if w == 0:
                seg_starts = [0.0] + seg_starts
            by_start = {}
            for item in items:
                snapped = snap_starts([item.get("start")], seg_starts, window_start)
                # snap_starts always adds window_start; the item's own time is the other entry.
                own = [s for s in snapped if s != window_start] or [window_start]
                by_start.setdefault(own[0], item)
            for start in snap_starts(list(by_start), seg_starts, window_start):
                item = by_start.get(start) or (items[0] if items else {"prompt": window[0]["text"]})
                chars = [c for c in (item.get("characters") or []) if c in names]
                scenes.append({
                    "start": start, "characters": chars, "location": str(item.get("location") or ""),
                    "prompt": str(item.get("prompt") or "").strip(),
                    "video_prompt": str(item.get("video_prompt") or "").strip(),
                    "motion": item.get("motion") if item.get("motion") in MOTIONS else MOTIONS[len(scenes) % 4],
                    "highlight": bool(item.get("highlight")),
                })
            project["scenes"] = scenes
            project["planned_windows"] = w + 1
            save_project()
            ui(refresh_table)
        project.pop("planned_windows", None)
        target = int(project.get("image_count", 50))
        if len(scenes) > target:
            scenes = limit_scenes(scenes, target, float(project["duration"]))
            project["scenes"] = scenes
        project["continuity_done"] = False  # a new plan needs its own continuity record
        save_project()
        log(f"✓ วางแผน {len(scenes)} ฉาก (ไม่เกิน {target} รูป)")
        cinematographer_pass()

    def cinematographer_pass():
        """A second GPT, as the film's director of photography, makes every planned shot look like a
        movie frame (shot size, angle, lens, light, composition) without changing what happens."""
        project = state["project"]
        scenes = project.get("scenes") or []
        if project.get("dop_done") or not scenes:
            return
        ensure_scene_text()
        era = ((project.get("context") or {}).get("story") or {}).get("era") or "-"
        batch_size = 10
        changed = 0
        for b in range(0, len(scenes), batch_size):
            check_stop()
            set_progress("plan", min(0.99, b / len(scenes)), f"ผู้กำกับภาพปรับฉาก {b + 1}-{min(len(scenes), b + batch_size)}/{len(scenes)} ...")
            rows = [{"i": i + 1, "narration": str(sc.get("text") or "")[:300], "prompt": sc.get("prompt", ""),
                     "characters": sc.get("characters") or [], "location": sc.get("location", "")}
                    for i, sc in enumerate(scenes[b:b + batch_size], start=b)]
            before = scenes[b - 1].get("prompt", "")[:200] if b else ""
            request = cinematographer_request(rows, before, era, project.get("style_mode") == "เรื่องผี")
            reply = None
            for attempt in (1, 2):
                try:
                    reply = parse_json_reply(gpt_text(request))
                    break
                except Exception as exc:
                    log(f"ผู้กำกับภาพปรับฉาก {b + 1}-{b + len(rows)} ครั้งที่ {attempt} ไม่ได้: {error_cause(exc)[:240]}")
            if reply is None:
                log(f"ผู้กำกับภาพข้ามฉาก {b + 1}-{b + len(rows)} — ใช้แผนเดิม")
                # The first GPT director pass can also have selected an unsafe wide shot.
                for scene in scenes[b:b + len(rows)]:
                    if enforce_face_safe_framing(scene):
                        changed += 1
                save_project()
                ui(refresh_table)
                continue
            for item in reply.get("scenes") or []:
                try:
                    i = int(item.get("i")) - 1
                except (TypeError, ValueError, AttributeError):
                    continue
                new = str(item.get("prompt") or "").strip()
                if b <= i < b + len(rows) and len(new) > 20:
                    scenes[i].setdefault("prompt_before_dop", scenes[i].get("prompt", ""))
                    scenes[i]["prompt"] = new
                    changed += 1
            # Guard the *final* DOP prompt as well; never trust the camera language
            # from either GPT pass when a face must remain recognisable.
            for scene in scenes[b:b + len(rows)]:
                if enforce_face_safe_framing(scene):
                    changed += 1
            save_project()
            ui(refresh_table)
        project["dop_done"] = True
        save_project()
        log(f"✓ ผู้กำกับภาพปรับมุมกล้อง/แสง/องค์ประกอบแล้ว {changed} ฉาก (prompt เดิมเก็บไว้ที่ prompt_before_dop)")

    def scene_prompt(scene):
        context = state["project"].get("context") or {}
        details = {c.get("name"): look_of(c) for c in context.get("characters", [])}
        who = "; ".join(f"{n}: {details.get(n, '')}" for n in scene.get("characters") or [])
        location = f" สถานที่: {scene['location']}." if scene.get("location") else ""
        text = " ".join([scene.get("prompt", ""), " ".join(scene.get("characters") or []), scene.get("location", ""),
                         str(scene.get("text") or "")])
        ghosts = find_ghosts(text, state["project"].get("ghosts") or [])
        ghost_note = ("\nลักษณะผีตามความเชื่อไทย (ต้องวาดตามนี้ ห้ามเดาเอง): " + "; ".join(look for _n, look in ghosts)) if ghosts else ""
        state_note = (f"\nความต่อเนื่องจากช็อตก่อน (ต้องเห็นในภาพนี้ชัดเจน แม้รูปอ้างอิงจะไม่มี): {scene['continuity']}"
                      if scene.get("continuity") else "")
        bodies, forbid = shot_bodies(scene)
        body_note = (f"\nร่างกายที่ถูกต้อง (ห้ามผิด): {bodies}" if bodies else "") + \
                    (f"\nสิ่งที่ห้ามมีในภาพ: {forbid}" if forbid else "")
        same = state["project"].get("same_person") or {}
        forms = [f"{c} คือ {same[c]['person']} คนเดียวกัน (หน้าตาเดิม) ในร่าง {same[c]['how'] or 'ผี/วิญญาณ'}"
                 for c in scene.get("characters") or [] if c in same]
        if forms:
            location += "\nคนเดียวกันคนละร่าง: " + "; ".join(forms) + "."
        narration = (f"\nภาพนี้ประกอบคำบรรยายช่วงนี้เท่านั้น (ห้ามเพิ่มสิ่งที่บทไม่ได้พูดถึง): {scene['text']}"
                     if not video_mode and scene.get("text") else "")
        return (f"{scene['prompt']}{location}" + narration + (f"\nตัวละครในภาพ — {who}" if who else "") + state_note + ghost_note
                + body_note +
                "\nมุมกล้อง: ยึดมุมกล้องและการจัดภาพที่ GPT ผู้กำกับภาพเลือกไว้สำหรับช็อตนี้ "
                "อย่ากลับไปใช้มุมหน้าตรงเป็นค่าเริ่มต้น หรือเปลี่ยนมุมเองอย่างไร้เหตุผล. "
                + f"\n{style_text()}")

    def shot_bodies(scene):
        """(body facts, negative) of everyone in one shot, from the story's body sheet.

        Characters missing from the sheet fall back to the built-in mythical bodies (e.g. พญานาค).
        """
        sheet = (state["project"] or {}).get("bodies") or {}
        if not sheet:  # no body sheet yet (or GPT failed): built-in bodies found anywhere in the shot
            return creature_bodies(" ".join([scene.get("prompt", ""), " ".join(scene.get("characters") or []),
                                             str(scene.get("text") or ""), str(scene.get("line") or "")]))
        facts, never, missing = [], [], []
        for name in scene.get("characters") or []:
            entry = sheet.get(name)
            if not entry:
                missing.append(name)
                continue
            fact = f"{name}" + (f" ({entry['kind']})" if entry.get("kind") else "") + f": {entry.get('body', '')}"
            # "moves" (e.g. "farms, carries her child, chops wood") is not added either: AI video
            # acted out every listed activity as extra scenes cut into the clip.
            # "forms" (e.g. a leg lost near the end) is not added here: every shot would show it from
            # the start. The continuity record puts a change only on the shots after it happens.
            facts.append(fact)
            never.append(entry.get("negative"))
        if missing:
            local, local_never = creature_bodies(" ".join(missing))
            facts.append(local)
            never.append(local_never)
        return "; ".join(f for f in facts if f), merge_forbid(*never)

    def ensure_bodies():
        """Once per story: GPT writes every character's body sheet (kind, body, moves, negative)."""
        project = state["project"]
        ensure_base_looks()
        if project.get("bodies") is not None or state.get("bodies_failed"):
            return
        names = [c.get("name") for c in (project.get("context") or {}).get("characters", []) if c.get("name")]
        if video_mode:  # เล่าภาพ never uses the Image AI attachment folder (it may hold another story)
            names += [n for n in attachment_names() if n not in names]
        if not names:
            return
        ensure_story_in_history()
        log("GPT กำลังทำใบร่างกายของทุกตัวละคร (มีอะไร ไม่มีอะไร ขยับยังไง สิ่งที่ห้ามมี) ...")
        era = ((project.get("context") or {}).get("story") or {}).get("era") or ""
        try:
            reply = with_retries("ใบร่างกายตัวละคร", lambda: parse_json_reply(chat(bodies_request(names, era))), attempts=2)
        except (Stopped, HistoryLost, RateLimited, ImageProviderError):
            raise
        except Exception as exc:
            state["bodies_failed"] = True  # not again this run; pictures still get the built-in bodies
            log(f"ทำใบร่างกายไม่สำเร็จ ({str(exc)[:120]}) — ใช้ข้อมูลร่างกายในตัวโปรแกรมแทน")
            return
        sheet = {}
        for item in reply.get("bodies") or []:
            if isinstance(item, dict) and str(item.get("name") or "").strip() and str(item.get("body") or "").strip():
                sheet[str(item["name"]).strip()] = {k: str(item.get(k) or "").strip()
                                                   for k in ("kind", "body", "moves", "negative", "forms")}
        project["bodies"] = sheet
        save_project()
        try:
            (Path(state["folder"]) / "character_bodies.json").write_text(
                json.dumps(sheet, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        log(f"✓ ใบร่างกาย {len(sheet)} ตัว: " + ", ".join(f"{n} ({e.get('kind') or '-'})" for n, e in sheet.items()))

    def who_in(scene) -> str:
        context = state["project"].get("context") or {}
        details = {c.get("name"): look_of(c) for c in context.get("characters", [])}
        return "; ".join(f"{n}: {details.get(n, '')}".rstrip(": ") for n in scene.get("characters") or [])

    def ensure_scene_text():
        """เล่าภาพ plans keep only start times: give each picture the narration it covers (once)."""
        scenes = state["project"].get("scenes") or []
        transcript = Path(state["folder"]) / "transcript.json"
        if not scenes or any(sc.get("text") for sc in scenes) or not transcript.is_file():
            return
        segments = json.loads(transcript.read_text(encoding="utf-8"))
        ends = [sc["start"] for sc in scenes[1:]] + [float("inf")]
        for sc, end in zip(scenes, ends):
            sc["text"] = " ".join(s["text"] for s in segments if sc["start"] <= s["start"] < end)[:400]
        save_project()

    def story_anchor(index) -> str:
        """What this shot is in the story: narration, people, continuity, neighbours — keeps redraws on the script."""
        ensure_scene_text()
        scenes = state["project"]["scenes"]
        scene = scenes[index]
        rows = [f"ช็อต {index + 1} ของเรื่อง — คำบรรยาย: {scene.get('text') or '-'}"]
        if scene.get("dialogue"):
            rows.append(f"บทพูดของ {scene['dialogue']}: “{scene.get('line', '')}”")
        if scene.get("characters"):
            rows.append(f"ตัวละครในภาพ: {who_in(scene)}")
        if scene.get("location"):
            rows.append(f"สถานที่: {scene['location']}")
        if scene.get("continuity"):
            rows.append(f"สภาพต่อเนื่องที่ต้องคงไว้: {scene['continuity']}")
        bodies, forbid = shot_bodies(scene)
        if bodies:
            rows.append(f"ร่างกายที่ถูกต้อง: {bodies}")
        if forbid:
            rows.append(f"สิ่งที่ห้ามมี: {forbid}")
        if index > 0:
            rows.append(f"ช็อตก่อนหน้า: {str(scenes[index - 1].get('prompt') or '')[:200]}")
        if index + 1 < len(scenes):
            rows.append(f"ช็อตถัดไป: {str(scenes[index + 1].get('prompt') or '')[:200]}")
        return "\n".join(rows)

    def ensure_continuity():
        """Plans made before the continuity record: ask GPT for it once (text only, story history)."""
        project = state["project"]
        scenes = project.get("scenes") or []
        if scenes:
            ensure_base_looks()  # may hand later changes (e.g. a lost leg) over to the continuity record
        if not scenes or (project.get("continuity_done") and project.get("continuity_v") == CONTINUITY_VERSION):
            return
        set_progress("plan", 1.0, "GPT กำลังทำบันทึกความต่อเนื่อง (บาดแผล เลือด ร่างที่เปลี่ยน) ของทั้งเรื่อง ...")
        ensure_story_in_history()
        ensure_scene_text()
        names = [c.get("name") for c in (project.get("context") or {}).get("characters", []) if c.get("name")]
        if video_mode:  # เล่าภาพ never uses the Image AI attachment folder (it may hold another story)
            names += [n for n in attachment_names() if n not in names]
        reply = with_retries("บันทึกความต่อเนื่อง", lambda: parse_json_reply(
            chat(continuity_request(list(enumerate(scenes, 1)), names))))
        apply_continuity(scenes, reply.get("continuity"))
        project["continuity_done"] = True
        project["continuity_v"] = CONTINUITY_VERSION
        save_project()
        ui(refresh_table)
        count = sum(1 for sc in scenes if sc.get("continuity"))
        log(f"✓ บันทึกความต่อเนื่อง: {count} ช็อตมีสภาพที่ต้องต่อเนื่อง (เช่น บาดแผล) — ใส่ในคำสั่งรูปและคลิปให้อัตโนมัติ")

    def stage_storyboard():
        """Draw ordered storyboard sheets, then cut each sheet into panels.

        Video Auto packs up to nine shots per sheet; Narrate retains sequence
        grouping. Each final scene image is still generated from its own panel.
        """
        project = state["project"]
        check_script_matches_audio()
        ensure_story_in_history()
        ensure_continuity()
        ensure_bodies()
        scenes = project["scenes"]
        board_dir = Path(state["folder"]) / "storyboard"
        board_dir.mkdir(exist_ok=True)
        people = {} if video_mode else character_refs()  # เล่าภาพ: the story's own character pictures
        all_groups = board_groups(scenes, project.get("direction"), pack_in_order=video_mode)
        groups = [grp for grp in all_groups
                  if any(not (scenes[i].get("image") and os.path.isfile(scenes[i]["image"])) for i in grp)]
        groups = [grp for grp in groups if not all(scenes[i].get("board") and os.path.isfile(scenes[i]["board"]) for i in grp)
                  and not any(scenes[i].get("board_skipped") for i in grp)]
        if not groups:
            log("สตอรี่ชีต: ไม่มีช็อตที่ต้องวาดรูปใหม่ — ข้าม")
            return
        aspect = str(project.get("aspect") or "16:9")
        grid_template = (ensure_board_template(
            board_dir / f"_grid_{aspect.replace(':', '-')}.png", aspect) if video_mode else None)
        provider = image_provider_for("storyboard")
        if video_mode and provider in ("gpt_web", "snapgen"):
            # Each pair uses the same last completed sheet as its continuity reference.
            # Wait for both sheets before choosing the reference for the next pair.
            completed_count = 0
            for pair_start in range(0, len(groups), 2):
                check_stop()
                pair = groups[pair_start:pair_start + 2]
                previous_sheet = previous_board_sheet(board_dir, pair[0][0] + 1)
                jobs = []
                failures = []
                for grp in pair:
                    first, last = grp[0] + 1, grp[-1] + 1
                    refs = []
                    for i in grp:
                        refs.extend(p for p in attachments_for(scenes[i]) if p not in refs)
                    sheet_refs = ([grid_template] if grid_template else []) + ([previous_sheet] if previous_sheet else [])
                    sheet_refs.extend(p for p in refs if p not in sheet_refs)
                    limit = 6 if provider == "gpt_web" else 16
                    if len(sheet_refs) > limit:
                        log(f"สตอรี่ชีต {first}–{last}: รับเรฟได้ {limit} รูป — ไม่แนบเรฟเพิ่มอีก {len(sheet_refs) - limit} รูป")
                        sheet_refs = sheet_refs[:limit]
                    prompt = board_request([(i + 1, scenes[i]) for i in grp], project["aspect"],
                                           live_action=True, grid_template=bool(grid_template),
                                           prior_sheet=bool(previous_sheet)) + "\n" + style_text()
                    prompt = (project.get("storyboard_prompt_repairs") or {}).get(f"{first:03d}-{last:03d}") or prompt
                    jobs.append((grp, first, last, sheet_refs, prompt))

                def work(job):
                    grp, first, last, refs, prompt = job
                    # Paid SnapGen output can be fully saved even when cropping
                    # or an AV/indexer lock interrupts the stage. Reuse the exact
                    # completed sheet rather than submitting another API job.
                    existing_sheet = board_dir / f"sheet_{first:03d}-{last:03d}.png"
                    if existing_sheet.is_file():
                        from PIL import Image
                        try:
                            with Image.open(existing_sheet) as saved_sheet:
                                saved_sheet.load()
                                if saved_sheet.width < 600 or saved_sheet.height < 300:
                                    raise ValueError("incomplete storyboard sheet")
                        except (OSError, ValueError) as exc:
                            raise ImageProviderError(
                                f"สตอรี่ชีต {first}-{last} มีไฟล์เดิมแต่เปิดไม่ได้ "
                                "ตรวจไฟล์และ History ก่อนส่งงานซ้ำ") from exc
                        log(f"✓ สตอรี่ชีต {first}-{last}: ใช้ภาพที่ได้จากงานเดิม ไม่หักเครดิตสร้างซ้ำ")
                        return str(existing_sheet)
                    options = {"fresh_chat": True, "parallel_images": True} if provider == "gpt_web" else {}
                    return make_image(prompt, refs, board_dir, f"sheet_{first:03d}-{last:03d}",
                                      project["aspect"], grid_template=bool(grid_template), **options)

                def completed(job, sheet, error):
                    nonlocal completed_count
                    grp, first, last, _refs, _prompt = job
                    if error is not None:
                        log(f"❌ สตอรี่ชีต ช็อต {first}–{last}: {error}")
                        failures.append((job, error))
                        return
                    panels = [board_dir / f"panel_{i + 1:03d}.png" for i in grp]
                    crop_board(sheet, len(grp), panels)
                    with state["lock"]:
                        for i, panel in zip(grp, panels):
                            scenes[i]["board"] = str(panel)
                        save_project()
                    completed_count += 1
                    set_progress("storyboard", completed_count / len(groups),
                                 f"สตอรี่ชีตพร้อมกันสูงสุด 2 · เสร็จ {completed_count}/{len(groups)}")
                    log(f"✓ สตอรี่ชีต ช็อต {first}–{last}: {Path(sheet).name}")

                try:
                    _run_image_jobs(jobs, work, completed, check_stop, max_workers=2)
                except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                    raise
                except Exception:
                    # Only an explicit content-policy refusal is safe to rewrite and resubmit.
                    # A timeout or unknown send state may already have produced a paid image.
                    if not failures or any(
                            "gpt said:" not in str(error).lower() or not any(
                                marker in str(error).lower() for marker in ("นโยบาย", "policy", "content_policy"))
                            for _job, error in failures):
                        raise
                    for job, _error in failures:
                        check_stop()
                        grp, first, last, refs, original = job
                        key = f"{first:03d}-{last:03d}"
                        if key in (project.get("storyboard_prompt_repairs") or {}):
                            raise RuntimeError(f"สตอรี่ชีต {first}–{last} ยังถูกปฏิเสธหลังแก้พรอมต์ — ตรวจคำสั่งก่อนทำต่อ")
                        set_progress("storyboard", completed_count / len(groups),
                                     f"GPT ปรับพรอมต์สตอรี่ชีต {first}–{last} ให้สอดคล้องนโยบาย")
                        revised = gpt_text(
                            "ปรับคำสั่งสตอรี่บอร์ดต่อไปนี้ให้สอดคล้องนโยบายการสร้างภาพ "
                            "ลดรายละเอียดที่ไม่เหมาะสมโดยรักษาเรื่อง ตัวละคร ลำดับช่อง มุมกล้อง และบทบาทของเรฟเท่าที่ทำได้ "
                            "ตอบเฉพาะคำสั่งใหม่ ห้ามเพิ่มคำอธิบาย:\n\n" + original).strip()
                        if not revised:
                            raise RuntimeError(f"GPT ไม่ส่งพรอมต์ใหม่สำหรับสตอรี่ชีต {first}–{last}")
                        with state["lock"]:
                            project.setdefault("storyboard_prompt_repairs", {})[key] = revised
                            save_project()
                        repaired_job = (grp, first, last, refs, revised)
                        sheet = work(repaired_job)
                        completed(repaired_job, sheet, None)
            log(f"✓ สตอรี่ชีตครบ {len(groups)} ชีต")
            return
        for k, grp in enumerate(groups, 1):
            check_stop()
            first, last = grp[0] + 1, grp[-1] + 1
            set_progress("storyboard", (k - 1) / len(groups), f"วาดสตอรี่ชีต {k}/{len(groups)} (ช็อต {first}–{last})")
            refs = []
            for i in grp:
                found = (attachments_for(scenes[i]) if video_mode else
                         [people[c] for c in scenes[i].get("characters") or [] if c in people])
                refs += [p for p in found if p not in refs]
            name = f"sheet_{first:03d}-{last:03d}"
            provider = image_provider_for("storyboard")
            previous_sheet = previous_board_sheet(board_dir, first) if video_mode else None
            sheet_refs = [grid_template] if grid_template else []
            if previous_sheet:
                sheet_refs.append(previous_sheet)
            sheet_refs.extend(refs)
            max_refs = 16
            if provider == "snapgen" and len(sheet_refs) > max_refs:
                omitted = len(sheet_refs) - max_refs
                log(
                    f"สตอรี่ชีต {first}–{last}: {SNAPGEN_LABEL} "
                    f"รับแม่แบบและเรฟได้ {max_refs} รูป — ไม่แนบเรฟเพิ่มอีก {omitted} รูป "
                    "(เก็บแม่แบบตารางและชีตก่อนหน้าไว้ก่อน)"
                )
                sheet_refs = sheet_refs[:max_refs]
            if video_mode and provider == "gpt_web" and len(sheet_refs) > 6:
                log(f"สตอรี่ชีต {first}–{last}: GPT Web รับแม่แบบและเรฟได้ 6 รูป — ไม่แนบเรฟเพิ่มอีก {len(sheet_refs) - 6} รูป")
                sheet_refs = sheet_refs[:6]

            def draw(grp=grp, refs=sheet_refs, name=name):
                return with_retries(f"สตอรี่ชีต ช็อต {first}–{last}", lambda: make_image(
                    board_request([(i + 1, scenes[i]) for i in grp], project["aspect"],
                                  live_action=video_mode, grid_template=bool(grid_template),
                                  prior_sheet=bool(previous_sheet))
                    + "\n" + style_text(),
                    refs if provider in ("snapgen", "qwen") else refs[:6],
                    board_dir, name, project["aspect"], grid_template=bool(grid_template)))
            try:
                sheet = draw()
            except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                raise
            except Exception as exc:
                # Usually ChatGPT refused the sheet (a violent beat): GPT rewrites these shots' prompts
                # once (same rules as a failed scene picture), then the sheet is drawn again right away.
                log(f"สตอรี่ชีต ช็อต {first}–{last} สร้างไม่ได้ ({str(exc)[:160]}) — "
                    "ให้ GPT แก้ prompt ของช็อตในชีตนี้แล้ววาดใหม่ทันที")
                for i in grp:
                    if not scenes[i].get("prompt_before_refine"):
                        set_progress("storyboard", (k - 1) / len(groups), f"GPT แก้ prompt ช็อต {i + 1} (สตอรี่ชีตถูกปฏิเสธ)")
                        try:
                            log(f"ช็อต {i + 1} prompt ใหม่: {refine_scene_prompt(i)[:160]}")
                        except Stopped:
                            raise
                        except Exception as fix_exc:
                            log(f"GPT แก้ prompt ช็อต {i + 1} ไม่สำเร็จ ({str(fix_exc)[:120]}) — ใช้ prompt เดิม")
                try:
                    sheet = draw()
                except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                    raise
                except Exception as again:
                    # A sheet is only a layout guide: never stop the story for it.
                    for i in grp:
                        scenes[i]["board_skipped"] = True
                    save_project()
                    log(f"⚠ สตอรี่ชีต ช็อต {first}–{last} ยังสร้างไม่ได้ ({str(again)[:120]}) — "
                        "ข้ามชีตนี้ รูปฉากของช่วงนี้จะวาดโดยไม่มีสตอรี่ชีต")
                    continue
            panels = [board_dir / f"panel_{i + 1:03d}.png" for i in grp]
            crop_board(sheet, len(grp), panels)
            for i, panel in zip(grp, panels):
                scenes[i]["board"] = str(panel)
            save_project()
            log(f"✓ สตอรี่ชีต ช็อต {first}–{last}: {Path(sheet).name}")
        log(f"✓ สตอรี่ชีตครบ {len(groups)} ชีต (โฟลเดอร์ storyboard) — รูปฉากแต่ละช็อตจะวาดตามช่องของตัวเอง")

    def follow_shot(index):
        """Show the shot that just finished: the table scrolls to it and selects it, and it stays there
        while the next shot is made. Clicking another row is fine; the next finished shot takes the view."""
        iid = str(index)
        try:
            if table.exists(iid):
                table.see(iid)
                table.selection_set(iid)
        except tk.TclError:
            pass

    def run_snapgen_scenes(todo, scenes, refs, images_dir, selected_redraw=False):
        project = state["project"]
        api_context = {"api_key": _snapgen_api_key_value(g, runtime)}
        if not api_context["api_key"]:
            raise ImageProviderError("ใส่ SnapGen API key ใน ตั้งค่า > SnapGen API ก่อน")
        required = (set() if video_mode else
                    {c["name"] for c, _ in characters_needing_refs(project.get("context") or {}, scenes)})
        jobs = []
        for i in dict.fromkeys(todo):
            check_stop()
            scene = scenes[i]
            if video_mode:
                paths = attachments_for(scene, limit=None)
            else:
                same = project.get("same_person") or {}
                shown = list(scene.get("characters") or [])
                shown += [same[c]["person"] for c in shown if c in same and same[c]["person"] not in shown]
                missing = [c for c in shown if c in required and c not in refs]
                if missing:
                    raise ImageProviderError("ยังไม่มีรูปเรฟตัวละคร: " + ", ".join(missing))
                paths = [refs[c] for c in dict.fromkeys(shown) if c in refs]
            board = scene.get("board") if scene.get("board") and os.path.isfile(scene["board"]) else None
            if selected_redraw and video_mode:
                board = None
            if len(paths) + bool(board) > 10:
                raise ImageProviderError(f"ฉาก {i + 1} มีไฟล์เรฟเกิน 10 รูป — หยุดก่อนส่ง")
            jobs.append((i, scene_prompt(scene), paths, board))
        if not jobs:
            return
        fetch = runtime.get("fetch_available_credit") or g.get("fetch_available_credit")

        def balance():
            try:
                return float(str(fetch()).replace(",", "")) if callable(fetch) else None
            except Exception:
                return None

        before = balance()
        log(f"SnapGen API: สร้างรูปฉากพร้อมกันสูงสุด 2 งาน · รอทำ {len(jobs)} ฉาก"
            " · เครดิตต่อรูปตรวจจาก History (ยอดบัญชีเปลี่ยนพร้อมกัน)")
        finished = 0
        started = time.time()

        def check_batch_stop():
            check_stop()
            if video_mode and credit_consent_required(project, state.get("snapgen_credit_acceptance")):
                raise ImageProviderError(credit_warning_text(project["snapgen_credit_warning"]))

        def work(job):
            check_batch_stop()
            _track_visible_job(state, "images", job[0] + 1, "active")
            i, prompt, paths, board = job
            redraw_options = {"fresh_chat": True} if selected_redraw and video_mode else {}
            if scenes[i].get("identity_repair"):
                redraw_options["identity_repair"] = scenes[i]["identity_repair"]
            return make_image(prompt, paths, images_dir, f"scene_{i + 1:03d}",
                              project["aspect"], board=board, api_context=api_context,
                              **redraw_options)

        def completed(job, image, error):
            nonlocal finished
            _track_visible_job(state, "images", job[0] + 1, None)
            i = job[0]
            if not video_mode and error is None and job[2] and looks_like_reference_sheet(image):
                error = ImageProviderError(f"ฉาก {i + 1} คล้ายรูปเรฟพื้นหลังเรียบ — เก็บรูปไว้ ตรวจผลก่อนสร้างใหม่")
            with state["lock"]:
                if image:
                    scenes[i]["image"] = image
                if error is not None:
                    scenes[i]["error"] = str(error)[:600]
                else:
                    scenes[i].pop("error", None)
                    scenes[i].pop("bad", None)
                save_project()
            finished += 1
            remaining = (time.time() - started) / finished * (len(jobs) - finished)
            set_progress("images", finished / len(jobs),
                         f"API พร้อมกันสูงสุด 5 งาน · เสร็จ {finished}/{len(jobs)} (ฉากที่ {i + 1})"
                         + (f" · เหลือประมาณ {int(remaining // 60)} นาที" if finished < len(jobs) else ""))
            ui(refresh_table)
            if error is None:
                log(f"✓ ฉาก {i + 1} บันทึกแล้ว")
                ui(follow_shot, i)
            else:
                log(f"❌ ฉาก {i + 1}: {error}")
                raise error

        try:
            for job in jobs:
                _track_visible_job(state, "images", job[0] + 1, "queued")
            _run_image_jobs(jobs, work, completed, check_batch_stop, max_workers=2)
        finally:
            for job in jobs:
                _track_visible_job(state, "images", job[0] + 1, None)
            after = balance()
            measured = before - after if before is not None and after is not None else None
            with state["lock"]:
                project["last_snapgen_batch_credit"] = {"before": before, "after": after, "balance_change": measured}
                save_project()
            if measured is not None:
                log(f"คิว API 2 งาน: ยอดเครดิตเปลี่ยน {measured:g} ({before:g} → {after:g}) · รายการต่อรูปดู History")

    def run_gpt_scenes(todo, scenes, images_dir, *, selected_redraw=False, reference_map=None):
        """Run two independent chats; never duplicate an ambiguously timed-out submission."""
        project = state["project"]

        def compact_prompt(scene):
            base = str(scene.get("prompt") or "").strip()
            folded = base.casefold()
            parts = ["สร้างภาพนิ่งตามฉากนี้ ใช้เรฟรักษาหน้าตาตัวละครและสถานที่ ไม่ใส่ตัวอักษรหรือลายน้ำ", base]
            names = [str(name).strip() for name in scene.get("characters") or [] if str(name).strip()]
            missing_names = [name for name in names if name.casefold() not in folded]
            if missing_names:
                parts.append("ตัวละครหลัก: " + ", ".join(missing_names))
            location = str(scene.get("location") or "").strip()
            if location and location.casefold() not in folded:
                parts.append("สถานที่หลัก: " + location)
            continuity = str(scene.get("continuity") or "").strip()
            if continuity and continuity.casefold() not in folded:
                parts.append("ความต่อเนื่อง: " + continuity)
            text = " ".join([base, " ".join(names), location, str(scene.get("text") or "")])
            ghosts = find_ghosts(text, project.get("ghosts") or [])
            if ghosts:
                parts.append("ลักษณะผีตามความเชื่อไทย: " + "; ".join(look for _name, look in ghosts))
            bodies, forbid = shot_bodies(scene)
            if bodies:
                parts.append("ลักษณะร่างกายที่ต้องถูกต้อง: " + bodies)
            if forbid:
                parts.append("ห้ามมี: " + forbid)
            same = project.get("same_person") or {}
            forms = [f"{name} คือคนเดียวกับ {same[name]['person']} ในร่าง {same[name].get('how') or 'ผี/วิญญาณ'}"
                     for name in names if name in same]
            if forms:
                parts.append("ตัวตนเดียวกันต่างร่าง: " + "; ".join(forms))
            return "\n".join(part for part in parts if part)

        jobs = []
        for i in dict.fromkeys(todo):
            check_stop()
            scene = scenes[i]
            paths = (attachments_for(scene, limit=None) if reference_map is None else
                     _non_video_scene_references(scene, reference_map, project.get("same_person") or {}))
            board = scene.get("board") if os.path.isfile(scene.get("board") or "") else None
            if selected_redraw:
                board = None
            repair = scene.get("identity_repair")
            face = (repair or {}).get("face_reference")
            capacity = 6 - bool(board) - bool(face and Path(face).is_file())
            if len(paths) > capacity:
                try:
                    selected = primary_scene_references(scene, paths, capacity)
                except ImageProviderError as exc:
                    raise ImageProviderError(f"ช็อต {i + 1}: {exc}") from exc
                omitted = [Path(path).stem for path in paths if path not in selected]
                log(f"ช็อต {i + 1}: เกินขีดจำกัด GPT — แนบเฉพาะตัวละครและสถานที่หลัก {len(selected)} รูป; ไม่แนบ "
                    + ", ".join(omitted))
                paths = selected
            jobs.append((i, scene_prompt(scene), paths, board, repair))
        attempts = {job[0]: 0 for job in jobs}
        attempt_lock = threading.Lock()
        ambiguous_timeouts = set()
        log(f"GPT: สร้างรูปพร้อมกันสูงสุด 2 งาน · แยกแชตและเรฟแต่ละช็อต · รอ {len(jobs)} รูป")

        def image_saved(job):
            image = scenes[job[0]].get("image")
            return bool(image and os.path.isfile(image))

        def is_timeout_error(error):
            seen = set()
            while error is not None and id(error) not in seen:
                seen.add(id(error))
                if isinstance(error, TimeoutError) or re.search(
                    r"(?:timed\s*out|timeout)", str(error), re.IGNORECASE
                ):
                    return True
                error = error.__cause__ or error.__context__
            return False

        def work(job):
            check_stop()
            i, prompt, paths, board, repair = job
            _track_visible_job(state, "images", i + 1, "active")
            with attempt_lock:
                attempts[i] += 1

            def send(current_prompt=prompt, current_paths=paths):
                try:
                    return make_image(current_prompt, current_paths, images_dir, f"scene_{i + 1:03d}", project["aspect"],
                                      board=board, identity_repair=repair, fresh_chat=True, parallel_images=True)
                except Exception as exc:
                    limited = image_rate_limit_from_error(exc)
                    if limited is not None:
                        raise limited from exc
                    raise

            def cooldown(delay, attempt):
                saved = sum(1 for current in jobs if image_saved(current))
                log(f"⏳ GPT รูปช็อต {i + 1} ยังไม่รับคำขอ (429) — รอ {int(delay)} วินาทีแล้วส่งคำขอเดิมต่อ (รอบ {attempt})")
                set_progress("images", saved / max(1, len(jobs)),
                             f"GPT สูงสุด 2 งาน · เสร็จ {saved}/{len(jobs)} · ช็อต {i + 1} รอ GPT {int(delay)} วินาที")

            try:
                return run_bridge_with_cooldown(send, check_stop, time.sleep, cooldown)
            except Exception as exc:
                if is_policy_refusal(exc):
                    # ChatGPT refused this one picture on content rules: let GPT soften the wording once and
                    # send the same shot again, instead of stopping every other picture of the run.
                    check_stop()
                    revised = (scenes[i].get("prompt_policy_repair") or "").strip()
                    if not revised:
                        revised = gpt_text(
                            "ปรับคำสั่งสร้างภาพต่อไปนี้ให้สอดคล้องนโยบายการสร้างภาพของ ChatGPT "
                            "ลดหรือเลี่ยงคำที่อาจถูกมองว่ารุนแรง น่ากลัวเกินไป เปลือย หรือไม่เหมาะสม "
                            "โดยรักษาเรื่อง ตัวละคร สถานที่ มุมกล้อง และอารมณ์ของฉากไว้ให้มากที่สุด "
                            "ตอบเฉพาะคำสั่งใหม่ ห้ามเพิ่มคำอธิบาย:\n\n" + prompt).strip()
                        if not revised:
                            raise
                        with state["lock"]:
                            scenes[i]["prompt_policy_repair"] = revised
                            save_project()
                    log(f"GPT ไม่ยอมวาดช็อต {i + 1} (ผิดนโยบาย) — ให้ GPT ปรับถ้อยคำแล้วส่งช็อตเดิมอีกครั้ง")
                    try:
                        return run_bridge_with_cooldown(lambda: send(revised, paths), check_stop, time.sleep, cooldown)
                    except Exception as again:
                        if not is_policy_refusal(again):
                            raise
                        # Still refused: keep going with the other shots; this one is left for the user to fix.
                        with state["lock"]:
                            scenes[i]["error"] = str(again)[:600]
                            save_project()
                        log(f"⚠ ช็อต {i + 1}: GPT ยังไม่ยอมวาดแม้ปรับถ้อยคำแล้ว — ข้ามไปทำช็อตอื่นต่อ")
                        return None
                if not is_prompt_too_long_error(exc):
                    raise
                check_stop()
                shorter_prompt = compact_prompt(scenes[i])
                if len(shorter_prompt) >= len(prompt):
                    shorter_prompt = str(scenes[i].get("prompt") or "").strip()
                shorter_paths = paths
                if len(paths) > 1:
                    try:
                        primary = primary_scene_references(scenes[i], paths, len(paths) - 1)
                        if len(primary) < len(paths):
                            shorter_paths = primary
                    except ImageProviderError:
                        pass  # Every attached file is a named character/place ref; keep them all.
                if len(shorter_prompt) >= len(prompt) and len(shorter_paths) >= len(paths):
                    raise ImageProviderError(
                        f"ช็อต {i + 1}: ChatGPT ปฏิเสธข้อความว่ายาวเกินไป และไม่มีส่วนซ้ำหรือเรฟส่วนเกินให้ย่อโดยไม่เสียรายละเอียดฉาก"
                    ) from exc
                log(f"GPT ปฏิเสธพรอมต์ช็อต {i + 1} ว่ายาวเกินไป — ย่อเฉพาะคำสั่งซ้ำ/รายละเอียดเสริม "
                    f"{len(prompt)}→{len(shorter_prompt)} ตัวอักษร และเลือกเรฟหลัก {len(shorter_paths)}/{len(paths)} รูป แล้วลองช็อตเดิมอีกครั้ง")
                try:
                    return run_bridge_with_cooldown(
                        lambda: send(shorter_prompt, shorter_paths), check_stop, time.sleep, cooldown
                    )
                except Exception as retry_error:
                    if is_prompt_too_long_error(retry_error):
                        raise ImageProviderError(
                            f"ช็อต {i + 1}: ChatGPT ยังปฏิเสธแม้ย่อพรอมต์และตัดเรฟที่ไม่ใช่ตัวละคร/สถานที่หลักแล้ว — "
                            "เก็บรูปและช็อตอื่นไว้ครบ ไม่มีการวนส่งซ้ำ"
                        ) from retry_error
                    raise

        def completed(job, image, error):
            i = job[0]
            _track_visible_job(state, "images", i + 1, None)
            if image is None and error is None:
                return  # skipped after a repeated content refusal; its error is already on the shot
            with state["lock"]:
                if error is None:
                    scenes[i]["image"] = image
                    scenes[i].pop("error", None)
                    scenes[i].pop("bad", None)
                else:
                    scenes[i]["error"] = str(error)[:600]
                save_project()
            saved = sum(1 for current in jobs if image_saved(current))
            set_progress("images", saved / max(1, len(jobs)),
                         f"GPT สูงสุด 2 งาน · เสร็จ {saved}/{len(jobs)} · ช็อต {i + 1}")
            ui(refresh_table)
            if error is None:
                ui(follow_shot, i)

        pending_jobs = list(jobs)
        for job in jobs:
            _track_visible_job(state, "images", job[0] + 1, "queued")
        while pending_jobs:
            check_stop()
            pass_errors = {}

            def pass_completed(job, image, error):
                if error is not None:
                    pass_errors[job[0]] = error
                completed(job, image, error)

            try:
                _run_image_jobs(pending_jobs, work, pass_completed, check_stop, max_workers=2)
                break
            except (Stopped, HistoryLost, RateLimited):
                raise
            except Exception as exc:
                if (not is_timeout_error(exc) or not pass_errors
                        or any(not is_timeout_error(error) for error in pass_errors.values())):
                    raise
                check_stop()
                unattempted = [job for job in jobs
                               if attempts[job[0]] == 0 and not image_saved(job)]
                timed_out = [job[0] for job in jobs
                             if job[0] in pass_errors and is_timeout_error(pass_errors[job[0]])
                             and not image_saved(job)]
                ambiguous_timeouts.update(timed_out)
                if unattempted:
                    shot_numbers = ", ".join(str(job[0] + 1) for job in unattempted)
                    log(f"GPT timeout: ไม่ส่งช็อตที่อาจรับงานแล้วซ้ำ — ทำช็อตที่ยังไม่เริ่มต่อ: {shot_numbers}")
                    pending_jobs = unattempted
                    continue
                pending_jobs = []

        # ChatGPT Web costs no credit: a shot whose reply timed out is sent once more (a fresh chat) at the end,
        # instead of stopping the whole run. The worst case is one extra picture in ChatGPT's own history.
        retry = [job for job in jobs if job[0] in ambiguous_timeouts and not image_saved(job)]
        if retry:
            log("GPT ตอบช้าเกินเวลาในช็อต " + ", ".join(str(job[0] + 1) for job in retry)
                + " — ส่งช็อตเหล่านี้ใหม่อีกครั้ง (ChatGPT Web ไม่เสียเครดิต)")
            try:
                _run_image_jobs(retry, work, completed, check_stop, max_workers=2)
            except (Stopped, HistoryLost, RateLimited):
                raise
            except Exception as exc:
                log(f"ส่งใหม่บางช็อตยังไม่สำเร็จ: {str(exc)[:200]}")
            ambiguous_timeouts.difference_update(job[0] for job in retry)

        # A shot ChatGPT refuses even after the softened wording keeps the run going with its neighbour's
        # picture (logged and marked on the shot), so one refused shot never stops a whole story.
        for job in jobs:
            i = job[0]
            if reference_map is not None or image_saved(job) or not is_policy_refusal(scenes[i].get("error")):
                continue
            near = [j for j in sorted(range(len(scenes)), key=lambda j: (abs(j - i), j))
                    if j != i and scenes[j].get("image") and os.path.isfile(scenes[j]["image"])]
            if not near:
                continue
            target = Path(images_dir) / f"scene_{i + 1:03d}{Path(scenes[near[0]]['image']).suffix or '.png'}"
            shutil.copyfile(scenes[near[0]]["image"], target)
            with state["lock"]:
                scenes[i]["image"] = str(target)
                scenes[i]["image_fallback_from"] = near[0] + 1
                save_project()
            log(f"⚠ ช็อต {i + 1}: GPT ไม่ยอมวาด — ใช้รูปช็อต {near[0] + 1} แทนไปก่อนเพื่อให้ทำต่อจนจบ "
                "(แก้ช็อตนี้ทีหลังได้ในตาราง)")

        missing = [job[0] + 1 for job in jobs if not image_saved(job)]
        if missing:
            ambiguous = [number for number in missing if number - 1 in ambiguous_timeouts]
            if ambiguous:
                message = ("GPT ยังไม่ยืนยันผลของช็อต " + ", ".join(map(str, ambiguous[:15]))
                           + " — ไม่ส่งคำขอซ้ำเพื่อป้องกันรูปซ้ำ; รูปที่สำเร็จแล้วและช็อตอื่นยังเก็บไว้ครบ")
            else:
                message = "GPT ยังสร้างรูปไม่สำเร็จ — ช็อต " + ", ".join(map(str, missing[:15]))
            log(message)
            raise ImageProviderError(
                message
            )

    def stage_images(indices=None, selected_redraw=False):
        project = state["project"]
        check_script_matches_audio()
        project["images_verified"] = False
        ensure_story_in_history()
        ensure_continuity()
        ensure_bodies()
        research_ghosts()  # stories analysed before this feature
        images_dir = Path(state["folder"]) / "images"
        images_dir.mkdir(exist_ok=True)
        refs = {} if video_mode else character_refs()
        scenes = project["scenes"]
        todo = indices if indices is not None else [
            i for i, s in enumerate(scenes) if not (s.get("image") and os.path.isfile(s["image"]))]
        selected_redraw = bool(selected_redraw and video_mode)
        if selected_redraw:
            restored_prompt = False
            for i in dict.fromkeys(todo):
                scenes[i].pop("auto_image_repair_count", None)
                original_prompt = scenes[i].pop("prompt_before_visual_redraw", None)
                if original_prompt is not None:
                    scenes[i]["prompt"] = original_prompt
                    restored_prompt = True
            if restored_prompt:
                save_project()
        if image_provider_for("images") == "snapgen":
            run_snapgen_scenes(todo, scenes, refs, images_dir,
                               selected_redraw=selected_redraw)
            missing = [i + 1 for i, scene in enumerate(scenes)
                       if not (scene.get("image") and os.path.isfile(scene["image"]))]
            if missing:
                raise ImageProviderError(f"ยังขาดรูปฉาก {', '.join(map(str, missing[:15]))} — ตรวจผลก่อนทำต่อ")
            log(f"✓ รูปครบ {len(scenes)} ฉาก")
            if indices is None:
                verify_images()
            return
        # Picture-story mode used to fall through to the one-at-a-time loop below.
        # Share the real two-worker GPT queue with video mode, without borrowing
        # another story's image refs or conversation cursor.
        if image_provider_for("images") == "gpt_web":
            run_gpt_scenes(
                todo, scenes, images_dir, selected_redraw=selected_redraw,
                reference_map=refs if not video_mode else None,
            )
            log(f"✓ สร้างรูปที่ขอครบ {len(todo)} ฉาก")
            if not video_mode and indices is None:
                verify_images()
            return
        started, failures_in_row = time.time(), 0
        for n, i in enumerate(todo, 1):
            check_stop()
            scene = scenes[i]
            redraw_context = selected_redraw
            prior_image = scene.get("image") if redraw_context else None
            if not prior_image or not os.path.isfile(prior_image):
                prior_image = None
            eta = ""
            if n > 1:
                remaining = (time.time() - started) / (n - 1) * (len(todo) - n + 1)
                eta = f" · เหลือประมาณ {int(remaining // 60)} นาที"
            set_progress("images", (n - 1) / max(1, len(todo)), f"สร้างรูปฉาก {n}/{len(todo)} (ฉากที่ {i + 1}){eta}")
            if video_mode:
                ref_paths = attachments_for(scene)
                # Say what is attached, so a missing character sheet is seen on the first picture, not after 20.
                try:
                    have = {n.casefold() for n, _p in character_ref_files(attachment_folder(), scene.get("characters") or [])}
                    lost = [c for c in scene.get("characters") or [] if str(c).strip().casefold() not in have]
                    log(f"ฉาก {i + 1}: แนบรูปอ้างอิง {len(ref_paths)} รูป — " + (", ".join(Path(p).stem for p in ref_paths) or "ไม่มี")
                        + (f" · ⚠ ไม่พบรูปตัวละคร: {', '.join(map(str, lost))}" if lost else ""))
                except Exception:
                    pass  # information only
            else:
                same = project.get("same_person") or {}
                shown = list(scene.get("characters") or [])
                # A ghost form also gets its person's picture, so the face stays the same person.
                shown += [same[c]["person"] for c in shown if c in same and same[c]["person"] not in shown]
                if image_provider_for("images") in ("snapgen", "qwen"):
                    required = {c["name"] for c, _ in characters_needing_refs(project.get("context") or {}, scenes)}
                    missing_refs = [c for c in shown if c in required and c not in refs]
                    if missing_refs:
                        raise ImageProviderError("ยังไม่มีรูปเรฟตัวละคร: " + ", ".join(missing_refs))
                    ref_paths = [refs[c] for c in dict.fromkeys(shown) if c in refs]
                else:
                    ref_paths = [refs[c] for c in shown if c in refs][:4]
            try:
                board = scene.get("board") if scene.get("board") and os.path.isfile(scene["board"]) else None
                if redraw_context:
                    board = None
                image_prompt = scene_prompt(scene)
                if redraw_context:
                    set_progress("images", (n - 1) / max(1, len(todo)),
                                 f"กำลังสร้างภาพใหม่ด้วย prompt เดิมและเรฟตัวละคร/สถานที่ · ช็อต {i + 1}")
                redraw_options = {"fresh_chat": True} if redraw_context else {}
                if scene.get("identity_repair"):
                    redraw_options["identity_repair"] = scene["identity_repair"]
                generated_image = with_retries(f"ฉาก {i + 1}", lambda: make_image(
                    image_prompt, ref_paths, images_dir, f"scene_{i + 1:03d}", project["aspect"], board=board,
                    **redraw_options))
                scene["image"] = generated_image
                if not video_mode and ref_paths and looks_like_reference_sheet(scene["image"]):
                    if (redraw_context or image_provider_for("images") in ("qwen", "snapgen")
                            or scene.get("identity_repair")):
                        save_project()
                        raise ImageProviderError(f"ฉาก {i + 1} คล้ายรูปเรฟ — เก็บภาพไว้ ตรวจผลก่อนสร้างใหม่ เพื่อไม่ส่ง API ซ้ำอัตโนมัติ")
                    # The picture came back as a copy of a reference (plain backdrop): draw the scene again
                    # without attachments so every shot is a real scene picture.
                    log(f"ฉาก {i + 1} ออกมาเหมือนรูปอ้างอิง (พื้นหลังเรียบ) — สร้างฉากใหม่")
                    fallback_options = {"fresh_chat": True} if redraw_context else {}
                    scene["image"] = with_retries(f"ฉาก {i + 1}", lambda: make_image(
                        scene_prompt(scene) + "\nภาพฉากจริงที่มีฉากหลังและบรรยากาศตามเรื่อง ห้ามพื้นหลังสีเรียบ",
                        [], images_dir, f"scene_{i + 1:03d}", project["aspect"], **fallback_options))
                scene.pop("error", None)
                scene.pop("bad", None)
                failures_in_row = 0
            except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                raise
            except Exception as exc:
                if redraw_context:
                    scene["error"] = str(exc)[:300]
                    save_project()
                    preserved = "ภาพเดิมยังคงอยู่" if prior_image else "ยังไม่มีภาพใหม่"
                    raise ImageProviderError(
                        f"สร้างรูปใหม่ช็อต {i + 1} ไม่สำเร็จ — {preserved}: {exc}"
                    ) from exc
                if scene.get("refine_count", 0) < 2:
                    # Usually a refused prompt (e.g. violence, a child in danger): GPT softens it (up to
                    # twice per scene) and the picture is drawn again right away.
                    try:
                        log(f"ฉาก {i + 1} เจนไม่ได้ ({str(exc)[:120]}) — ให้ GPT แก้ prompt ให้เจนได้แล้วลองใหม่")
                        refine_scene_prompt(i)
                        if scene.get("refine_count", 0) >= 2:
                            board = None  # the panel itself may carry what was refused
                        scene["image"] = make_image(scene_prompt(scene), ref_paths, images_dir, f"scene_{i + 1:03d}",
                                                    project["aspect"], board=board)
                        scene.pop("error", None)
                        scene.pop("bad", None)
                        failures_in_row = 0
                        save_project()
                        ui(refresh_table)
                        ui(follow_shot, i)
                        continue
                    except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                        raise
                    except Exception as retry_exc:
                        exc = retry_exc
                scene["error"] = str(exc)[:300]
                failures_in_row += 1
                if failures_in_row >= 3:
                    save_project()
                    raise RuntimeError("สร้างรูปล้มเหลว 3 ฉากติดกัน (เครดิตหมดหรือ Bridge มีปัญหา) — แก้แล้วกดเริ่มเพื่อทำต่อ")
            save_project()
            ui(refresh_table)
            if not scene.get("error"):
                ui(follow_shot, i)
        missing = [i + 1 for i, s in enumerate(scenes) if not (s.get("image") and os.path.isfile(s["image"]))]
        if missing and indices is None:
            # One more pass by itself over the scenes that failed (their prompts were already softened).
            log(f"ลองสร้างฉากที่ยังขาดอีกรอบอัตโนมัติ: {', '.join(map(str, missing[:15]))}")
            stage_images([n - 1 for n in missing])
            missing = [i + 1 for i, s in enumerate(scenes) if not (s.get("image") and os.path.isfile(s["image"]))]
        if missing:
            raise RuntimeError(f"ยังขาดรูปฉาก {', '.join(map(str, missing[:15]))} — กดเริ่มอีกครั้งเพื่อลองใหม่")
        log(f"✓ รูปครบ {len(scenes)} ฉาก")
        if indices is None:
            verify_images()

    def gpt_text(prompt: str, image_path: str | None = None) -> str:
        """One temporary GPT question; optional scene image supports camera-only diagnosis."""
        content = prompt
        if image_path and os.path.isfile(image_path):
            content = [{"type": "text", "text": prompt},
                       {"type": "image_url", "image_url": {
                           "url": image_data_url(image_path, max_side=1024)}}]
        body = {"model": "auto", "temporary_chat": True, "chatgpt_image_intercept": False,
                "messages": [{"role": "user", "content": content}]}
        request = urllib.request.Request(
            g["_chatgpt_api_base"]() + "/chat/completions", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer local-dev-key", "Content-Type": "application/json; charset=utf-8"},
            method="POST")
        data = queued_bridge(lambda: open_bridge(request))
        message = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return str(message)

    def refine_scene_prompt(index) -> str:
        """GPT helps only with camera on existing images; rejected prompts retain original story/style."""
        project = state["project"]
        scene = project["scenes"][index]
        context = project.get("context") or {}
        style_details = {
            "style_mode": project.get("style_mode"),
            "style_chosen": project.get("style_chosen"),
            "visual_rules": context.get("visual_rules"),
            "locked_identity_and_style": context.get("locks"),
        }
        style = json.dumps(style_details, ensure_ascii=False, default=str)[:3200]
        anchor = story_anchor(index)  # Includes script, character looks, continuity and neighbours.
        old = str(scene.get("prompt") or "").strip()
        image = str(scene.get("image") or "")

        def show_json_retry(attempt, total, why):
            check_stop()
            log(f"↻ GPT ตอบข้อมูลไม่ตรงรูปแบบ ({why[:100]}) — ลองใหม่ครั้งที่ {attempt}/{total}")
            set_manual_progress("กำลัง GPT ช่วยแก้",
                                f"GPT ช่วยแก้ช็อต {index + 1}: คำตอบ JSON ไม่ถูกต้อง · ลองใหม่ {attempt}/{total}")

        if image and os.path.isfile(image):
            # The scene already exists: GPT can inspect its framing but is NOT
            # allowed to rewrite any visual content, style, character or story.
            camera_request = camera_repair_request(scene, anchor, style)

            def send_camera(attempt):
                check_stop()
                strict = ("\n\nครั้งก่อนตอบไม่ตรงรูปแบบ กรุณาตอบ JSON object เท่านั้น "
                          'เช่น {"camera":"medium_close","reason":"เห็นใบหน้าเล็ก"} '
                          "ห้ามใส่ข้อความอื่นหรือพรอมป์ใหม่.") if attempt > 1 else ""
                return gpt_text(camera_request + strict, image_path=image)

            reply = retry_structured_gpt_reply(
                send_camera, label="มุมกล้อง", attempts=3,
                valid=lambda obj: str(obj.get("camera") or "").strip().lower()
                in _CAMERA_REPAIR_LABELS,
                on_retry=show_json_retry)
            camera = str(reply["camera"]).strip().lower()
            if not apply_camera_only_refinement(scene, camera):
                log(f"ฉาก {index + 1}: มุมกล้องเดิมเหมาะแล้ว — ไม่เปลี่ยนพรอมป์หรือสไตล์")
                return old
            scene["camera_refine_reason"] = str(reply.get("reason") or "")[:300]
            scene["refine_count"] = scene.get("refine_count", 0) + 1
            save_project()
            return scene["prompt"]

        # No image was produced: preserve the original button's purpose of
        # repairing rejected prompts, rather than inventing a new visual style.
        ensure_bodies()
        repair_request = (
            "รูปนี้ยังสร้างไม่ผ่าน จงซ่อมเฉพาะข้อความที่ทำให้ผู้สร้างรูปปฏิเสธ "
            "โดยคงลักษณะภาพยนตร์ สไตล์ โทนสี แสงยุคสมัย องค์ประกอบ ตัวละคร ใบหน้า รูปร่าง ชุด "
            "สถานที่ เวลา เหตุการณ์ ตำแหน่งซ้ายขวา และความต่อเนื่องกับช็อตก่อนหลังเหมือนเดิมทุกอย่าง. "
            "ห้ามคิดคอนเซปต์ใหม่ ห้ามเปลี่ยนแนวเป็นการ์ตูน ห้ามสลับตัวละครหรือสถานที่. "
            "หากมุมเดิมเป็น Wide/Extreme Wide และช็อตมีตัวละคร ให้ปรับเป็น Medium Shot "
            "แต่ฉากวิวล้วนใช้มุมกว้างได้. "
            + SCOPE_RULE +
            "แก้เฉพาะความเสี่ยงที่อาจทำให้ GPT ไม่ยอมสร้างรูป เช่น ความรุนแรงให้เป็นนัยแทน "
            "หรือหลีกเลี่ยงภาพเด็กในสถานการณ์อันตรายโดยไม่เพิ่มเหตุการณ์ใหม่. "
            "ตอบ JSON เท่านั้น {\"prompt\":\"...\"}.\n"
            f"กฎภาพ/ตัวละครของเรื่อง (ต้องรักษา): {style}\n{anchor}\nprompt เดิม: {old}")
        reply = retry_structured_gpt_reply(
            lambda attempt: gpt_text(repair_request + (
                '\n\nตอบ JSON object เท่านั้น เช่น {"prompt":"พรอมป์ใหม่ที่รักษาตัวละครและสถานที่เดิม"} '
                "ไม่ต้องมีคำอธิบาย." if attempt > 1 else "")),
            label="ซ่อมพรอมป์ภาพ", attempts=3,
            valid=lambda obj: bool(str(obj.get("prompt") or "").strip()),
            on_retry=show_json_retry)
        new = str(reply["prompt"]).strip()
        # Refuse broad rewrites which remove known people or the original location.
        missing_names = [str(name) for name in scene.get("characters") or []
                         if str(name) in old and str(name) not in new]
        location = str(scene.get("location") or "").strip()
        if missing_names or (location and location in old and location not in new):
            raise RuntimeError("GPT เปลี่ยนตัวละครหรือสถานที่ — ไม่บันทึกพรอมป์ที่อาจทำให้เรื่องขาดความต่อเนื่อง")
        scene.setdefault("prompt_before_refine", old)
        scene["prompt"] = new
        enforce_face_safe_framing(scene)
        scene["refine_count"] = scene.get("refine_count", 0) + 1
        save_project()
        return scene["prompt"]

    def refine_selected():
        project = state["project"]
        selected = sorted(int(i) for i in table.selection())
        if not project or not selected:
            messagebox.showinfo("เล่าภาพ", "เลือกฉากในตารางก่อน (คลิกแถว กด Ctrl เพื่อเลือกหลายฉาก)", parent=page)
            return
        if state["busy"]:
            messagebox.showinfo("เล่าภาพ", "กำลังทำงานอยู่ — รอให้เสร็จ หรือกดหยุดก่อน", parent=page)
            return
        state["busy"], state["stop"] = True, False
        state.pop("last_error", None)
        state.pop("last_notice", None)
        for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
            state.pop(transient, None)

        def worker():
            done = []
            try:
                for i in selected:
                    set_manual_progress("กำลัง GPT ช่วยแก้",
                                        f"GPT กำลังตรวจมุมกล้อง/พรอมป์ ฉาก {i + 1}")
                    before = str(project["scenes"][i].get("prompt") or "").strip()
                    updated = refine_scene_prompt(i)
                    if updated != before:
                        log(f"ฉาก {i + 1} ปรับพรอมป์เฉพาะจุด: {updated}")
                        done.append(i)
                    else:
                        log(f"ฉาก {i + 1} ใช้พรอมป์เดิม — ไม่จำเป็นต้องสร้างภาพใหม่")
                if done:
                    state["last_notice"] = (
                        f"GPT แก้พรอมป์ {len(done)} ช็อตแล้ว · กำลังถามยืนยันก่อนสร้างภาพใหม่")
                else:
                    state["last_notice"] = "GPT ตรวจแล้ว ไม่จำเป็นต้องสร้างภาพใหม่"
            except Exception as exc:
                log(f"❌ GPT แก้ prompt ไม่สำเร็จ: {exc}")
            finally:
                state["busy"] = False
                ui(refresh_all)
            if done:
                def ask():
                    if messagebox.askyesno("เล่าภาพ", f"GPT ปรับพรอมป์แล้ว {len(done)} ฉาก โดยคงสไตล์และเรื่องเดิม (ดูได้ในตาราง/ดับเบิลคลิก)\nต้องการสร้างภาพใหม่ไหม? การสร้างใหม่อาจใช้เครดิต และคลิปเดิมยังไม่ถูกแก้", parent=page):
                        try:
                            for i in done:
                                backup = backup_image_before_gpt_refine_redraw(
                                    project["scenes"][i], state["folder"], i)
                                if backup:
                                    log(f"สำรองภาพต้นฉบับช็อต {i + 1} ก่อนสร้างใหม่: {Path(backup).name}")
                            save_project()
                        except OSError as exc:
                            messagebox.showerror("เล่าภาพ", f"สำรองภาพต้นฉบับไม่สำเร็จ — ยังไม่สร้างรูปใหม่: {exc}", parent=page)
                            return
                        regenerate_selected(done, ask=False)
                ui(ask)
        threading.Thread(target=worker, daemon=True).start()

    def gpt_image_problems(scenes):
        """One look by GPT at a numbered sheet of every scene (temporary chat, not the story history)."""
        story = (state["project"].get("context") or {}).get("story") or {}
        place = story.get("main_location") or ""
        total = sum(1 for s in scenes if s.get("image") and os.path.isfile(s["image"]))
        prompt = IMAGE_CHECK_PROMPT.format(total=total, abroad=f" — สถานที่หลักของเรื่อง: {place}" if place else "")
        # What each numbered panel should show, so GPT reads the sheet as a storyboard, panel by panel.
        prompt += "\n\nสิ่งที่แต่ละฉากต้องเป็น:\n" + "\n".join(
            f"SCENE {i + 1}: {(s.get('text') or '')[:90]}"
            + (f" | ตัวละคร: {', '.join(map(str, s.get('characters') or []))}" if s.get("characters") else "")
            for i, s in enumerate(scenes) if s.get("image") and os.path.isfile(s["image"]))
        body = {"model": "auto", "temporary_chat": True, "chatgpt_image_intercept": False, "messages": [{
            "role": "user", "content": [{"type": "text", "text": prompt},
                                        {"type": "image_url", "image_url": {"url": contact_sheet_data_url(scenes)}}]}]}
        def request_checked_sheet(attempt):
            check_stop()
            correction = ("\n\nโปรดตอบ JSON object ที่มี panels เป็นจำนวนแผงภาพที่เห็น "
                          "และ bad เป็นรายการปัญหาเท่านั้น ห้ามมีข้อความอื่น.") if attempt > 1 else ""
            body["messages"][0]["content"][0]["text"] = prompt + correction
            request = urllib.request.Request(
                g["_chatgpt_api_base"]() + "/chat/completions", data=json.dumps(body).encode("utf-8"),
                headers={"Authorization": "Bearer local-dev-key", "Content-Type": "application/json"},
                method="POST")
            data = queued_bridge(lambda: open_bridge(request))
            return str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")

        parsed = retry_structured_gpt_reply(
            request_checked_sheet, label="ตรวจรูปสตอรี่บอร์ด", attempts=3,
            valid=lambda result: int(result.get("panels") or 0) > 0,
            on_retry=lambda n, total, why: json_retry_notice(
                "ตรวจรูปสตอรี่บอร์ด", n, total, why))
        panels = int(parsed.get("panels") or 0)
        if panels <= 0:
            # GPT did not see the attached sheet (it once answered "all fine" with no picture attached).
            raise RuntimeError("GPT ไม่เห็นรูปสตอรี่บอร์ดที่แนบ — ไม่นับว่าผ่าน")
        found = {}
        for item in parsed.get("bad") or []:
            try:
                n = int(item.get("scene")) - 1
            except (TypeError, ValueError, AttributeError):
                continue
            if 0 <= n < len(scenes):
                found[n] = str(item.get("reason") or "GPT ตรวจว่าใช้ไม่ได้")[:80]
        return found

    def verify_images(rounds=3):
        """Repair demonstrably broken inputs without deleting completed frames or restarting the budget."""
        project = state["project"]
        scenes = project["scenes"]
        for round_no in range(1, rounds + 2):
            check_stop()
            set_progress("images", 1.0, f"ตรวจรูปทุกฉากก่อนตัดต่อ (รอบ {round_no})")
            problems = local_image_problems(scenes, project["aspect"])
            if not video_mode:
                try:
                    for i, reason in gpt_image_problems(scenes).items():
                        problems.setdefault(i, reason)
                except Exception as exc:
                    log(f"GPT ตรวจรูปไม่สำเร็จ ({str(exc)[:120]}) — ใช้ผลตรวจในเครื่องอย่างเดียว")
            for i, scene in enumerate(scenes):
                scene.pop("bad", None)
                if i in problems:
                    scene["bad"] = problems[i]
            save_project()
            ui(refresh_table)
            if not problems:
                project["images_verified"] = True
                save_project()
                log("✓ ตรวจรูปแล้ว ใช้ได้ทุกฉาก")
                try:
                    board = save_storyboard(scenes, Path(state["folder"]) / "storyboard_ทุกฉาก.jpg")
                    if board:
                        log(f"บันทึกรูปรวมทุกฉาก: {Path(board).name}")
                except Exception as exc:
                    log(f"ทำรูปรวมทุกฉากไม่สำเร็จ: {str(exc)[:120]}")
                return
            if round_no > rounds or any(scenes[i].get("auto_image_repair_count", 0) >= rounds for i in problems):
                break
            log("รูปที่ต้องเจนใหม่: " + ", ".join(f"ฉาก {i + 1} ({r})" for i, r in sorted(problems.items())))
            for i in problems:
                image = scenes[i].get("image")
                if image and os.path.isfile(image):
                    archive_scene_image(image)
                scenes[i]["auto_image_repair_count"] = scenes[i].get("auto_image_repair_count", 0) + 1
                scenes[i]["prompt"] = scenes[i].get("prompt", "") if "ภาพเดียวเต็มเฟรม" in scenes[i].get("prompt", "") else \
                    scenes[i].get("prompt", "") + " (ภาพเดียวเต็มเฟรม ไม่แบ่งช่อง ฉากแบบไทย)"
            save_project()  # Persist before submitting; resume never restarts automatic repair attempts.
            stage_images(sorted(problems))
        left = [i + 1 for i, s in enumerate(scenes) if s.get("bad")]
        raise RuntimeError(f"รูปฉาก {', '.join(map(str, left))} ยังมีปัญหาไฟล์หลังซ่อมอัตโนมัติ {rounds} ครั้ง — "
                           "เก็บภาพเดิมไว้แล้ว เลือกแก้เฉพาะฉากนี้ (กดทำต่อจะไม่เริ่มวงจรสร้างซ้ำ)")

    def relink_or_report_missing_clips(scenes, folder):
        """Before cutting: every shot needs a clip. Clips still in clips/ but no longer linked
        (e.g. after "redo from stage") can be used again if the user says so."""
        missing = [i for i, sc in enumerate(scenes) if not (sc.get("clip") and os.path.isfile(sc["clip"]))]
        if not missing:
            return
        clips_dir = folder / "clips"
        found = {}
        used = {os.path.normcase(os.path.abspath(str(sc["clip"]))) for sc in scenes if sc.get("clip")}
        for i in missing:
            for name in (f"clip_{i + 1:03d}_สโลว์.mp4", f"clip_{i + 1:03d}.mp4"):
                if os.path.normcase(os.path.abspath(str(clips_dir / name))) in used:
                    continue  # another shot's clip (numbers shift when a shot is added)
                if (clips_dir / name).is_file():
                    found[i] = clips_dir / name
                    break
        if found and ask_on_ui(
                "ใช้คลิปเดิมไหม?",
                f"ช็อต {', '.join(str(i + 1) for i in sorted(found))} ยังไม่ได้ผูกคลิปกับโปรเจกต์ "
                "แต่ยังมีไฟล์คลิปเดิมอยู่ในโฟลเดอร์ clips\n\nใช้คลิปเดิมเหล่านี้ตัดต่อไหม?\n"
                "(ตอบ 'ไม่' = หยุด แล้วกด ▶ ทำต่อ เพื่อเจนช็อตเหล่านี้ใหม่)"):
            for i, path in found.items():
                scenes[i]["clip"] = str(path)
                scenes[i]["clip_slow"] = path.stem.endswith("_สโลว์")
                for key in ("clip_review", "clip_use_until", "clip_use_from", "clip_cuts", "clip_error"):
                    scenes[i].pop(key, None)
            save_project()
            ui(refresh_table)
            log(f"ใช้คลิปเดิม: ช็อต {', '.join(str(i + 1) for i in sorted(found))}")
            missing = [i for i in missing if i not in found]
        if missing:
            raise RuntimeError(f"ยังไม่มีคลิปช็อต {', '.join(str(i + 1) for i in missing[:20])} — "
                               "กด ▶ ทำต่อ เพื่อเจนคลิปที่ขาดก่อน แล้วค่อยตัดต่อ")

    def stage_video(force=False):
        if not video_mode:
            render_narrate_cached(state["project"], state["folder"], ffmpeg_path(), force=force,
                                  log=log, progress=lambda f, msg: set_progress("video", f, msg), check_stop=check_stop)
            save_project()
            return
        # Merging consumes the completed clips; image review can regenerate paid assets.
        project, folder = state["project"], Path(state["folder"])
        # Single mandatory audio policy: original narration lossless + vetted effects only.
        # No UI choice. All AI-generated spoken voices are excluded by the classifier,
        # independent of which actors are visibly speaking in the video.
        project["clip_audio_policy"] = "lossless_narration_and_classifier_verified_sfx_only"
        project["clip_ambience"] = False
        save_project()
        log("เสียง: บรรยายต้นฉบับ ALAC lossless + เอฟเฟกต์จากช็อตที่เลือกและผ่านตัวกรองเสียงพูด/เพลง")
        # Give the user the numbered chooser immediately on entering the
        # video stage. The old synchronous 109-clip classifier scan could take
        # minutes before displaying anything and looked like a broken button.
        ffmpeg = ffmpeg_path()
        scenes = project["scenes"]
        duration = float(project["duration"])
        durations = segment_durations([s["start"] for s in scenes], duration)
        if video_mode:
            # Rendering requires a separate human Continue AFTER the effects
            # checkpoint. Selecting effects never authorizes the final merge.
            if not project.get("done", {}).get("effects") or "effect_selected_clips" not in project:
                raise RuntimeError("ต้องเลือกเสียงเอฟเฟกต์ก่อนตัดต่อ และกด ▶ ทำต่อด้วยตัวเอง")
            state["effect_review_pending"] = False
            project.pop("effect_review_pending", None)
            save_project()
        effect_selected_numbers = project.get("effect_selected_clips") if video_mode else None
        # Postprocess and clip relinking run only after the user confirms.
        finish_postprocess = state.get("_auto_video_postprocess_finalizer")
        if callable(finish_postprocess):
            finish_postprocess()
        width, height = (AUTO_VIDEO_SIZES.get(project["aspect"], AUTO_VIDEO_SIZES["16:9"]) if video_mode
                         else narrate_video_size(project))
        log(f"ส่งออกวิดีโอ {width}×{height}")
        if video_mode:
            relink_or_report_missing_clips(scenes, folder)
        work = folder / "_render"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        # Each shot runs on under the next one for as long as that transition lasts.
        kinds = [transition_into(scenes[i - 1] if i else None, s) for i, s in enumerate(scenes)]
        overlaps = [TRANSITIONS[kinds[i + 1]][1] for i in range(len(scenes) - 1)] + [0.0]
        lengths = [d + overlaps[i] for i, d in enumerate(durations)]
        encoder_label, encoder_args = video_encoder(ffmpeg)
        log(f"เข้ารหัสวิดีโอด้วย {encoder_label}")
        encode = [*encoder_args, "-pix_fmt", "yuv420p", "-r", str(FPS)]
        # Filters (zoom/pan, crossfade) run on the CPU: use at most half the
        # cores so the rest of the PC stays responsive.
        threads = str(max(2, (os.cpu_count() or 4) // 2))
        limit = ["-filter_threads", threads, "-filter_complex_threads", threads]

        def run(args):
            proc = subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *limit, *args],
                                  capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  creationflags=LOW_PRIORITY)
            if proc.returncode != 0:
                raise RuntimeError("FFmpeg: " + (proc.stderr or "").strip()[-500:])

        def render_one(i, scene, length):
            check_stop()
            frames = max(1, round(length * FPS))
            clip = work / f"clip_{i:04d}.mp4"
            if video_mode:
                source, fit = fitted_clip(scene, length, width, height)
                run(["-i", source, "-an", "-vf", fit, "-frames:v", str(frames), *encode, str(clip)])
            else:
                style = STYLES.get(project.get("style_mode") or "ปกติ", STYLES["ปกติ"])
                motion = "still" if style["still"] else scene.get("motion", "zoom_in")
                # The checkbox decides, whatever the style; a story never set uses its style's default.
                film_on = bool(project.get("film", style.get("film", False)))
                if style.get("zoom_only"):
                    motion = ("zoom_in", "zoom_out")[i % 2]  # in, out, in, out … at the same slow speed
                run(["-i", scene["image"], "-vf", zoompan_filter(motion, frames, width, height,
                                                                 steady=bool(style.get("zoom_only")),
                                                                 film=film_on),
                     "-frames:v", str(frames), *encode, str(clip)])
                if film_on:
                    # The pictures with the same film look, for posting as stills (originals stay clean
                    # because they are also the references for later shots).
                    film_dir = Path(state["folder"]) / "ภาพฟิล์ม"
                    film_dir.mkdir(exist_ok=True)
                    run(["-i", scene["image"], "-vf", FILM_LOOK.replace("eval=frame:", "") + ",format=yuvj420p",
                         "-frames:v", "1", "-q:v", "2", str(film_dir / f"scene_{i + 1:03d}.jpg")])
            return clip

        # The zoom/pan filter uses one core per scene: render a few scenes at
        # once (about a third of the cores, low priority) instead of one.
        from concurrent.futures import ThreadPoolExecutor
        workers = min(2, max(1, (os.cpu_count() or 4) // 3))
        done_count = [0]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(render_one, i, scene, length) for i, (scene, length) in enumerate(zip(scenes, lengths))]
            for future in futures:
                future.result()
                done_count[0] += 1
                set_progress("video", 0.75 * done_count[0] / len(scenes), f"ทำภาพเคลื่อนไหว {done_count[0]}/{len(scenes)}")
        clips = [(work / f"clip_{i:04d}.mp4", length) for i, length in enumerate(lengths)]

        # Crossfade in groups of 20, then crossfade the groups together.
        def crossfade(items, out, item_kinds):
            graph, total = xfade_graph([length for _c, length in items], kinds=item_kinds)
            args = []
            for clip, _length in items:
                args += ["-i", str(clip)]
            run([*args, "-filter_complex", graph, "-map", "[vout]", *encode, str(out)])
            return out, total

        set_progress("video", 0.8, "ต่อภาพแบบจางซ้อน / มืดลงเปลี่ยนฉาก ...")
        starts = list(range(0, len(clips), 20))
        groups = [crossfade(clips[k:k + 20], work / f"group_{k:04d}.mp4", kinds[k:k + 20]) for k in starts]
        check_stop()
        picture, _total = (crossfade(groups, work / "picture.mp4", [kinds[k] for k in starts])
                           if len(groups) > 1 else groups[0])

        set_progress("video", 0.92, "ใส่เสียงบรรยาย" + (" และซับไตเติล" if project.get("subtitles") else "") + " ...")
        final = folder / f"{safe_name(Path(project['script']).stem)}_{work_dir_name}_{time.strftime('%Y%m%d-%H%M')}.mp4"
        from snapgen_audio_sfx import build_effect_track, lossless_audio_args, verify_original_pcm
        effect_track, effect_audit = build_effect_track(
            ffmpeg, scenes, durations, duration, work, log=log, check_stop=check_stop,
            selected_scene_numbers=effect_selected_numbers)
        project["last_sfx_audit"] = effect_audit
        audio_inputs, mux_args = lossless_audio_args(project["audio"], effect_track)
        if project.get("subtitles"):
            segments = json.loads((folder / "transcript.json").read_text(encoding="utf-8"))
            (work / "subs.ass").write_text(build_ass(segments, width, height), encoding="utf-8")
            fonts = Path(__file__).resolve().parent.parent / "assets" / "fonts"
            if fonts.is_dir():
                shutil.copytree(fonts, work / "fonts", dirs_exist_ok=True)
            # Subtitle filtering requires video encoding instead of stream copy.
            # Remove the pair -c:v copy from the lossless-audio mux arguments.
            mux_encoded = list(mux_args)
            video_copy_pos = mux_encoded.index("-c:v")
            if mux_encoded[video_copy_pos + 1] != "copy":
                raise RuntimeError("Unexpected audio mux video codec mode")
            del mux_encoded[video_copy_pos:video_copy_pos + 2]
            proc = subprocess.run(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *limit,
                 "-i", str(picture), *audio_inputs,
                 "-vf", "ass=subs.ass:fontsdir=fonts", *encode,
                 *mux_encoded, str(final)],
                cwd=str(work), capture_output=True, text=True,
                encoding="utf-8", errors="replace", creationflags=LOW_PRIORITY)
            if proc.returncode != 0:
                raise RuntimeError("FFmpeg ซับไตเติล: " + (proc.stderr or "").strip()[-500:])
        else:
            run(["-i", str(picture), *audio_inputs, *mux_args, str(final)])
        # Verify losslessness against the source WAV samples, never against an AI clip.
        original_audio_index = 1 if effect_track is not None else 0
        report = verify_original_pcm(ffmpeg, project["audio"], final,
                                     track_index=original_audio_index)
        project["audio_source_unmodified"] = True
        project["audio_output_codec"] = "ALAC lossless 48000Hz stereo"
        project["last_audio_verification"] = report
        save_project()
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(folder / "_preview", ignore_errors=True)
        project["last_video"] = str(final)
        project["last_video_size"] = [width, height]
        log(f"✓ วิดีโอเสร็จ: {final}")

    def stage_covers():
        """Optional artwork stage, never gated by final video render."""
        if not video_mode:
            return
        from snapgen_auto_covers import (
            COVER_COUNT, COVER_RULES_VERSION, cover_brief, cover_design_request,
            cover_reference_files, save_cover_only, validate_designs,
        )
        project = state["project"]
        folder = Path(state["folder"])
        out_dir = folder / "หน้าปก"
        source_dir = out_dir / "_sources"
        source_dir.mkdir(parents=True, exist_ok=True)
        refs = cover_reference_files(project, folder)
        if not refs:
            raise RuntimeError("ยังไม่มีรูปเรฟตัวละครช่วงต้น–กลางเรื่อง")
        designs = project.get("cover_designs")
        if (project.get("cover_design_version") != COVER_RULES_VERSION
                or not isinstance(designs, list) or len(designs) != COVER_COUNT):
            check_stop()
            set_manual_progress("สร้างหน้าปก", "GPT อ่านต้น–กลางเรื่องเพื่อออกแบบภาพปกไม่สปอยล์")
            designs = validate_designs(gpt_look(cover_design_request(
                cover_brief(project, folder, story_script()))))
            project["cover_designs"] = designs
            project["cover_design_version"] = COVER_RULES_VERSION
            save_project()
        old_stage = state.get("active_image_stage")
        state["active_image_stage"] = "covers"
        try:
            sources = project.setdefault("cover_image_sources", {})
            source_versions = project.setdefault("cover_source_versions", {})
            outputs = project.setdefault("cover_images", {})
            output_versions = project.setdefault("cover_image_versions", {})
            for i, concept in enumerate(designs, 1):
                check_stop()
                key = str(i)
                picture = out_dir / f"cover_{i:02d}.jpg"
                if (output_versions.get(key) == COVER_RULES_VERSION
                        and str(outputs.get(key) or "") == str(picture)
                        and picture.is_file() and picture.stat().st_size > 20_000):
                    log(f"✓ ภาพปก {i}/{COVER_COUNT}: มีอยู่แล้ว ไม่ส่งซ้ำ")
                    continue
                set_manual_progress("สร้างหน้าปก", f"สร้างภาพปก {i}/{COVER_COUNT} · ไม่มีข้อความ")
                src = Path(str(sources.get(key) or "")) if source_versions.get(key) == COVER_RULES_VERSION else None
                if src is None or not src.is_file():
                    prompt = (
                        f"{concept}\n\n"
                        "Photorealistic cinematic Thai live-action promotional art, landscape 16:9. "
                        "Unusually captivating expressive movie-poster photography, strong focal point, "
                        "rich complementary colors, dramatic cinematic light, authentic emotion, not bland. "
                        "EVERY VISIBLE CHARACTER must have BOTH EYES OPEN, fully visible eyes, "
                        "natural direct gaze, no sleeping, blinking, closed or hidden eyes. "
                        "Illustrate ONLY exciting events from the EARLY or MIDDLE of the supplied story. "
                        "Absolutely NEVER depict the ending, resolution, climax outcome, final transformation, "
                        "final fate or last scenes. Do not reveal secrets, no spoilers. "
                        "NO TEXT, NO TITLE, NO LETTERS, NO LABELS, NO LOGO, NO WATERMARK, NO TYPOGRAPHY. "
                        "DISTANT FULL-BODY COMPOSITION IS MANDATORY and OVERRIDES all conflicting concept and reference framing: use ONLY an extreme wide shot or long shot, camera physically far back. Show the entire bodies head to toe, with visible floor beneath feet and generous headroom. The tallest person occupies only 25–40% of image height, hard maximum 45%; no foreground people, knee-up, waist-up, portrait or medium shots, no body cropped by any edge. Environment dominates at least 70% of the canvas. Cluster the small characters off-center, with approximately 40% of image width on one side as quiet atmospheric title space. Keep all faces and key action outside title space. Do not render text. Before returning the image, check scale and zoom out if any person is taller than 45% of the frame. "
                        "Match the character identity, faces and costumes of the original reference sheets; "
                        "no invented people, duplicate characters or extra skin markings."
                    )
                    result = make_image(prompt, refs[:4], source_dir,
                                        f"cover_{i:02d}_plain_v4", "16:9",
                                        identity=False, fresh_chat=True)
                    src = Path(str(result))
                    if not src.is_file():
                        raise RuntimeError(f"ไม่พบไฟล์ภาพปก {i} หลังสร้าง")
                    sources[key] = str(src)
                    source_versions[key] = COVER_RULES_VERSION
                    save_project()
                save_cover_only(src, picture)
                outputs[key] = str(picture)
                output_versions[key] = COVER_RULES_VERSION
                save_project()
                log(f"✓ ภาพปก {i}/{COVER_COUNT}: {picture.name} · ไม่มีข้อความ")
            if sum(bool(output_versions.get(str(i)) == COVER_RULES_VERSION
                        and Path(str(outputs.get(str(i)) or "")).is_file())
                   for i in range(1, COVER_COUNT + 1)) != COVER_COUNT:
                raise RuntimeError("หน้าปกยังไม่ครบ 5 รูป")
            set_manual_progress("สร้างหน้าปก", "ภาพปกเปล่าครบ 5 รูป")
        finally:
            if old_stage is None:
                state.pop("active_image_stage", None)
            else:
                state["active_image_stage"] = old_stage

    def start_covers_only():
        """Manual red cover button: no automatic video steps or forced merge."""
        if not video_mode or state["busy"]:
            return
        project = state.get("project") or {}
        if not project.get("script") or not state.get("folder"):
            messagebox.showinfo("สร้างหน้าปก", "เปิดโปรเจกต์ที่มีบทก่อน", parent=page)
            return
        state["busy"], state["stop"] = True, False
        state.pop("last_error", None)
        state["auto_yes"] = True
        start_btn.config(state="disabled")
        set_manual_progress("สร้างหน้าปก", "เตรียมสร้างภาพหน้าปกเปล่า 5 รูป")
        log("▶ สร้างหน้าปกแยกจากการตัดต่อและทำวิดีโอ")
        def worker():
            try:
                stage_covers()
                project.setdefault("done", {})["covers"] = True
                save_project()
                log("✓ หน้าปกเปล่าครบ 5 รูป · โฟลเดอร์ หน้าปก")
            except Stopped:
                log("⏸ หยุดสร้างหน้าปก · ไฟล์ที่เสร็จแล้วอยู่ในโฟลเดอร์")
            except Exception as exc:
                state["last_error"] = str(exc)
                log(f"❌ สร้างหน้าปก: {exc}")
                ui(detail_var.set, str(exc)[:230])
            finally:
                save_project()
                state["busy"] = False
                state.pop("auto_yes", None)
                ui(lambda: start_btn.config(state="normal", text="▶ ทำต่อ"))
                ui(refresh_all)
        threading.Thread(target=worker, daemon=True).start()

    def update_preview():
        """Video mode, after each clip: clips made so far from shot 1 + their narration → a watchable MP4.

        Each fitted clip is rendered once and kept; joining them is a stream
        copy, so this takes seconds. Plain cuts here; the final video crossfades.
        """
        if video_mode:
            return  # Merge only when explicitly requested; keep shot edits independent.
        project, folder = state["project"], Path(state["folder"])
        scenes = project["scenes"]
        ready = 0
        while ready < len(scenes) and scenes[ready].get("clip") and os.path.isfile(scenes[ready]["clip"]):
            ready += 1
        if not ready:
            return
        ffmpeg = ffmpeg_path()
        width, height = (AUTO_VIDEO_SIZES if video_mode else SIZES).get(project.get("aspect"), (AUTO_VIDEO_SIZES if video_mode else SIZES)["16:9"])
        lengths = segment_durations([s["start"] for s in scenes], float(project["duration"]))
        encode = [*video_encoder(ffmpeg)[1], "-pix_fmt", "yuv420p", "-r", str(FPS)]
        work = folder / "_preview"
        work.mkdir(exist_ok=True)

        def run(args):
            proc = subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *args], cwd=str(work),
                                  capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  creationflags=LOW_PRIORITY)
            if proc.returncode != 0:
                raise RuntimeError("FFmpeg: " + (proc.stderr or "").strip()[-300:])

        names = []
        for i in range(ready):
            source = scenes[i]["clip"]
            part, stamp = work / f"part_{i:04d}.mp4", work / f"part_{i:04d}.key"
            key = (f"{source}|{os.path.getmtime(source)}|{lengths[i]}|{width}x{height}"
                   f"|{scenes[i].get('clip_use_until')}")
            if not (part.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8") == key):
                run(["-i", source, "-an", "-vf", fitted_clip(scenes[i], lengths[i], width, height)[1],
                     "-frames:v", str(max(1, round(lengths[i] * FPS))), *encode, part.name])
                stamp.write_text(key, encoding="utf-8")
            names.append(part.name)
        (work / "list.txt").write_text("".join(f"file '{n}'\n" for n in names), encoding="utf-8")
        out = folder / f"ตัวอย่าง_ถึงช็อต_{ready:03d}.mp4"
        run(["-f", "concat", "-safe", "0", "-i", "list.txt", "-i", project["audio"], "-t", f"{sum(lengths[:ready]):.3f}",
             "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
             str(out)])
        for old in folder.glob("ตัวอย่าง_ถึงช็อต_*.mp4"):
            if old != out:
                try:
                    old.unlink()
                except OSError:
                    pass  # open in a player: leave it
        project["last_video"] = str(out)
        log(f"▶ ตัวอย่างถึงช็อต {ready}/{len(scenes)} ({fmt_time(sum(lengths[:ready]))}) — กด 'เปิดวิดีโอ' ดูได้")

    def run_on_ui(fn):
        """Run fn on the Tk thread and return its result to this worker."""
        result, event = {}, threading.Event()

        def call():
            try:
                result["value"] = fn()
            except Exception as exc:
                result["error"] = exc
            finally:
                event.set()
        root.after(0, call)
        event.wait()
        if "error" in result:
            raise result["error"]
        return result.get("value")

    def video_output_dir() -> Path:
        value = runtime.get("EXPORT_VIDEO") or g.get("EXPORT_VIDEO")
        return Path(str(value)) if value else export_root() / "video"

    def set_slot_config(cfg, model, duration, aspect, resolution=None):
        """Set the Slot's model, length and picture shape (Tk thread).

        Changing the model makes the Slot queue an idle reset of its shape to
        'อัตโนมัติ'; run that first so it cannot overwrite the shape set here
        (grok-lower rejects 'อัตโนมัติ' as an aspect ratio).
        """
        if str(cfg["model"].get() or "").strip() != model:
            cfg["model"].set(model)
            page.update_idletasks()
        cfg["duration"].set(duration)
        cfg["aspect"].set(aspect)
        if resolution and hasattr(cfg.get("resolution"), "set"):
            cfg["resolution"].set(resolution)

    def motion_items(indices):
        scenes = state["project"]["scenes"]
        items = []
        for i in indices:
            scene = scenes[i]
            bodies, _forbid = shot_bodies(scene)
            items.append({
                "shot": i + 1, "seconds": scene.get("clip_seconds") or scene.get("shot_seconds"),
                "line": scene.get("text"), "characters": who_in(scene),
                "before": str(scenes[i - 1].get("video_prompt") or scenes[i - 1].get("prompt") or "")[:220] if i > 0 else "",
                "after": str(scenes[i + 1].get("prompt") or "")[:220] if i + 1 < len(scenes) else "",
                "planned": scene.get("video_prompt_planned") or scene.get("video_prompt") or "",
                "continuity": scene.get("continuity"),
                "dialogue": (f"{scene['dialogue']} พูดว่า “{scene.get('line', '')}” {speech_note(scene)}".strip()
                             if scene.get("dialogue") else ""),
                "bodies": bodies, "notes": "; ".join(scene.get("fix_notes") or [])})
        return items

    def use_planned_motion(indices, exc):
        """Use the planned prompts after an explicit GPT delivery failure; never mark them visually checked."""
        if not video_mode or not any(marker in str(exc).lower() for marker in (
                "no assistant text came back", "no message reached the chat", "chatgpt page did not answer",
                "chrome did not finish the chatgpt job in time",
                "chatgpt job waited too long in the queue and was not sent",
                "chatgpt took longer than 12 minutes",
                "chatgpt response timed out after 3 minutes")):
            return False
        scenes = state["project"]["scenes"]
        if any(not str(scenes[i].get("video_prompt") or "").strip() for i in indices):
            return False
        if not state.get("motion_planned_only"):
            timed_out = gpt_relay_timed_out(exc)
            if not timed_out and not ask_on_ui("GPT Web ไม่ตอบ — ใช้พรอมต์เดิมไหม?",
                    "GPT Web ไม่ส่งคำตอบกลับมา แต่ช็อตที่เหลือมีพรอมต์วิดีโอจากแผนอยู่แล้ว\n\n"
                    "ใช้พรอมต์เหล่านั้นต่อในรอบนี้ โดยข้ามการเขียนและตรวจคำสั่งด้วย GPT Web ไหม?\n"
                    "ยังไม่ได้ตรวจว่าคำสั่งตรงกับรูปจริง คุณควรตรวจรูปและคำสั่งก่อน\n"
                    "โปรแกรมยังตรวจรอยตัดคลิปในเครื่องตามเดิม และการสร้างคลิปยังใช้เครดิตตามปกติ\n\n"
                    "กดไม่ใช่เพื่อหยุดเก็บงานไว้ รอ GPT Web กลับมาใช้งานได้"):
                raise Stopped()
            check_stop()
            state["motion_planned_only"] = True
            state["motion_text_only"] = True
            if timed_out:
                log("⏳ GPT ไม่ตอบภายในเวลาจำกัด — ใช้พรอมต์วิดีโอที่วางแผนไว้กับรูปที่มีต่ออัตโนมัติ; ไม่ส่งคำขอ GPT ซ้ำ")
            else:
                log("ใช้พรอมต์วิดีโอเดิมตามที่ยืนยันเฉพาะรอบนี้ — ไม่ได้ตรวจรูป/คำสั่งด้วย GPT Web; ตรวจคลิปในเครื่อง")
        return True

    def stage_motion(indices=None, force=False, *, prepared=False, lookahead=False):
        """After the pictures: GPT looks at each finished first frame with the script and writes its video prompt.

        A shot is written again only when its picture changed since (or never had one).
        The planning-time prompt is kept as video_prompt_planned.
        """
        project = state["project"]
        scenes = project["scenes"]
        pool = indices if indices is not None else [
            i for i, sc in enumerate(scenes) if not (sc.get("clip") and os.path.isfile(sc["clip"]))]
        todo = [i for i in pool if scenes[i].get("image") and os.path.isfile(scenes[i]["image"])
                and not (not force and operator_visual_review_valid(scenes[i]))
                and (force or scenes[i].get("motion_image") != file_digest(scenes[i]["image"]))]
        if not todo:
            return
        # Local recovery: saved prompts only; never claim visual GPT review.
        if not force and all(str(scenes[i].get("video_prompt") or "").strip() for i in todo):
            state["motion_planned_only"] = True
            state["motion_text_only"] = True
            log("Using saved video prompts; skipping unavailable GPT review without resubmitting.")
            return
        if state.get("motion_planned_only") and use_planned_motion(todo, "no assistant text came back"):
            return
        if not prepared:
            ensure_story_in_history()
            ensure_continuity()
            ensure_bodies()
            assign_clips(scenes, float(project["duration"]), economy_on())
            apply_selected_video_model(project)
        era = ((project.get("context") or {}).get("story") or {}).get("era") or "-"
        horror = project.get("style_mode") == "เรื่องผี"
        batches = [todo[k:k + MOTION_BATCH] for k in range(0, len(todo), MOTION_BATCH)]
        for b, batch in enumerate(batches, 1):
            check_stop()
            shots = ", ".join(str(i + 1) for i in batch)
            if lookahead:
                set_progress("clips", state.get("clip_fraction", 0),
                             f"{state.get('clip_label', '')} · เตรียมพรอมต์ช็อต {shots}")
            else:
                set_progress("motion", (b - 1) / len(batches),
                             f"GPT ดูรูปและบท เขียนพรอมต์วิดีโอ {b}/{len(batches)} (ช็อต {shots})")
            request = motion_request(motion_items(batch), era, horror)
            reply = None
            if not state.get("motion_text_only"):
                content = [{"type": "text", "text": request}]
                content += [{"type": "image_url", "image_url": {"url": image_data_url(scenes[i]["image"])}} for i in batch]
                try:
                    # Through with_retries: a lost story chat (404) is rebuilt first and the pictures are sent
                    # again, instead of writing every video prompt of the run without looking at the pictures.
                    reply = with_retries(f"พรอมต์วิดีโอ (ดูรูป) ช็อต {shots}",
                                         lambda content=content: parse_json_reply(chat(content)))
                except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                    raise
                except Exception as exc:
                    if is_prompt_too_long_error(exc):
                        request = compact_motion_request(motion_items(batch), era, horror)
                        log(f"GPT ปฏิเสธพรอมต์วิดีโอช็อต {shots} ว่ายาวเกินไป — "
                            f"ย่อเหลือ {len(request)} ตัวอักษรแล้วส่งพร้อมรูปเดิมอีกครั้ง")
                        try:
                            compact_content = [{"type": "text", "text": request}]
                            compact_content += [
                                {"type": "image_url", "image_url": {"url": image_data_url(scenes[i]["image"])}}
                                for i in batch
                            ]
                            reply = parse_json_reply(chat(compact_content))
                        except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                            raise
                        except Exception as retry_exc:
                            exc = retry_exc
                    if reply is None:
                        # Pictures could not be sent: for the rest of this run write from the script and image prompt.
                        if gpt_relay_timed_out(exc):
                            if use_planned_motion(todo, exc):
                                return
                            raise exc
                        state["motion_text_only"] = True
                        if force:
                            if use_planned_motion(todo, exc):
                                return
                            # A re-look only to describe the picture: without the picture keep the prompt
                            # already written from it rather than rewriting it from planning text.
                            log(f"ส่งรูปให้ GPT ดูไม่ได้ ({str(exc)[:120]}) — ใช้พรอมต์วิดีโอเดิมของช็อต {shots}")
                            continue
                        log(f"ส่งรูปให้ GPT ดูไม่ได้ ({str(exc)[:120]}) — เขียนพรอมต์วิดีโอจากบทและคำสั่งรูปแทน")
            if reply is None:
                text = request + "\n\n(ไม่มีรูปแนบ: ภาพแรกของแต่ละช็อตคือ) " + " | ".join(
                    f"ช็อต {i + 1}: {str(scenes[i].get('prompt') or '')[:300]}" for i in batch)
                try:
                    reply = with_retries(f"พรอมต์วิดีโอ ช็อต {shots}", lambda text=text: parse_json_reply(chat(text)))
                except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                    raise
                except Exception as exc:
                    if use_planned_motion([i for remaining in batches[b - 1:] for i in remaining], exc):
                        return
                    raise
            items = [item for item in reply.get("shots") or [] if isinstance(item, dict)]
            for item in items:
                try:
                    i = batch[0] if len(batch) == 1 else int(item.get("shot")) - 1  # one picture: no numbering to get wrong
                except (TypeError, ValueError, AttributeError):
                    continue
                prompt = str(item.get("video_prompt") or "").strip()
                if i not in batch or not prompt:
                    continue
                with state["lock"]:
                    scene = scenes[i]
                    scene.setdefault("video_prompt_planned", scene.get("video_prompt") or "")
                    scene["sound_effects"] = str(item.get("sound_effects") or scene.get("sound_effects") or "").strip()
                    scene["video_prompt"] = with_video_audio(prompt, scene)
                    scene["anatomy"] = str(item.get("anatomy") or "").strip()
                    scene["forbid"] = merge_forbid(scene.get("forbid"), item.get("negative"), item.get("forbid"))
                    # What GPT saw in the real first frame: the checker compares the request against it.
                    scene["seen"] = str(item.get("seen") or "").strip() if not state.get("motion_text_only") else ""
                    if not state.get("motion_text_only"):
                        scene["has_people"] = item.get("has_people") if isinstance(item.get("has_people"), bool) else None
                        if item.get("shot_type") in ("scenery", "character", "action"):
                            scene["shot_type"] = item["shot_type"]
                    scene["motion_image"] = file_digest(scene["image"])
            missed = [i + 1 for i in batch if scenes[i].get("motion_image") != file_digest(scenes[i]["image"])]
            if missed:
                log(f"พรอมต์วิดีโอ: GPT ไม่ได้ส่งช็อต {', '.join(map(str, missed))} — ใช้พรอมต์จากแผนเดิม")
            if not prepared:
                apply_selected_video_model(project)
            save_project()
            ui(refresh_table)
        log(f"✓ พรอมต์วิดีโอจากรูปจริง + บท: {len(todo)} ช็อต")

    def clip_prompt(scene) -> str:
        """Everything the AI video model receives for one shot, in the order it reads it."""
        prompt, size_note = reconcile_video_prompt(scene)
        if size_note:
            log(f"⚠ {size_note}")
        bodies, body_forbid = shot_bodies(scene)
        # The body sheet always (GPT's per-shot summary may leave someone out), then what GPT saw in this frame.
        note = str(scene.get("clip_anatomy") if scene.get("clip_anatomy") is not None else scene.get("anatomy") or "")
        anatomy = "; ".join(x for x in (bodies, f"ในช็อตนี้: {note}" if note and note[:40] not in bodies else "") if x)
        if anatomy:  # stated early: video models weigh the opening words most
            prompt = f"ร่างกายที่ต้องคงไว้ตลอดคลิป: {anatomy}\n{prompt}"
        # Speech is stated at the top of every request, both ways: video models weigh the opening lines most.
        should_speak = bool(scene.get("dialogue")) and not scene.get("clip_no_dialogue")
        speech = (f"[บทพูด] มีบทพูด: {scene['dialogue']} พูดว่า “{scene.get('line', '')}” ขยับปากพูดด้วยความเร็วปกติ "
                  + (speech_note(scene) + " " if speech_note(scene) else "")
                  + "คนอื่นในเฟรมไม่พูด" if should_speak else f"[บทพูด] {NO_TALK_LINE}")
        # The user's 🛠 fix of this shot ("it walked into the house by itself") is its own section, read first:
        # never mixed into the shot's main forbidden list. Whoever the fix keeps from leaving their spot is
        # told positively to stay in place (naming the walk only invites it).
        fix_forbid = str(scene.get("fix_forbid") or "")
        names = [str(c) for c in scene.get("characters") or []]
        planned = " ".join(str(scene.get(k) or "") for k in ("prompt", "video_prompt_planned"))
        rooted = [n for n in names if any(n in item and any(w in item for w in STAY_WORDS)
                                          for item in fix_forbid.split(","))
                  and not any(f"{n}{gap}{w}" in planned for gap in ("", " ") for w in ("เดิน", "ก้าว", "วิ่ง"))]
        if rooted:
            who = ", ".join(rooted)
            prompt = (f"[อยู่กับที่] {who} อยู่ตรงตำแหน่งเดิมในภาพแรกตลอดทั้งคลิป เท้าทั้งสองแนบพื้นที่เดิม "
                      "ขยับได้แค่ศีรษะ มือ ลมหายใจ และสีหน้า "
                      f"({who}: stays planted on the same spot for the whole clip, both feet fixed on the ground; "
                      "only head, hands, breathing and face move)\n" + prompt)
        if fix_forbid:
            notes = " / ".join(str(n) for n in (scene.get("fix_notes") or [])[-3:])
            prompt = ("[แก้ปัญหาของช็อตนี้] " + (f"คลิปก่อนหน้ามีปัญหา: {notes} — " if notes else "")
                      + f"ครั้งนี้ห้ามเด็ดขาด: {fix_forbid}\n" + prompt)
        prompt = ONE_SHOT_RULE + "\n" + speech + "\n" + prompt
        prompt += "\nไม่มีตัวหนังสือในภาพ ตัวละครหน้าตาเหมือนในภาพเริ่มต้นตลอดคลิป"
        opening = str(scene.get("video_prompt") or scene.get("prompt") or "")
        if any(word in opening for word in BACK_TURNED_WORDS):
            prompt += ("\nคนที่หันหลังให้กล้องในภาพเริ่มต้นต้องหันหลังตลอดคลิป ห้ามหันหน้ามาทางกล้อง "
                       "(keep anyone seen from behind facing away for the whole clip; never turn them toward the camera)")
        prompt += "\nภาพสมจริงแบบภาพยนตร์ไลฟ์แอ็กชัน ไม่ใช่การ์ตูนหรืออนิเมะ"
        continuity = scene.get("clip_continuity") if scene.get("clip_continuity") is not None else scene.get("continuity")
        if continuity:  # wounds, blood, wet, transformed ... carried from earlier shots
            prompt += f"\nความต่อเนื่อง (สภาพที่เห็นบนตัว คงไว้ตลอดคลิป): {continuity}"
        # Negative prompt: this shot's (GPT + 🛠 problems seen) + each body's + what AI video always breaks.
        silent = "" if should_speak else NO_TALK_NEGATIVE
        turned = "คนที่หันหลังหันหน้ามาทางกล้อง" if any(word in opening for word in BACK_TURNED_WORDS) else ""
        main = compact_forbid(scene.get("forbid"), body_forbid, silent, turned, VIDEO_NEGATIVE)
        prompt += "\nNegative — ห้ามปรากฏเด็ดขาดตลอดทั้งคลิป: " + merge_forbid(fix_forbid, main)
        return with_video_audio(prompt, scene)

    def gpt_look(text: str, images=()) -> dict:
        """Temporary-chat GPT visual QC, retrying *only completed* invalid JSON replies."""
        def send(attempt):
            check_stop()
            correction = ("\n\nคำตอบก่อนหน้านี้ไม่ใช่ JSON ที่ใช้ได้ "
                          "ตอบ JSON object ตามรูปแบบที่ขอเท่านั้น ห้ามมีข้อความอื่น.") if attempt > 1 else ""
            content = [{"type": "text", "text": text + correction}] + [
                {"type": "image_url", "image_url": {"url": url}} for url in images if url]
            body = {"model": "auto", "temporary_chat": True, "chatgpt_image_intercept": False,
                    "messages": [{"role": "user", "content": content}]}
            request = urllib.request.Request(
                g["_chatgpt_api_base"]() + "/chat/completions", data=json.dumps(body).encode("utf-8"),
                headers={"Authorization": "Bearer local-dev-key", "Content-Type": "application/json"},
                method="POST")
            data = queued_bridge(lambda: open_bridge(request))
            return str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")

        return retry_structured_gpt_reply(
            send, label="ตรวจคลิป", attempts=3,
            on_retry=lambda n, total, why: json_retry_notice("ตรวจคลิป", n, total, why))

    def review_clip_prompt(scene, index):
        """Checker 1, before credits: a separate GPT reads the whole request + the start frame and passes or fixes it."""
        if state.get("motion_planned_only"):
            # Only an explicit, current-run user consent can bypass GPT when unavailable.
            return
        if scene.get("manual_video_prompt_key") and scene["manual_video_prompt_key"] == operator_visual_review_key(scene):
            log(f"✓ ช็อต {index + 1}: ใช้พรอมต์วิดีโอที่ผู้ใช้ยืนยัน — ไม่ส่ง GPT ตรวจหรือแก้ซ้ำ")
            return
        if operator_visual_review_valid(scene):
            log(f"✓ ช็อต {index + 1}: AI Operator ตรวจภาพแรกและพรอมป์แล้ว — ไม่ต้องส่ง GPT ซ้ำ")
            return
        import hashlib
        key = hashlib.md5((clip_prompt(scene) + str(scene.get("image"))).encode("utf-8")).hexdigest()
        if (scene.get("prompt_review") or {}).get("key") == key and (scene.get("prompt_review") or {}).get("pass") is True:
            return
        passed = False
        problems = []
        english = ""
        for attempt in (1, 2, 3):
            check_stop()
            set_progress("clips", state.get("clip_fraction", 0), f"ผู้ตรวจ GPT ตรวจคำสั่งช็อต {index + 1} (รอบ {attempt})")
            try:
                # Text only: every attached picture uses ChatGPT's file-upload quota (80 per few hours),
                # which the story's own pictures need.
                # Only a description written by someone who looked at the picture counts as the real frame.
                # The planning text is not: trusting it once removed a correct "seen from behind" (shot 33).
                seen = (f"\nภาพเริ่มต้นจริง (บรรยายโดยผู้ที่ดูรูปนี้แล้ว): {scene['seen']}" if scene.get("seen")
                        else "\nภาพเริ่มต้นจริง: ไม่มีคำบรรยายจากผู้ดูรูป — ข้ามข้อ 0 และห้ามลบหรือเปลี่ยนรายละเอียดใน [เปิดภาพ] "
                             "(ทิศที่หันหน้า/หันหลัง ตำแหน่ง สิ่งที่ถือ) เพราะ [เปิดภาพ] เขียนโดยผู้ที่ดูรูปจริงแล้ว")
                fixes = " / ".join(str(n) for n in scene.get("fix_notes") or [])
                reported = (f"\nปัญหาที่ผู้ใช้เคยแจ้งของช็อตนี้ (ต้องแก้ให้หาย): {fixes}"
                            + (f" — ห้ามเด็ดขาด: {scene['fix_forbid']}" if scene.get("fix_forbid") else "")) if fixes else ""
                question = PROMPT_CHECK.format(seconds=scene.get("clip_seconds") or "",
                                               anchor=story_anchor(index) + seen + reported, request=clip_prompt(scene))
                try:
                    reply = gpt_look(question)
                except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                    raise
                except Exception as first:
                    # A ChatGPT hiccup (page reloading, a busy tab) is common: one more try before giving up.
                    text = first.read().decode("utf-8", errors="replace") if hasattr(first, "read") else str(first)
                    log(f"ผู้ตรวจคำสั่งช็อต {index + 1} ขัดข้อง ({error_reason(text)}) — ลองอีกครั้ง")
                    time.sleep(15)
                    check_stop()
                    reply = gpt_look(question)
            except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                raise
            except Exception as exc:
                text = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else str(exc)
                raise RuntimeError(f"ผู้ตรวจ GPT ช็อต {index + 1} ใช้ไม่ได้ ({error_reason(text)}) — หยุดก่อนส่ง API วิดีโอ") from exc
            problems = [str(p) for p in reply.get("problems") or [] if str(p).strip()]
            passed = reply.get("pass") is True or str(reply.get("pass")).lower() == "true"
            english = str(reply.get("english") or "").strip()
            if passed:
                break
            if not str(reply.get("video_prompt") or "").strip():
                raise RuntimeError(f"ผู้ตรวจ GPT ไม่ผ่านช็อต {index + 1} แต่ไม่มีพรอมต์แก้ไข — หยุดก่อนส่ง API")
            log(f"🔎 ผู้ตรวจ: ช็อต {index + 1} ไม่ผ่าน — {'; '.join(problems)[:300]} → แก้คำสั่งแล้ว")
            scene.setdefault("video_prompt_before_review", scene.get("video_prompt", ""))
            scene["video_prompt"] = str(reply["video_prompt"]).strip()
            scene["clip_anatomy"] = str(reply.get("anatomy") or "").strip()
            scene["clip_continuity"] = str(reply.get("continuity") or "").strip()
            save_project()
        if not passed:
            scene["prompt_review"] = {"pass": False, "problems": problems}
            save_project()
            raise RuntimeError(f"ผู้ตรวจ GPT ยังไม่ผ่านช็อต {index + 1} หลังแก้ 3 รอบ — ไม่ส่งสร้างคลิป")
        if not english:
            try:  # GPT sometimes leaves "english" empty: ask for the translation alone (text only)
                english = str(gpt_look(TRANSLATE_REQUEST.format(request=clip_prompt(scene))).get("english") or "").strip()
            except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                raise
            except Exception:
                english = ""
        # The English version is what the video model gets (it follows English, and English "never ..." best).
        scene["prompt_review"] = {"key": hashlib.md5((clip_prompt(scene) + str(scene.get("image"))).encode("utf-8")).hexdigest(),
                                  "pass": passed, "problems": problems, "english": english}
        save_project()
        if passed:
            log(f"🔎 ผู้ตรวจ: คำสั่งช็อต {index + 1} ผ่าน")

    def detect_clip_cuts(path) -> list:
        """Seconds (in the file) where the picture jumps to another scene: large change within half a second."""
        import numpy as np
        raw = subprocess.run([ffmpeg_path(), "-loglevel", "error", "-i", str(path), "-vf",
                              "fps=8,scale=64:36,format=rgb24", "-f", "rawvideo", "-"],
                             capture_output=True, creationflags=NO_WINDOW).stdout
        frames = np.frombuffer(raw, np.uint8)
        if frames.size < 64 * 36 * 3 * 6:
            return []
        frames = frames[: frames.size // (64 * 36 * 3) * (64 * 36 * 3)].reshape(-1, 36, 64, 3).astype(np.float32)
        diff = np.abs(frames[4:] - frames[:-4]).mean(axis=(1, 2, 3))
        cuts = []
        for k, value in enumerate(diff):
            if value > CUT_THRESHOLD and value == diff[max(0, k - 8):k + 9].max():
                at = round((k + 2) / 8, 2)
                if 0.4 < at < len(frames) / 8 - 0.4:
                    cuts.append(at)
        return cuts

    def early_jump(path) -> float:
        """Second where the picture jumps (cut or cross-fade) within the first 1.5 s, else 0.

        The video model often leaves the start image at once and dissolves into another framing (a wide shot
        into a close-up).  Such a jump sits too near the start for detect_clip_cuts, so the clip began with a
        ghosted double picture.  The part after the jump is the real clip."""
        import numpy as np
        raw = subprocess.run([ffmpeg_path(), "-loglevel", "error", "-t", "3", "-i", str(path), "-vf",
                              "fps=24,scale=64:36,format=rgb24", "-f", "rawvideo", "-"],
                             capture_output=True, creationflags=NO_WINDOW).stdout
        size = 64 * 36 * 3
        frames = np.frombuffer(raw, np.uint8)
        frames = frames[: frames.size // size * size].reshape(-1, 36, 64, 3).astype(np.float32)
        if len(frames) < 14:
            return 0.0
        change = np.abs(frames[6:] - frames[:-6]).mean(axis=(1, 2, 3))  # pictures a quarter second apart
        spike = int(change[:36].argmax())
        if change[spike] >= 6 and change[spike] >= 2.5 * float(np.median(change)):
            return round((spike + 3) / 24, 2)
        return 0.0

    def frames_sheet_url(path, seconds: float, start_image=None) -> tuple:
        """(data URL of ONE picture: the intended start frame on top, the clip's frames below; seconds between frames).

        One picture = one ChatGPT file upload (that quota is shared with the story's pictures).
        """
        from PIL import Image
        step = 1.0 if seconds <= 13 else 2.0
        sheet = Path(state["folder"]) / "_review_sheet.jpg"
        subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-i", str(path), "-vf",
                        f"fps=1/{step},scale=320:-2,tile=5x4", "-frames:v", "1", str(sheet)],
                       capture_output=True, creationflags=NO_WINDOW)
        try:
            if start_image and os.path.isfile(start_image):
                with Image.open(sheet) as frames, Image.open(start_image) as first:
                    frames, first = frames.convert("RGB"), first.convert("RGB")
                    first.thumbnail((frames.width // 3, frames.height // 3))
                    both = Image.new("RGB", (frames.width, frames.height + first.height + 8), "white")
                    both.paste(first, (0, 0))
                    both.paste(frames, (0, first.height + 8))
                    both.save(sheet, quality=85)
            return image_data_url(sheet, max_side=1600), step
        finally:
            try:
                sheet.unlink()
            except OSError:
                pass

    def review_clip(scene, index):
        """Checker 2, after the clip: local cut detection + a GPT look at the frames → pass / trim / redo."""
        clip = scene.get("clip")
        if not (clip and os.path.isfile(clip)):
            return
        length = media_duration(clip)
        cuts = detect_clip_cuts(clip)
        scene["clip_cuts"] = cuts
        verdict, reason, until = ("trim", f"ตัดฉากเองที่วินาที {cuts[0]:g}", cuts[0] - 0.15) if cuts else ("pass", "", None)
        try:
            if not cuts or state.get("upload_quota_out") or state.get("motion_planned_only"):
                raise LookupError  # one continuous shot (or no upload quota left): the local check decides
            url, step = frames_sheet_url(clip, length, scene.get("image"))
            speech = (f"มีบทพูด: {scene['dialogue']} พูดว่า “{scene.get('line', '')}” ปากขยับตรงกับคำพูด คนอื่นไม่พูด"
                      if scene.get("dialogue") else "ช็อตนี้ไม่มีบทพูด ทุกคนต้องปิดปาก ไม่ขยับปากพูดหรือตะโกน")
            action = (scene.get("video_prompt_planned") or scene.get("video_prompt") or scene.get("prompt") or "")[:1500]
            fixes = " / ".join(str(n) for n in scene.get("fix_notes") or [])
            banned = merge_forbid(scene.get("fix_forbid"), compact_forbid(scene.get("forbid")))
            if fixes:
                banned = f"(ผู้ใช้เคยแจ้งปัญหาช็อตนี้: {fixes} — ตรวจข้อนี้เป็นพิเศษ) " + banned
            reply = gpt_look(CLIP_CHECK.format(step=step, length=round(length, 1), cuts=", ".join(f"{c:g}" for c in cuts) or "ไม่พบ",
                                               anchor=story_anchor(index), speech=speech, action=action, banned=banned), [url])
            answer = str(reply.get("verdict") or "").strip().lower()
            if answer in ("pass", "trim", "redo"):
                problems = [str(p) for p in reply.get("problems") or [] if str(p).strip()]
                verdict, reason = answer, (str(reply.get("reason") or reason).strip()
                                           + (" · " + "; ".join(problems) if problems and answer != "pass" else ""))
                if answer == "trim":
                    try:
                        until = float(reply.get("use_until") or until or 0) or until
                    except (TypeError, ValueError):
                        pass
                elif answer == "pass" and cuts:
                    until = None  # a camera cut inside the same scene: GPT says keep it all
        except (Stopped, HistoryLost, RateLimited, ImageProviderError):
            raise
        except LookupError:
            pass
        except Exception as exc:
            text = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else str(exc)
            if "file upload is blocked" in text or "โควต้าไฟล์แนบ" in text:
                state["upload_quota_out"] = True  # keep the remaining uploads for the story's pictures
                log("โควตาไฟล์แนบ ChatGPT หมด — ผู้ตรวจคลิปใช้ผลตรวจในเครื่องอย่างเดียวจนจบรอบนี้")
            else:
                log(f"ผู้ตรวจคลิปช็อต {index + 1} ใช้ไม่ได้ ({text[:120]}) — ใช้ผลตรวจในเครื่อง")
        if verdict == "redo" and cuts:
            until = cuts[0] - 0.15  # until it is made again, use only the part before the jump
        scene["clip_review"] = {"verdict": verdict, "reason": reason[:500]}
        if until and 0.5 < until < length:
            scene["clip_use_until"] = round(until, 2)
        else:
            scene.pop("clip_use_until", None)
        try:
            jump = early_jump(clip)
        except Exception:
            jump = 0.0
        scene.pop("clip_use_from", None)
        if jump and verdict != "redo":
            # The shot left the planned framing at once (a wide shot dissolved into a face): the rest of the clip
            # is another composition, so it is not used as if it were this shot. It has to be made again.
            verdict, reason = "redo", f"ภาพกระโดดไปเป็นอีกมุมที่วินาที {jump:g} (ไม่ใช่ช็อตตามแผน)"
            scene["clip_review"] = {"verdict": verdict, "reason": reason}
        save_project()
        mark = {"pass": "✓ ผ่าน", "trim": f"✂ ใช้ถึงวินาที {scene.get('clip_use_until', '-')}", "redo": "⚠ ควรเจนใหม่"}[verdict]
        log(f"🔎 ผู้ตรวจคลิปช็อต {index + 1}: {mark}" + (f" — {reason}" if reason else ""))

    def fitted_clip(scene, length, width, height) -> tuple:
        """(source, filter) of a shot's clip fitted to its slot, using only the part the checker kept."""
        source = scene["clip"]
        usable = media_duration(source)
        until = float(scene.get("clip_use_until") or 0)
        head = ""
        if 0.5 < until < usable:
            head, usable = f"trim=duration={until:.3f},setpts=PTS-STARTPTS,", until
        return source, head + clip_fit_filter(usable, length, width, height, spoken=bool(scene.get("dialogue")))

    def review_clips_selected():
        """Button: run checker 2 on the selected shots (all shots when none selected)."""
        project = state["project"]
        if not project or state["busy"]:
            return
        selected = sorted(int(i) for i in table.selection()) or list(range(len(project.get("scenes") or [])))
        state["busy"], state["stop"] = True, False
        for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
            state.pop(transient, None)

        def worker():
            try:
                for n, i in enumerate(selected, 1):
                    check_stop()
                    set_progress("clips", (n - 1) / max(1, len(selected)), f"ผู้ตรวจคลิป {n}/{len(selected)} (ช็อต {i + 1})")
                    review_clip(project["scenes"][i], i)
                    ui(refresh_table)
                redo = [i + 1 for i in selected if (project["scenes"][i].get("clip_review") or {}).get("verdict") == "redo"]
                log("✓ ตรวจคลิปเสร็จ" + (f" — ควรเจนใหม่: ช็อต {', '.join(map(str, redo))} "
                                          "(เลือกแล้วกด 🎬 เจนวิดีโอใหม่ช็อตที่เลือก)" if redo else " — ผ่านทุกช็อต")
                    + " · กด 'ต่อวิดีโอใหม่' เพื่อตัดต่อตามผลตรวจ")
            except Stopped:
                log("⏸ หยุดตรวจคลิป")
            except Exception as exc:
                log(f"❌ ตรวจคลิปไม่สำเร็จ: {exc}")
            finally:
                project["done"].pop("video", None)
                save_project()
                state["busy"] = False
                ui(refresh_all)
        threading.Thread(target=worker, daemon=True).start()

    def normal_clip_of(scene, index):
        """The normal-speed download a slow clip was made from, or None."""
        # The fallback follows this shot's own slow file name (numbers shift when a shot is added).
        own = re.sub(r"_สโลว์$", "", Path(str(scene.get("clip") or f"clip_{index + 1:03d}")).stem)
        for path in (scene.get("clip_normal"), Path(state["folder"]) / "clips" / f"{own}_ปกติ.mp4"):
            if path and os.path.isfile(str(path)):
                return str(path)
        return None

    def speed_source_of(scene, index):
        """The normal-speed clip to slow down: the kept _ปกติ file, or the shot's own clip when it is not slow."""
        clip = scene.get("clip")
        if clip and os.path.isfile(str(clip)) and not Path(str(clip)).stem.endswith("_สโลว์"):
            return str(clip)
        return normal_clip_of(scene, index)

    def reslow_selected():
        """Button: Slow 2x the chosen shots (again) from their normal-speed clip — no video credit.
        Any shot works, slow or not; the new slow clip replaces the one in the video.
        Nothing selected: look through every slow clip and redo only the ones with streak frames."""
        project = state["project"]
        if not project or state["busy"]:
            return
        import ai_slow2x
        scenes = project.get("scenes") or []
        chosen = sorted(int(i) for i in table.selection())
        if chosen:
            pool = [i for i in chosen if speed_source_of(scenes[i], i)]
            no_clip = [i + 1 for i in chosen if i not in pool]
            if not pool:
                messagebox.showinfo("ทำสโลว์ใหม่", f"ช็อต {', '.join(map(str, no_clip))} ยังไม่มีคลิป — เจนวิดีโอก่อน", parent=page)
                return
        else:
            pool = [i for i in range(len(scenes)) if scenes[i].get("clip") and os.path.isfile(str(scenes[i]["clip"]))
                    and Path(str(scenes[i]["clip"])).stem.endswith("_สโลว์") and normal_clip_of(scenes[i], i)]
            if not pool:
                messagebox.showinfo("ทำสโลว์ใหม่", "ยังไม่มีคลิปสโลว์ให้ตรวจ — เลือกช็อตในตารางแล้วกดอีกครั้งเพื่อทำสโลว์ช็อตนั้น", parent=page)
                return
        free = ai_slow2x._free_vram_mb()
        vram = f"\n\nการ์ดจอว่างตอนนี้ {free:,} MB" if free is not None else ""
        if free is not None and free < ai_slow2x.LOW_VRAM_MB:
            vram += (f" — น้อยเกินไป (ควรเกิน {ai_slow2x.LOW_VRAM_MB:,} MB) เฟรมอาจเป็นลายเส้นอีก\n"
                     "ปิดโปรแกรมที่ใช้การ์ดจอก่อน (Character Creator, iClone, เกม, โปรแกรมตัดต่อ)")
        what = (f"ช็อต {', '.join(str(i + 1) for i in pool)} (ช็อตไหนยังไม่สโลว์ จะกลายเป็นสโลว์)" if chosen
                else f"ตรวจคลิปสโลว์ทั้งหมด {len(pool)} ช็อต แล้วทำใหม่เฉพาะช็อตที่เป็นลายเส้น/กระพริบ")
        talking = [i + 1 for i in pool if chosen and scenes[i].get("dialogue")
                   and not Path(str(scenes[i].get("clip"))).stem.endswith("_สโลว์")]
        if talking:
            what += f"\n⚠ ช็อต {', '.join(map(str, talking))} มีบทพูด — สโลว์แล้วเสียงพูดจะช้าและปากไม่ตรง"
        if not messagebox.askyesno("ทำสโลว์ใหม่", f"ทำสโลว์ 2x ใหม่: {what}\n"
                                   "ใช้ไฟล์ความเร็วปกติเดิม ไม่เสียเครดิตวิดีโอ ไฟล์สโลว์เดิมเก็บไว้ที่ clips/_สำรอง" + vram
                                   + "\n\nทำเลยไหม?", parent=page):
            return
        state["busy"], state["stop"] = True, False
        for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
            state.pop(transient, None)

        def worker():
            redone, still_bad = [], []
            try:
                todo = pool
                if not chosen:
                    todo = []
                    for n, i in enumerate(pool, 1):
                        check_stop()
                        set_progress("clips", (n - 1) / len(pool), f"ตรวจลายเส้นคลิปสโลว์ {n}/{len(pool)} (ช็อต {i + 1})")
                        if ai_slow2x.video_has_streaks(scenes[i]["clip"], normal_clip_of(scenes[i], i)):
                            todo.append(i)
                    if not todo:
                        log("✓ คลิปสโลว์ทุกช็อตปกติ ไม่มีลายเส้น — ไม่ต้องทำใหม่")
                        return
                    log(f"พบคลิปสโลว์เป็นลายเส้น: ช็อต {', '.join(str(i + 1) for i in todo)}")
                clips_dir = Path(state["folder"]) / "clips"
                for n, i in enumerate(todo, 1):
                    check_stop()
                    scene = scenes[i]
                    set_progress("clips", (n - 1) / len(todo), f"ทำสโลว์ใหม่ {n}/{len(todo)} (ช็อต {i + 1})")
                    # Names from this shot's own clip file, not its number: after a shot is added the numbers
                    # no longer match, and "clip_005_ปกติ" may be the next shot's file.
                    own = Path(str(scene.get("clip") or f"clip_{i + 1:03d}.mp4")).stem
                    base = re.sub(r"_(สโลว์|ปกติ)$", "", own)
                    target = clips_dir / f"{base}_สโลว์.mp4"
                    fresh = clips_dir / f"{base}_สโลว์_ใหม่.mp4"
                    fresh.unlink(missing_ok=True)
                    source = speed_source_of(scene, i)
                    made = ai_slow2x.make_ai_slow2x(source, str(fresh), log=log, recheck=True)
                    if not (made == str(fresh) and fresh.is_file() and fresh.stat().st_size > 0):
                        log(f"❌ ช็อต {i + 1}: ทำสโลว์ใหม่ไม่สำเร็จ — คงไฟล์เดิมไว้")
                        continue
                    if str(scene.get("clip")) == source:
                        # A normal-speed shot made slow: its clip stays as the _ปกติ copy for hand editing.
                        normal = clips_dir / f"{base}_ปกติ.mp4"
                        if os.path.abspath(source) != os.path.abspath(normal):
                            if normal.is_file():  # left over from an earlier slow version of this shot
                                backup_dir = clips_dir / "_สำรอง"
                                backup_dir.mkdir(exist_ok=True)
                                shutil.move(str(normal), str(backup_dir / f"{normal.stem}_เก่า_{time.strftime('%Y%m%d-%H%M%S')}.mp4"))
                            shutil.move(source, str(normal))
                        scene["clip_normal"] = str(normal)
                    elif os.path.isfile(str(scene["clip"])):
                        backup_dir = clips_dir / "_สำรอง"
                        backup_dir.mkdir(exist_ok=True)
                        old = Path(scene["clip"])
                        shutil.move(str(old), str(backup_dir / f"{old.stem}_ก่อนทำสโลว์ใหม่_{time.strftime('%Y%m%d-%H%M%S')}{old.suffix}"))
                    shutil.move(str(fresh), str(target))
                    scene["clip"], scene["clip_slow"] = str(target), True
                    for key in ("clip_review", "clip_use_until", "clip_use_from", "clip_cuts"):
                        scene.pop(key, None)
                    if ai_slow2x.video_has_streaks(target, normal_clip_of(scene, i)):
                        # RIFE still streaky on this PC: FFmpeg's slow is less smooth but never streaky.
                        log(f"ช็อต {i + 1}: RIFE ยังเป็นลายเส้น — ทำใหม่ด้วย FFmpeg สโลว์แทน")
                        fresh.unlink(missing_ok=True)
                        made = ai_slow2x.make_ai_slow2x(normal_clip_of(scene, i), str(fresh), log=log, ffmpeg_only=True)
                        if made == str(fresh) and fresh.is_file() and fresh.stat().st_size > 0:
                            os.replace(str(fresh), str(target))
                    (still_bad if ai_slow2x.video_has_streaks(target, normal_clip_of(scene, i)) else redone).append(i + 1)
                    save_project()
                    ui(refresh_table)
                if redone:
                    log(f"✓ ทำสโลว์ใหม่แล้ว ภาพปกติ: ช็อต {', '.join(map(str, redone))} · กด 'ต่อวิดีโอใหม่' เพื่อใส่ในวิดีโอ")
                if still_bad:
                    log(f"⚠ ช็อต {', '.join(map(str, still_bad))} ยังเป็นลายเส้น — ปิดโปรแกรมที่ใช้การ์ดจอแล้วกด 🐢 ทำสโลว์ใหม่ อีกครั้ง")
            except Stopped:
                log("⏸ หยุดทำสโลว์ใหม่")
            except Exception as exc:
                log(f"❌ ทำสโลว์ใหม่ไม่สำเร็จ: {exc}")
            finally:
                if redone or still_bad:
                    project["done"].pop("video", None)
                save_project()
                state["busy"] = False
                ui(refresh_all)
        threading.Thread(target=worker, daemon=True).start()

    def make_clip(scene, index, *, prepared=False, on_submitted=None, slot_override=None):
        """Generate one clip through its assigned Slot, keeping concurrent shots isolated."""
        active_slot = slot_index if slot_override is None else slot_override
        busy = runtime["slot_busy"]
        waited = 0
        while busy[active_slot]:
            check_stop()
            time.sleep(2)
            waited += 2
            if waited > 1800:
                raise RuntimeError(f"Slot {active_slot + 1} ไม่ว่างนานเกินไป")
        out_dir = video_output_dir()
        before = {str(f): f.stat().st_mtime for f in out_dir.glob("*.mp4")} if out_dir.is_dir() else {}
        started = time.time()
        errors = []
        if not prepared:
            apply_selected_video_model(state["project"])
        selected_model = scene.get("clip_model") or (state["project"] or {}).get("video_model")
        seedance_refs = []
        if selected_model in SEEDANCE_MODELS:
            scene["clip_model"], scene["clip_seconds"], scene["clip_slow"] = auto_clip_settings(selected_model, scene)
            fixed = int((state["project"] or {}).get("clip_choice") or 0)
            if fixed and not scene.get("dialogue") and str(fixed) in SEEDANCE_DURATIONS.get(selected_model, ()):
                scene["clip_seconds"], scene["clip_slow"] = fixed, False
            candidates = [*character_ref_files(attachment_folder(), scene.get("characters") or []),
                          *match_reference_files(str(scene.get("location") or ""), attachment_folder())]
            seedance_refs = scene_references(scene, candidates)
            log(f"ช็อต {index + 1}: {SEEDANCE_MODELS[selected_model]} · รูปฉาก 1 + Ref {len(seedance_refs)} รูป")
        elif selected_model == VIDEO_MUSE_MODEL:
            scene["clip_model"], scene["clip_seconds"], scene["clip_slow"] = VIDEO_MUSE_MODEL, VIDEO_MUSE_SECONDS, False
            log(f"ช็อต {index + 1}: {VIDEO_MUSE_LABEL} · 10 วินาที")
        if not prepared and not scene.get("seen") and not state.get("motion_text_only"):
            # Written before the request was tied to its own picture (shots used to share one GPT look):
            # look at this shot's real first frame once, so the checker can compare against it.
            log(f"ช็อต {index + 1}: เขียนพรอมต์วิดีโอใหม่จากรูปจริงของช็อตนี้ก่อนตรวจ")
            scene.pop("prompt_review", None)
            stage_motion([index], force=not bool(str(scene.get("video_prompt") or "").strip()))
        if not prepared:
            review_clip_prompt(scene, index)  # checker 1: a second GPT passes or rewrites the request first
        prompt = clip_prompt(scene)
        review = scene.get("prompt_review") or {}
        import hashlib
        if review.get("english") and review.get("key") == hashlib.md5(
                (prompt + str(scene.get("image"))).encode("utf-8")).hexdigest():
            thai = prompt
            prompt = review["english"]
            if any(word in thai for word in BACK_TURNED_WORDS) and not any(
                    word in prompt.lower() for word in ("facing away", "back to the camera", "from behind", "back turned")):
                prompt += ("\nAnyone seen from behind in the opening frame keeps facing away from the camera for the "
                           "whole clip; never turn them toward the camera.")
            if "negative" not in prompt.lower() and "\nNegative" in thai:  # never lose the forbidden list
                prompt += "\nNegative" + thai.rsplit("\nNegative", 1)[1]
            log(f"ช็อต {index + 1}: ส่งคำสั่งภาษาอังกฤษให้โมเดลวิดีโอ (ฉบับไทยดูได้ในตาราง)")

        prompt = with_video_audio(prompt, scene)  # retain the audio rule even if a cached English review omitted it
        runtime.setdefault("_auto_video_scene_number_by_slot", {})[active_slot] = index + 1
        runtime.setdefault("_auto_video_downloaded_by_slot", {}).pop(active_slot, None)
        runtime.setdefault("_auto_video_options_by_slot", {})[active_slot] = {
            "slow": bool(scene.get("clip_slow")), "target_4k": True}
        runtime.setdefault("_auto_video_errors_by_slot", {})[active_slot] = errors

        def provider_accepted():
            """Persist the exact paid task before allowing the second Slot."""
            receipt = (runtime.get("_auto_video_receipt_by_slot") or {}).get(active_slot) or {}
            uuid = str(receipt.get("uuid") or "")
            if not uuid or receipt.get("scene_number") != index + 1:
                raise RuntimeError(f"Slot {active_slot + 1}: API receipt does not match shot {index + 1}")
            with state["lock"]:
                scene["clip_uuid"] = uuid
                state["project"]["scenes"][index]["clip_uuid"] = uuid
                save_project()
            if on_submitted:
                on_submitted()

        if runtime.get("_auto_video_receipt_protocol"):
            runtime.setdefault("_auto_video_accepted_callbacks_by_slot", {})[active_slot] = provider_accepted

        def submit():
            # Per-slot error sinks avoid replacing the GUI-wide show_error handler.
            # This shot's own model / length / Slow 2x (chosen at planning time).
            cfg = runtime["slot_cfg_vars"][active_slot]
            clip_model = scene.get("clip_model") or VIDEO_AUTO_MODEL
            set_slot_config(cfg, clip_model,
                            str(scene.get("clip_seconds") or GROK_CLIP_SECONDS[0]),
                            state["project"].get("aspect") or "16:9",
                            (state["project"].get("video_resolution") or "720p")
                            if clip_model in (VIDEO_GROK_LITE_MODEL, VIDEO_GROK_LOWER_MODEL) else None)
            dialogue_var = cfg.get("dialogue")
            if hasattr(dialogue_var, "set"):
                # The Slot appends dialogue direction after the reviewed prompt.
                dialogue_var.set("มีบทพูด" if scene.get("dialogue") and not scene.get("clip_no_dialogue") else "ไม่มีบทพูด")
            runtime["slot_images"][active_slot].set(scene["image"])
            runtime.setdefault("_seedance_reference_overrides", {})[active_slot] = seedance_refs
            box = runtime["slot_prompts"][active_slot]
            box.delete("1.0", tk.END)
            box.insert("1.0", prompt)
            runtime["on_generate_slot"](active_slot)
            return bool(runtime["slot_busy"][active_slot])

        def restore():
            runtime.get("_seedance_reference_overrides", {}).pop(active_slot, None)
            runtime.get("_auto_video_options_by_slot", {}).pop(active_slot, None)
            runtime.get("_auto_video_errors_by_slot", {}).pop(active_slot, None)
            runtime.get("_auto_video_accepted_callbacks_by_slot", {}).pop(active_slot, None)
            if (runtime.get("_auto_video_scene_number_by_slot") or {}).get(active_slot) == index + 1:
                runtime["_auto_video_scene_number_by_slot"].pop(active_slot, None)
        try:
            if not run_on_ui(submit):
                raise RuntimeError("Slot ไม่รับงาน: " + ("; ".join(errors) or "ตรวจรูป/พรอมต์/โมเดลใน Slot"))
            if on_submitted and not runtime.get("_auto_video_receipt_protocol"):
                on_submitted()  # legacy test/Slot does not expose provider receipts
            waited = 0
            while busy[active_slot]:
                time.sleep(3)
                waited += 3
                if waited % 30 == 0:
                    set_progress("clips", state.get("clip_fraction", 0), f"{state.get('clip_label', '')} · รอ {waited // 60}:{waited % 60:02d}")
                if waited > 3600:
                    raise RuntimeError("รอคลิปเกิน 60 นาที")
        finally:
            run_on_ui(restore)
        if errors:
            error = "; ".join(errors)[:400]
            if "content violates moderation policies" in error.lower():
                with state["lock"]:
                    for target in (scene, state["project"]["scenes"][index]):
                        target["clip_terminal_error"] = error
                    save_project()
            raise RuntimeError(error)
        receipt = (runtime.get("_auto_video_receipt_by_slot") or {}).get(active_slot) or {}
        if runtime.get("_auto_video_receipt_protocol") and not receipt.get("uuid"):
            raise RuntimeError(
                f"Slot {active_slot + 1}: ยังไม่มี UUID ยืนยันจาก API — ไม่ถือว่าสร้างสำเร็จ "
                "และห้ามส่งสร้างซ้ำโดยไม่ตรวจประวัติ")
        downloaded_by_slot = runtime.get("_auto_video_downloaded_by_slot") or {}
        downloaded = Path(downloaded_by_slot.pop(active_slot)) if downloaded_by_slot.get(active_slot) else None
        if downloaded and downloaded.is_file():
            # Concurrent post-processing for the previous shot can also create
            # newer files in export/video; bind this slot to its actual download.
            new_files = [downloaded]
        elif runtime.get("_auto_video_receipt_protocol"):
            # Two Slot operations may finish in either order. A "newest file"
            # scan can attach the other Slot's completed paid video. The modern
            # pipeline requires its exact UUID's download receipt.
            new_files = []
        else:
            new_files = [f for f in out_dir.glob("*.mp4")
                         if f.stat().st_mtime >= started - 1 and before.get(str(f)) != f.stat().st_mtime]
        if not new_files:
            uuid = str(receipt.get("uuid") or "")
            raise RuntimeError(
                f"Slot {active_slot + 1}: API รับงาน {uuid or 'ไม่มี UUID'} แต่ไม่มีไฟล์วิดีโอของงานนี้ "
                "ต้องกู้จากประวัติงานก่อน ห้ามยิงสร้างซ้ำ")
        newest = max(new_files, key=lambda f: f.stat().st_mtime)  # post-processed version is written last
        # The provider may mark the download done before the MP4 is fully flushed.
        # Do not record a 0-byte clip; await a readable, stable local asset instead.
        wait_until_video_decodable(newest)
        # A concurrent Slot must not silently attach another shot's paid result.
        assert_video_first_frame_not_other_scene(newest, index, state["project"]["scenes"])
        clips_dir = Path(state["folder"]) / "clips"
        clips_dir.mkdir(exist_ok=True)
        # A shot made again never overwrites its earlier clips: they move to clips/_สำรอง with the time.
        # Only files no other shot uses: after a shot is added or removed, file numbers no longer match
        # shot numbers, and moving "clip_003*" once took the next shot's clip away (it was then made again).
        def norm(path):
            return os.path.normcase(os.path.abspath(str(path)))
        postprocess_jobs = runtime.get("_auto_video_postprocess_jobs") or {}
        postprocess = postprocess_jobs.pop(str(newest.resolve()), None)

        def remember_postprocess(target_path, normal_path=None):
            if not postprocess:
                return
            scene["clip_upscale_status"] = "queued"
            scene["clip_postprocess_source"] = str(newest)
            scene["clip_postprocess_slow"] = bool(postprocess.get("slow"))
            scene["clip_postprocess_target_4k"] = bool(postprocess.get("target_4k"))
            scene["clip_postprocess_upscale_enabled"] = bool(postprocess.get("upscale_enabled"))
            scene["clip_postprocess_mute"] = bool(postprocess.get("mute"))
            state.setdefault("auto_video_postprocess_pending", []).append({
                "scene": scene, "index": index, "target": str(target_path),
                "normal_target": str(normal_path) if normal_path else None,
                "source": str(newest), "job": postprocess,
            })
        others = {norm(sc.get(key)) for j, sc in enumerate(state["project"]["scenes"]) if j != index
                  for key in ("clip", "clip_normal") if sc.get(key)}
        own = [Path(scene[key]) for key in ("clip", "clip_normal")
               if scene.get(key) and os.path.isfile(scene[key]) and norm(scene[key]) not in others]
        numbered = sorted(clips_dir.glob(f"clip_{index + 1:03d}.mp4")) + sorted(clips_dir.glob(f"clip_{index + 1:03d}_*.mp4"))
        old = list(dict.fromkeys(own + [p for p in numbered if norm(p) not in others]))
        base = f"clip_{index + 1:03d}"
        if any(norm(clips_dir / f"{base}{tail}.mp4") in others for tail in ("", "_สโลว์", "_ปกติ")):
            base += "_" + time.strftime("%H%M%S")  # the plain name belongs to another shot's clip
        if old:
            backup_dir = clips_dir / "_สำรอง"
            backup_dir.mkdir(exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            for path in old:
                shutil.move(str(path), str(backup_dir / f"{path.stem}_เก่า_{stamp}{path.suffix}"))
            log(f"เก็บคลิปเดิมของช็อต {index + 1} ไว้ที่ clips/_สำรอง ({len(old)} ไฟล์)")
        scene.pop("clip_upscale_status", None)
        scene.pop("clip_upscale_backend", None)
        scene.pop("clip_postprocess_source", None)
        if not scene.get("clip_slow"):
            target = clips_dir / f"{base}.mp4"
            shutil.copy2(newest, target)
            remember_postprocess(target)
            return str(target)
        # Slow 2x shot: keep both speeds for hand editing; the slow one goes in the video.
        target = clips_dir / f"{base}_สโลว์.mp4"
        shutil.copy2(newest, target)
        oldest = min(new_files, key=lambda f: f.stat().st_mtime)  # the download, before Slow 2x
        normal = None
        if oldest != newest:
            normal = clips_dir / f"{base}_ปกติ.mp4"
            shutil.copy2(oldest, normal)
            scene["clip_normal"] = str(normal)
        elif postprocess:
            # Keep the downloaded normal-speed source while the slow/upscale job runs.
            normal = clips_dir / f"{base}_ปกติ.mp4"
            shutil.copy2(oldest, normal)
            scene["clip_normal"] = str(normal)
        remember_postprocess(target, normal)
        return str(target)

    def stage_clips(indices=None):
        project = state["project"]
        ensure_continuity()
        scenes = project["scenes"]
        todo = indices if indices is not None else [
            i for i, sc in enumerate(scenes) if not (sc.get("clip") and os.path.isfile(sc["clip"]))]
        if not video_mode:
            stage_motion(todo)
        assign_clips(scenes, float(project["duration"]), economy_on())
        apply_selected_video_model(project)
        slot_configs = runtime["slot_cfg_vars"]
        active_video_slots = video_slots_for_auto(slot_index, len(slot_configs)) if video_mode else (slot_index,)
        if not active_video_slots:
            raise RuntimeError("ไม่พบ Video Slot ที่ใช้งานได้สำหรับโฟลว์สร้างคลิป")
        saved_slots = {}
        for slot_id in active_video_slots:
            cfg = slot_configs[slot_id]
            saved_slots[slot_id] = run_on_ui(lambda c=cfg: (c["model"].get(), c["duration"].get(), c["aspect"].get(), c["resolution"].get()))
        old_async = runtime.get("_auto_video_pipeline_async")
        old_progress = runtime.get("_auto_video_progress")

        def show_auto_generation_progress(slot, uuid, percent):
            # Use the provider's real per-job status_percentage, never the
            # overall project percentage or an estimated elapsed-time value.
            def update():
                receipt = (runtime.get("_auto_video_receipt_by_slot") or {}).get(slot) or {}
                scene_number = receipt.get("scene_number")
                if str(receipt.get("uuid") or "") != str(uuid):
                    return
                if not isinstance(scene_number, int) or not 1 <= scene_number <= len(scenes):
                    return
                try:
                    value = int(float(percent))
                except (ValueError, TypeError, OverflowError):
                    return
                if not 0 <= value <= 100:
                    return
                with state["lock"]:
                    if (state.get("visible_jobs") or {}).get("videos", {}).get(scene_number) != "active":
                        return
                    state.setdefault("clip_generation_pct_by_scene", {})[scene_number] = value
                # UI heartbeat displays percent beside its own shot number,
                # not in the project's header / global progress detail.
            ui(update)

        def show_auto_upscale_progress(slot, scene_number, backend, percent):
            def update():
                base = str(state.get("clip_label") or f"สร้างคลิป · Slot {slot + 1}")
                shot = f"ฉาก {scene_number}" if scene_number else f"Slot {slot + 1}"
                set_progress("clips", state.get("clip_fraction", 0),
                             f"{base} · อัปสเกล 4K {shot}: {backend} {percent}%")
            ui(update)

        old_generation_progress = runtime.get("_auto_video_generation_progress")
        runtime["_auto_video_pipeline_async"] = True
        runtime["_auto_video_progress"] = show_auto_upscale_progress
        runtime["_auto_video_generation_progress"] = show_auto_generation_progress
        try:
            finalize_auto_video_postprocesses(wait_for_completion=False)  # enqueue restored upscale without blocking video submissions
            run_clips(project, scenes, todo)
        finally:
            try:
                if not video_mode or state.get("auto_video_postprocess_pending"):
                    finalize_auto_video_postprocesses()
            finally:
                runtime["_auto_video_pipeline_async"] = old_async
                if old_progress is None:
                    runtime.pop("_auto_video_progress", None)
                else:
                    runtime["_auto_video_progress"] = old_progress
                if old_generation_progress is None:
                    runtime.pop("_auto_video_generation_progress", None)
                else:
                    runtime["_auto_video_generation_progress"] = old_generation_progress
                def put_back():
                    for slot_id, old_cfg in saved_slots.items():
                        cfg = slot_configs[slot_id]
                        set_slot_config(cfg, *old_cfg[:3])
                        cfg["resolution"].set(old_cfg[3])
                    save_slots = runtime.get("save_slot_configs")
                    if callable(save_slots):
                        save_slots()
                run_on_ui(put_back)
        # Remaking chosen shots only reports those shots; the whole story is checked by its own run.
        wanted = indices if indices is not None else range(len(scenes))
        missing = [i + 1 for i in wanted if not (scenes[i].get("clip") and os.path.isfile(scenes[i]["clip"]))]
        if missing and video_mode and indices is None:
            # Only deferred, provider-confirmed zero-credit capacity failures
            # may be resubmitted after every independent scene has run.
            # No second watcher, no speculative repeats of pending UUIDs.
            for _round in range(5):
                deferred = [i - 1 for i in missing
                            if scenes[i - 1].get("clip_capacity_retry_after")
                            and not scenes[i - 1].get("clip_uuid")
                            and int(scenes[i - 1].get("clip_capacity_attempts") or 0) <= 5]
                if not deferred or len(deferred) != len(missing):
                    break
                due = max(float(scenes[i].get("clip_capacity_retry_after") or 0) for i in deferred)
                while time.time() < due:
                    check_stop()
                    remaining = max(0, due-time.time())
                    set_progress("clips", state.get("clip_fraction", 0),
                                 f"เซิร์ฟเวอร์แออัด · พัก {len(deferred)} ช็อต · รออีก {remaining/60:.1f} นาที")
                    time.sleep(min(5, max(0.1, remaining)))
                for i in deferred:
                    scenes[i].pop("clip_capacity_retry_after", None)
                save_project()
                log("ครบเวลาพักเซิร์ฟเวอร์ — ลองเฉพาะช็อตที่ใบรับงานยืนยันเครดิต 0")
                run_clips(project, scenes, deferred)
                missing = [i + 1 for i in wanted
                           if not (scenes[i].get("clip") and os.path.isfile(scenes[i]["clip"]))]
                if not missing:
                    break
        if missing:
            raise RuntimeError(f"ยังขาดคลิปฉาก {', '.join(map(str, missing[:15]))} — ตรวจ History/เครดิตก่อนทำต่อ")
        log(f"✓ คลิปครบ {len(wanted)} ฉาก" if indices is None else f"✓ เจนคลิปเสร็จ: ช็อต {', '.join(str(i + 1) for i in wanted)}")

    def make_scene_clip(scene, i, *, prepared=False, on_submitted=None, slot_override=None):
        """vela first when the plan says cheap; if vela can't make it, the same shot goes to grok-lower."""
        try:
            return with_retries(f"คลิปฉาก {i + 1}", lambda: make_clip(scene, i, prepared=prepared, on_submitted=on_submitted,
                                                                       slot_override=slot_override),
                                attempts=1 if prepared or scene.get("clip_model") in (VIDEO_CHEAP_MODEL, VIDEO_MUSE_MODEL) else 2)
        except (Stopped, HistoryLost, RateLimited, ImageProviderError):
            raise
        except Exception as exc:
            if (state["project"] or {}).get("video_model") in SEEDANCE_MODELS:
                raise
            if scene.get("clip_model") != VIDEO_CHEAP_MODEL:
                raise
            scene["clip_fallback"] = True
            scene["clip_model"], scene["clip_seconds"], scene["clip_slow"] = pick_clip(
                float(scene.get("shot_seconds") or VIDEO_AUTO_AVG_SECONDS), bool(scene.get("slow")))
            log(f"ฉาก {i + 1}: vela เจนไม่ได้ ({error_reason(str(exc))}) → ใช้ {clip_label(scene)}")
            return with_retries(f"คลิปฉาก {i + 1}", lambda: make_clip(scene, i, prepared=prepared,
                                                                       on_submitted=on_submitted, slot_override=slot_override),
                                attempts=1 if prepared else 2)

    def run_clips_lookahead(project, scenes, todo):
        """One cloud/local clip pipeline plus at most the next shot's prompt."""
        if not todo:
            return
        from copy import deepcopy
        ensure_story_in_history()
        ensure_continuity()
        ensure_bodies()

        def render(scene, index, submitted):
            # Slot preparation mutates a scene: keep it private while GPT prepares the next scene.
            work = deepcopy(scene)
            work["clip"] = make_scene_clip(work, index, prepared=True, on_submitted=submitted.set)
            work.pop("clip_error", None)
            with state["lock"]:
                for key in tuple(scene):
                    if key not in work:
                        scene.pop(key, None)
                scene.update(work)
                for item in state.get("auto_video_postprocess_pending") or []:
                    if item["scene"] is work:
                        item["scene"] = scene
            save_project()  # retain the download and its local-work receipt even if the next prompt failed
            finalize_auto_video_postprocesses()

        with ThreadPoolExecutor(max_workers=1) as pool:
            for n, index in enumerate(todo):
                check_stop()
                scene = scenes[index]
                if not (scene.get("image") and os.path.isfile(scene["image"])):
                    raise RuntimeError(f"ฉาก {index + 1} ยังไม่มีรูป")
                state["clip_fraction"] = n / max(1, len(todo))
                state["clip_label"] = f"ช็อต {index + 1} ({n + 1}/{len(todo)})"
                stage_motion([index], prepared=True, lookahead=True)
                apply_selected_video_model(project)
                if not scene.get("seen") and not state.get("motion_text_only") and not operator_visual_review_valid(scene):
                    scene.pop("prompt_review", None)
                    stage_motion([index], force=True, prepared=True, lookahead=True)
                    apply_selected_video_model(project)
                scene["video_prompt"] = with_video_audio(str(scene.get("video_prompt") or ""), scene)
                review_clip_prompt(scene, index)
                save_project()
                check_stop()
                state["clip_label"] = f"สร้างคลิป {n + 1}/{len(todo)} (ฉากที่ {index + 1}) ด้วย {clip_label(scene)}"
                set_progress("clips", state["clip_fraction"], state["clip_label"])
                submitted = threading.Event()
                future = pool.submit(render, scene, index, submitted)
                prompt_error = None
                try:
                    # Begin the next prompt only after the current Slot actually accepted its cloud job.
                    while not submitted.wait(0.1):
                        if future.done():
                            future.result()
                            break
                        check_stop()
                    check_stop()
                    if n + 1 < len(todo):
                        stage_motion([todo[n + 1]], prepared=True, lookahead=True)
                except BaseException as exc:
                    prompt_error = exc
                try:
                    future.result()  # includes download, Slow 2x, upscale and saving the verified output
                except Exception as exc:
                    with state["lock"]:
                        scene["clip_error"] = str(exc)[:300]
                    save_project()
                    raise
                if prompt_error is not None:
                    raise prompt_error
                check_stop()
                try:
                    review_clip(scene, index)
                except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                    raise
                except Exception as exc:
                    log(f"ตรวจคลิปช็อต {index + 1} ไม่ได้: {str(exc)[:200]}")
                save_project()
                ui(refresh_table)
                ui(follow_shot, index)
                try:
                    update_preview()
                except Exception as exc:
                    log(f"ทำตัวอย่างไม่ได้: {str(exc)[:200]}")

    def run_clips_dual(project, scenes, todo):
        """Run up to three concurrent video submissions on distinct real Slots.

        GPT prompt preparation remains serial. Each Slot has its own UUID and
        download receipt. A Stop waits for in-flight jobs to persist safely.
        """
        if not todo:
            return
        from copy import deepcopy
        from collections import deque
        ensure_story_in_history()
        ensure_continuity()
        ensure_bodies()
        slots = video_slots_for_auto(slot_index, len(runtime.get("slot_cfg_vars") or []))
        if len(slots) < 2:
            return run_clips_lookahead(project, scenes, todo)
        inflight = deque()

        def render(scene, index, submitted, assigned_slot):
            _track_visible_job(state, "videos", index + 1, "active")
            work = deepcopy(scene)
            try:
                work["clip"] = make_scene_clip(
                    work, index, prepared=True, on_submitted=submitted.set,
                    slot_override=assigned_slot)
            except Exception:
                # Preserve the provider's accepted UUID from the isolated Slot
                # even if its later download/moderation step fails.
                if work.get("clip_uuid"):
                    with state["lock"]:
                        scene["clip_uuid"] = work["clip_uuid"]
                        if work.get("clip_error"):
                            scene["clip_error"] = work["clip_error"]
                    save_project()
                raise
            work.pop("clip_error", None)
            with state["lock"]:
                for key in tuple(scene):
                    if key not in work:
                        scene.pop(key, None)
                scene.update(work)
                for item in state.get("auto_video_postprocess_pending") or []:
                    if item["scene"] is work:
                        item["scene"] = scene
            save_project()

        def defer_terminal_capacity(scene, index, exc):
            # Unknown / active receipts remain protected. This operation only
            # unlocks an exact UUID after SnapGen says failed AND used 0 credit.
            if not snapgen_temporarily_unavailable(exc):
                return False
            uid = str(scene.get("clip_uuid") or "").strip()
            if not uid or not callable(runtime.get("run_json")):
                return False
            try:
                receipt = runtime["run_json"]([
                    "curl", "-s", "-X", "GET",
                    "https://api.snapgen.ai/uapi/v1/history/" + uid,
                    "-H", "x-api-key: " + runtime["api_key_var"].get().strip()],
                    timeout=60)
            except Exception:
                return False
            if not snapgen_terminal_zero_credit_capacity(receipt):
                return False
            with state["lock"]:
                scene.setdefault("clip_failed_jobs", []).append({
                    "uuid": uid, "status": "failed",
                    "error": str(receipt["error_message"])[:300],
                    "used_credit": 0, "verified_at": int(time.time())})
                scene.pop("clip_uuid", None)
                scene.pop("clip_terminal_error", None)
                scene["clip_error"] = "เซิร์ฟเวอร์แออัด เครดิต 0 — พักช็อตนี้ 30 นาที"
                scene["clip_capacity_retry_after"] = time.time()+30*60
                scene["clip_capacity_attempts"] = int(scene.get("clip_capacity_attempts") or 0)+1
            save_project()
            log(f"ช็อต {index+1}: History ยืนยันล้มเหลวเครดิต 0 — ทำช็อตอื่นต่อ แล้วค่อยลองใหม่")
            return True

        def finish(record):
            scene, index, future = record[:3]
            try:
                future.result()
            except Exception as exc:
                if defer_terminal_capacity(scene, index, exc):
                    return
                with state["lock"]:
                    scene["clip_error"] = str(exc)[:300]
                save_project()
                raise
            # All downloaded files/receipts must reach the project before review.
            finalize_auto_video_postprocesses()
            try:
                review_clip(scene, index)
            except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                raise
            except Exception as exc:
                log(f"ตรวจคลิปช็อต {index + 1} ไม่ได้: {str(exc)[:200]}")
            save_project()
            ui(refresh_table)
            ui(follow_shot, index)
            try:
                update_preview()
            except Exception as exc:
                log(f"ทำตัวอย่างไม่ได้: {str(exc)[:200]}")

        with ThreadPoolExecutor(max_workers=len(slots)) as pool:
            try:
                for index in todo:
                    _track_visible_job(state, "videos", index + 1, "queued")
                for n, index in enumerate(todo):
                    while len(inflight) >= len(slots):
                        # Free whichever Slot actually completes first. FIFO
                        # waiting would leave a third Slot idle when an older
                        # paid request is slower than the next one.
                        completed = next((rec for rec in inflight if rec[2].done()), None)
                        if completed is None:
                            wait([rec[2] for rec in inflight], timeout=0.2,
                                 return_when=FIRST_COMPLETED)
                            check_stop()
                            continue
                        inflight.remove(completed)
                        finish(completed)
                    check_stop()
                    scene = scenes[index]
                    if not (scene.get("image") and os.path.isfile(scene["image"])):
                        raise RuntimeError(f"ฉาก {index + 1} ยังไม่มีรูป")
                    # A provider UUID is an accepted job receipt.  Even if the
                    # provider later reports a moderation rejection, it can
                    # have charged credits (e.g. status=-2, used_credit=14).
                    # Never erase this UUID and silently resubmit a paid job.
                    # The receipt-aware operator can reconcile a confirmed
                    # zero-credit terminal error; charged failures need review.
                    if scene.get("clip_uuid") and not (
                            scene.get("clip") and os.path.isfile(scene["clip"])):
                        if not scene.get("clip_error"):
                            scene["clip_error"] = (
                                f"รอกู้ผล API เดิม UUID {scene['clip_uuid']} — ไม่ส่งสร้างซ้ำ")
                        save_project()
                        log(f"ช็อต {index + 1}: {scene['clip_error']}; "
                            "พักช็อตนี้โดยเก็บ UUID/เครดิตไว้ แล้วทำช็อตอื่นต่อ")
                        continue
                    state["clip_fraction"] = n / max(1, len(todo))
                    state["clip_label"] = f"ช็อต {index + 1} ({n + 1}/{len(todo)})"
                    stage_motion([index], prepared=True, lookahead=True)
                    apply_selected_video_model(project)
                    if not scene.get("seen") and not state.get("motion_text_only") and not operator_visual_review_valid(scene):
                        scene.pop("prompt_review", None)
                        stage_motion([index], force=True, prepared=True, lookahead=True)
                        apply_selected_video_model(project)
                    scene["video_prompt"] = with_video_audio(
                        str(scene.get("video_prompt") or ""), scene)
                    review_clip_prompt(scene, index)
                    save_project()
                    check_stop()
                    state["clip_label"] = (
                        f"สร้างคลิป {n + 1}/{len(todo)} (ฉากที่ {index + 1}) "
                        f"ด้วย {clip_label(scene)} · {len(slots)} Slot")
                    set_progress("clips", state["clip_fraction"], state["clip_label"])
                    submitted = threading.Event()
                    occupied = {record[3] for record in inflight}
                    available = [slot for slot in slots if slot not in occupied]
                    if not available:
                        raise RuntimeError("ไม่มี Video Slot ว่างทั้งที่คิวควรปล่อยงานแล้ว")
                    assigned_slot = available[0]
                    future = pool.submit(render, scene, index, submitted, assigned_slot)
                    future.add_done_callback(lambda _future, number=index + 1:
                                             _track_visible_job(state, "videos", number, None))
                    inflight.append((scene, index, future, assigned_slot))
                    # Do not prepare the next prompt until this request is accepted
                    # by its own Slot.  A failed submission is never retried blindly.
                    while not submitted.wait(0.1):
                        if future.done():
                            # Reconcile terminal zero-credit failures in finish()
                            # without aborting every independent queued shot.
                            break
                        check_stop()
                while inflight:
                    finish(inflight.popleft())
            finally:
                # Even when GPT fails or the user presses Stop, allow every
                # accepted job to finish and persist before exiting the run.
                while inflight:
                    item = inflight.popleft()
                    try:
                        item[2].result()
                    except Exception as exc:
                        with state["lock"]:
                            item[0]["clip_error"] = str(exc)[:300]
                        save_project()
                for index in todo:
                    _track_visible_job(state, "videos", index + 1, None)

    def run_clips(project, scenes, todo):
        if video_mode:
            slots_ready = (len(runtime.get("slot_cfg_vars") or []) >= 2
                           and len(runtime.get("slot_busy") or []) >= 2)
            if slots_ready:
                return run_clips_dual(project, scenes, todo)
            return run_clips_lookahead(project, scenes, todo)
        started, failures_in_row = time.time(), 0
        for n, i in enumerate(todo, 1):
            check_stop()
            scene = scenes[i]
            if not (scene.get("image") and os.path.isfile(scene["image"])):
                raise RuntimeError(f"ฉาก {i + 1} ยังไม่มีรูป")
            eta = ""
            if n > 1:
                remaining = (time.time() - started) / (n - 1) * (len(todo) - n + 1)
                eta = f" · เหลือประมาณ {int(remaining // 60)} นาที"
            state["clip_fraction"] = (n - 1) / max(1, len(todo))
            state["clip_label"] = f"สร้างคลิป {n}/{len(todo)} (ฉากที่ {i + 1}) ด้วย {clip_label(scene)}{eta}"
            set_progress("clips", state["clip_fraction"], state["clip_label"])
            try:
                scene["clip"] = make_scene_clip(scene, i)
                scene.pop("clip_error", None)
                failures_in_row = 0
                try:
                    review_clip(scene, i)  # checker 2: pass / use only the first part / should be made again
                except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                    raise
                except Exception as exc:  # a check must never stop the clips
                    log(f"ตรวจคลิปช็อต {i + 1} ไม่ได้: {str(exc)[:200]}")
                ui(refresh_table)
                ui(follow_shot, i)
                try:
                    update_preview()
                except Exception as exc:  # a preview must never stop the clips
                    log(f"ทำตัวอย่างไม่ได้: {str(exc)[:200]}")
            except (Stopped, HistoryLost, RateLimited, ImageProviderError):
                raise
            except Exception as exc:
                scene["clip_error"] = str(exc)[:300]
                failures_in_row += 1
                if failures_in_row >= 3:
                    save_project()
                    raise RuntimeError("สร้างคลิปล้มเหลว 3 ฉากติดกัน (เครดิตวิดีโอหมดหรือโมเดลมีปัญหา) — แก้แล้วกดเริ่มเพื่อทำต่อ")
            save_project()
            ui(refresh_table)

    def finalize_auto_video_postprocesses(*, wait_for_completion=True):
        """Wait for queued local work and link only its verified output before merging."""
        pending = state.setdefault("auto_video_postprocess_pending", [])
        queued_scenes = {id(item["scene"]) for item in pending}
        for index, scene in enumerate((state.get("project") or {}).get("scenes") or []):
            if scene.get("clip_upscale_status") not in ("queued", "failed") or id(scene) in queued_scenes:
                continue
            source = Path(scene.get("clip_postprocess_source") or scene.get("clip") or "")
            target_value = scene.get("clip")
            target = Path(target_value) if target_value else None
            queue_job = runtime.get("_queue_auto_video_postprocess")
            if not source.is_file() or target is None or not target.is_file():
                raise RuntimeError(f"ฉาก {index + 1} มีสถานะอัปสเกลค้าง แต่ไม่พบไฟล์ต้นฉบับสำหรับทำต่อ")
            if not callable(queue_job):
                raise RuntimeError("ตัวจัดคิว Upscale ไม่พร้อม จึงยังไม่รวมวิดีโอ")
            queue_job(str(source), slot_index, index + 1,
                      bool(scene.get("clip_postprocess_slow")),
                      bool(scene.get("clip_postprocess_target_4k")),
                      bool(scene.get("clip_postprocess_upscale_enabled")),
                      bool(scene.get("clip_postprocess_mute")),
                      log_fn=lambda message, shot=index + 1: log(f"ฉาก {shot}: {message}"))
            jobs = runtime.get("_auto_video_postprocess_jobs") or {}
            job = jobs.pop(str(source.resolve()), None)
            if not job:
                raise RuntimeError(f"ฉาก {index + 1} ส่งงาน Upscale กลับมาไม่ครบ")
            pending.append({"scene": scene, "index": index, "target": str(target),
                            "source": str(source), "job": job})
            queued_scenes.add(id(scene))
        if not wait_for_completion:
            return  # restored upscales remain on the single background worker
        while pending:
            item = pending[0]
            scene, index, job = item["scene"], item["index"], item["job"]
            try:
                result = job["future"].result()
                output = Path(result.get("path") if isinstance(result, dict) else result)
                if not output.is_file() or output.stat().st_size <= 0:
                    raise RuntimeError("งานเบื้องหลังไม่คืนไฟล์วิดีโอที่ใช้ได้")
                target = Path(item["target"])
                if output.resolve() != target.resolve():
                    shutil.copy2(output, target)
                with state["lock"]:
                    scene["clip"] = str(target)
                    scene["clip_upscale_status"] = "complete"
                    scene["clip_upscale_backend"] = str(result.get("backend") or "ตรวจขนาดแล้ว") if isinstance(result, dict) else "ตรวจขนาดแล้ว"
                    scene.pop("clip_postprocess_source", None)
                    for key in ("clip_postprocess_slow", "clip_postprocess_target_4k",
                                "clip_postprocess_upscale_enabled", "clip_postprocess_mute", "clip_upscale_error"):
                        scene.pop(key, None)
                try:
                    import ai_slow2x as _video_info
                    dims = _video_info._video_dimensions(_video_info.ensure_ffmpeg_tool(log=log), target)
                    log(f"✓ ฉาก {index + 1}: อัปสเกลเสร็จด้วย {scene['clip_upscale_backend']} · {dims[0]}×{dims[1]}")
                except Exception:
                    log(f"✓ ฉาก {index + 1}: ประมวลผลวิดีโอเบื้องหลังเสร็จด้วย {scene['clip_upscale_backend']}")
                pending.pop(0)
                save_project()
                ui(refresh_table)
            except Exception as exc:
                with state["lock"]:
                    scene["clip_upscale_status"] = "failed"
                    scene["clip_upscale_error"] = str(exc)[:300]
                pending.pop(0)
                save_project()
                raise RuntimeError(f"ฉาก {index + 1} อัปสเกลไม่ผ่าน จึงยังไม่รวมวิดีโอ: {exc}") from exc

    state["_auto_video_postprocess_finalizer"] = finalize_auto_video_postprocesses

    if video_mode:
        def review_audio_effects_before_merge(scenes, durations, ffmpeg):
            from snapgen_ambient_selector import scan_effect_statuses, request_selection
            from snapgen_ambient_selector import suggested_status
            statuses = [suggested_status(scene, None) for scene in scenes]

            def scan_later(on_status, stop_scan):
                def do_stop():
                    if stop_scan.is_set():
                        raise Stopped()
                    check_stop()
                scan_effect_statuses(
                    ffmpeg, scenes, durations, log=log, check_stop=do_stop,
                    on_status=on_status,
                )

            state["effect_review_pending"] = True
            try:
                return request_selection(
                    root, page, scenes, statuses,
                    selected=state["project"].get("effect_selected_clips"),
                    scan=scan_later,
                )
            finally:
                state["effect_review_pending"] = False
        state["_premerge_effect_review"] = review_audio_effects_before_merge

        def stage_effects():
            # Display the real SFX selector as its own Auto stage.
            # The monitor stops at this persisted human handoff.
            project = state["project"]
            scenes = project["scenes"]
            ffmpeg = ffmpeg_path()
            durations = segment_durations(
                [scene["start"] for scene in scenes], float(project["duration"]))
            state["effect_review_pending"] = True
            project["effect_review_pending"] = True
            save_project()
            selected = review_audio_effects_before_merge(scenes, durations, ffmpeg)
            if selected is None:
                state["effect_review_pending"] = True
                raise Stopped()
            project["effect_selected_clips"] = selected
            state["effect_review_pending"] = True
            save_project()
            log("เสียงเอฟเฟกต์เลือกแล้ว — ยังไม่ตัดต่อหรือรวมวิดีโอ รอ ▶ ทำต่อ")
    else:
        stage_effects = None

    STAGE_FUNCS = {"monitor": stage_monitor_chat, "analysis": stage_auto_analysis, "context": stage_context,
                   "ref_characters": stage_auto_ref_characters, "transcribe": stage_transcribe,
                   "characters": stage_characters, "plan": stage_plan, "storyboard": stage_storyboard,
                   "images": stage_images, "motion": stage_motion, "clips": stage_clips,
                   "effects": stage_effects, "video": stage_video, "covers": stage_covers}

    def render_video_selected(force=False):
        project = state["project"]
        if state["busy"]:
            return
        if not project or not project.get("scenes"):
            messagebox.showinfo("เล่าภาพ", "เปิดโปรเจกต์ที่มีรูปฉากก่อน", parent=page)
            return
        if not video_mode and force:
            if not messagebox.askyesno("เรนเดอร์ใหม่ทั้งหมด",
                    "ทำวิดีโอทุกฉากและทุกรอยต่อใหม่จากรูปที่มีอยู่ โดยไม่ใช้แคช\n"
                    "ไม่สร้างรูป AI ใหม่ และเก็บวิดีโอไฟล์เดิมไว้\n\nเริ่มเลยไหม?", parent=page):
                return
        elif not video_mode and not (Path(state["folder"]) / "_render_cache" / "manifest.json").is_file():
            if not messagebox.askyesno("สร้างแคชครั้งแรก",
                    "โปรเจกต์นี้ยังไม่มีแคชจากระบบใหม่ ต้องเรนเดอร์ครั้งแรกหนึ่งรอบ\n"
                    "ครั้งถัดไปจะทำเฉพาะฉากและรอยต่อที่เปลี่ยน ไม่สร้างรูป AI ใหม่\n\nเริ่มเลยไหม?", parent=page):
                return
        if not video_mode:
            relink_scene_images(project, state["folder"])
            project.update({"film": bool(film_var.get()), "aspect": desired_aspect(),
                            "style_mode": style_var.get() if style_var.get() in STYLES else "ปกติ"})
        project["subtitles"] = bool(subtitle_var.get())
        project.setdefault("done", {}).pop("video", None)
        save_project()
        state["busy"], state["stop"] = True, False
        for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
            state.pop(transient, None)
        start_btn.config(state="disabled")

        def worker():
            try:
                stage_video(force=force)
                project["done"]["video"] = True
                save_project()
                set_progress("video", 1, "วิดีโอเสร็จแล้ว — หน้าปกสร้างแยกด้วยปุ่มสีแดง")
            except Stopped:
                log("⏸ หยุดแล้ว — ส่วนที่ทำเสร็จเก็บไว้ กดอัปเดตเฉพาะที่แก้เพื่อทำต่อ")
            except Exception as exc:
                log(f"❌ ตัดต่อ: {exc}")
                ui(detail_var.set, str(exc)[:200])
            finally:
                save_project()
                state["busy"] = False
                ui(lambda: start_btn.config(state="normal"))
                ui(refresh_all)
                if project["done"].get("video"):
                    ui(lambda: (bar.configure(value=100), stage_var.set("วิดีโอเสร็จแล้ว — กดเปิดวิดีโอ")))
        threading.Thread(target=worker, daemon=True).start()

    # ── control ──
    def ask_on_ui(title, message) -> bool:
        """Ask a yes/no question from the worker thread and wait for the answer.

        Once the user accepted this run's credit (or started it from the phone), later questions of the
        same run are answered "yes" by themselves: one press of Start runs to the finished video."""
        if state.get("auto_yes"):
            log(f"⏩ {title} — ตอบ 'ใช่' ให้อัตโนมัติ (ยืนยันเครดิตของรอบนี้แล้ว)")
            return True
        answer, event = {}, threading.Event()

        def ask():
            answer["yes"] = messagebox.askyesno(title, message, parent=page)
            event.set()
        root.after(0, ask)
        event.wait()
        return bool(answer.get("yes"))

    def consent(title, message) -> bool:
        """The run's one credit question; a yes lets the rest of this run go on without more questions."""
        accepted = ask_on_ui(title, message)
        if accepted:
            state["auto_yes"] = True
        return accepted

    def snapgen_image_price_note(count=None):
        """Show the live account price-list value; never hardcode image credits."""
        data = prices.get("data") or {}
        if not data and snapgen_prices is not None:
            try:
                cache = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Tidmunz Studio" / "snapgen_data" / "video_prices.json"
                data = snapgen_prices.fetch(cache)
                prices["data"] = data
            except Exception:
                data = {"rows": [], "stale": True}
        unit_price = (snapgen_prices.image_cost(data.get("rows") or [], "gpt-image-2.5-lower")
                      if snapgen_prices is not None else None)
        if unit_price is None:
            return "ดึงราคา GPT Image 2.5 Lower จากเว็บ SnapGen ไม่ได้"
        note = f"{unit_price:g} เครดิต/รูป"
        if count is not None:
            note += f" · รวมประมาณ {unit_price * count:g} เครดิต"
        if data.get("stale"):
            note += " (ราคาเก่าจาก cache)"
        return note

    def confirm_credits(character_limit=None) -> bool:
        """Shown after planning (text only, no image credits), with exact numbers."""
        project = state["project"]
        existing = character_refs()
        if video_mode:
            scenes = project.get("scenes") or []
            matched = sorted({Path(p).stem for sc in scenes for p in attachments_for(sc, limit=None)})
            missing = sum(1 for sc in scenes if not (sc.get("image") and os.path.isfile(sc["image"])))
            todo = [sc for sc in scenes if not (sc.get("clip") and os.path.isfile(sc["clip"]))]
            if missing + len(todo) == 0:
                return True
            assign_clips(scenes, float(project["duration"]), economy_on())
            apply_selected_video_model(project)
            sheets = sum(1 for grp in board_groups(scenes, project.get("direction"), pack_in_order=video_mode)
                         if any(not (scenes[i].get("image") and os.path.isfile(scenes[i]["image"])) for i in grp)
                         and not all(scenes[i].get("board") and os.path.isfile(scenes[i]["board"]) for i in grp))
            scene_provider = VIDEO_AUTO_SCENE_PROVIDER_LABELS.get(
                (project.get("image_stage_providers") or {}).get("images"),
                "เลือก GPT Chrome / SnapGen API ก่อนเริ่มสร้างรูปฉาก")
            image_stage_provider = (project.get("image_stage_providers") or {}).get("images")
            image_cost_line = (f"\nค่า API รูปฉาก: {snapgen_image_price_note(missing)}"
                               if image_stage_provider == "snapgen" and missing else "")
            return consent(
                "ออโต้ — ยืนยันใช้เครดิต",
                f"วางแผนเสร็จแล้ว\n\nไฟล์แนบที่จะใช้ ({len(matched)}): {', '.join(matched[:15]) or '-'}\n"
                + (f"สตอรี่ชีต {sheets} รูป (เรียงช็อต ชีตละ 9 ช่อง; ชีตสุดท้ายตามจำนวนที่เหลือ) + " if sheets else "")
                + f"รูปฉาก {missing} รูป + คลิปวิดีโอ {len(todo)} คลิป\n"
                + (f"\nรูปฉาก: {scene_provider}; สตอรี่บอร์ดเลือก {VIDEO_AUTO_IMAGE_PROVIDER_LABELS.get(project.get('storyboard_provider'), GPT_WEB_LABEL)} "
                   "แนบแม่แบบตาราง 3x3 และใช้ชีตก่อนหน้าเป็นเรฟความต่อเนื่องตั้งแต่ชีตที่ 2\n" if missing + sheets else "")
                + image_cost_line
                + f"   {clip_summary(todo)}\n   (สโลว์×2 = ทำ AI Slow 2x หลังได้คลิป)\n\nเริ่มเลยไหม?")
        ensure_same_person()  # text only: a ghost of a known person is drawn from that person's face
        remake = set(forms_to_remake(existing))
        new_refs = [(c, n) for c, n in characters_needing_refs(project.get("context") or {}, project.get("scenes") or [])
                    if c["name"] not in existing or c["name"] in remake]
        scenes = project.get("scenes") or []
        missing = sum(1 for s in scenes if not (s.get("image") and os.path.isfile(s["image"])))
        sheets = sum(1 for grp in board_groups(scenes, project.get("direction"))
                     if any(not (scenes[i].get("image") and os.path.isfile(scenes[i]["image"])) for i in grp)
                     and not all(scenes[i].get("board") and os.path.isfile(scenes[i]["board"]) for i in grp)
                     and not any(scenes[i].get("board_skipped") for i in grp))
        total = len(new_refs) + sheets + missing
        if character_limit:
            new_refs = new_refs[:character_limit]
            sheets = missing = 0
            total = len(new_refs)
        if total == 0:
            return True
        people = "\n".join(f"   • {c['name']} — อยู่ใน {n} ฉาก" for c, n in new_refs[:20]) or "   (มีครบแล้ว)"
        if len(new_refs) > 20:
            people += f"\n   … และอีก {len(new_refs) - 20} ตัว"
        groups = [c["name"] for c in (project.get("context") or {}).get("characters", []) if is_group_character(c)]
        quota = ("\n⚠ เกิน 120 รูป จะใช้มากกว่า 1 วัน (หยุดรอเมื่อโควตาหมด แล้วกดทำต่อได้)" if total > 120
                 else "\nChatGPT สร้างรูปได้ประมาณ 120 รูปต่อวัน ถ้าโควตาหมดระหว่างทาง โปรแกรมจะหยุดรอ แล้วกดทำต่อได้")
        if project.get("image_provider") == "snapgen":
            quota = (f"\nสร้างรูปผ่าน {SNAPGEN_LABEL}"
                     f"\nราคาปัจจุบัน {snapgen_image_price_note(total)}"
                     "\nโปรแกรมบันทึกยอดเครดิตจริงจาก History หลังสร้างเสร็จ")
        elif project.get("image_provider") == "qwen":
            quota = ("\nสร้างรูปด้วย Qwen 2.1 ใน ComfyUI บนเครื่องนี้ ไม่ใช้เครดิต SnapGen"
                     "\nแนบเรฟตามฉากเหมือนเดิม ประมวลผลทีละรูปตามคิว GPU")
        elif project.get("image_provider") == "per_stage":
            quota = ("\nเลือกผู้สร้างรูปแยกตามหัวข้อ: รูปตัวละคร / สตอรี่ชีต / รูปฉาก"
                     "\nเลือกได้ GPT Chrome / SnapGen API / Qwen ในเครื่อง"
                     f"\nSnapGen API: {snapgen_image_price_note()}; โปรแกรมบันทึกเครดิตจริงจาก History")
        return consent(
            "เล่าภาพ — ยืนยันใช้เครดิต",
            f"วางแผนเสร็จแล้ว จะสร้างรูปทั้งหมด {total} รูป\n\n"
            f"รูปตัวละคร {len(new_refs)} รูป (เฉพาะตัวละครที่ปรากฏในฉาก):\n{people}\n"
            + (f"   ไม่ทำรูปให้กลุ่มคน: {', '.join(groups)}\n" if groups else "")
            + (f"\nสตอรี่ชีต {sheets} รูป (ชีตละ 9 ฉาก ให้ภาพติดกันต่อเนื่อง)" if sheets else "")
            + f"\nรูปฉาก {missing} รูป (เปลี่ยนภาพเฉลี่ยทุก {project['duration'] / max(1, len(project.get('scenes') or [1])):.0f} วินาที)\n"
            + (f"คลิปวิดีโอ {sum(1 for x in project.get('scenes') or [] if not (x.get('clip') and os.path.isfile(x['clip'])))} คลิป "
               f"ด้วย {project.get('video_model')} คลิปละ {project.get('clip_seconds'):g} วินาที (ใช้เครดิตวิดีโอตามโมเดล)\n"
               if video_mode else "")
            + quota + "\n\nเริ่มสร้างรูปเลยไหม?")

    def last_style_file() -> Path:
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / "Tidmunz Studio" / "snapgen_data" / "narrate_last_style.json"

    def last_style() -> str:
        try:
            value = json.loads(last_style_file().read_text(encoding="utf-8")).get("style")
            return value if value in STYLES else "ปกติ"
        except (OSError, ValueError, AttributeError):
            return "ปกติ"

    def remember_style(value: str) -> None:
        try:
            last_style_file().parent.mkdir(parents=True, exist_ok=True)
            last_style_file().write_text(json.dumps({"style": value}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def ask_style():
        """Pick the picture style for this story; the last one used is selected."""
        dialog = tk.Toplevel(page)
        dialog.title("เลือกสไตล์ภาพของเรื่องนี้")
        dialog.transient(page.winfo_toplevel())
        dialog.resizable(False, False)
        choice = tk.StringVar(value=style_var.get() if style_var.get() in STYLES else last_style())
        result = {"value": None}
        tk.Label(dialog, text="เรื่องนี้ใช้สไตล์ภาพแบบไหน?", font=("Segoe UI", 11, "bold")).pack(padx=18, pady=(14, 6), anchor="w")
        for name in STYLES:
            tk.Radiobutton(dialog, text=name, variable=choice, value=name, font=("Segoe UI", 10)).pack(padx=24, anchor="w")
        tk.Label(dialog, text=f"(ครั้งก่อนใช้: {last_style()})", fg="#667085").pack(padx=18, pady=(6, 0), anchor="w")
        buttons = tk.Frame(dialog)
        buttons.pack(fill="x", padx=18, pady=12)

        def ok():
            result["value"] = choice.get()
            remember_style(choice.get())
            dialog.destroy()
        tk.Button(buttons, text="เริ่มด้วยสไตล์นี้", command=ok, bg="#2563EB", fg="white").pack(side="right")
        tk.Button(buttons, text="ยกเลิก", command=dialog.destroy).pack(side="right", padx=6)
        dialog.grab_set()
        dialog.wait_window()
        return result["value"]

    def start_pipeline(only=None, character_limit=None, *, image_provider_choice=None):
        if image_provider_choice not in (None, "gpt_web", "snapgen"):
            raise ValueError("auto_start รองรับ provider เฉพาะ gpt_web หรือ snapgen")
        if video_mode and only == "video":
            project = state["project"]
            if not project.get("done", {}).get("effects"):
                review = state.get("_premerge_effect_review")
                if not callable(review):
                    raise RuntimeError("ต้องเลือกเสียงเอฟเฟกต์ก่อนกดตัดต่อ")
                scenes = project.get("scenes") or []
                durations = segment_durations(
                    [scene["start"] for scene in scenes], float(project["duration"]))
                project["effect_review_pending"] = True
                state["effect_review_pending"] = True
                save_project()
                chosen = review(scenes, durations, ffmpeg_path())
                if chosen is None:
                    log("⏸ หยุดแล้ว — ยังไม่ได้ยืนยันเสียงเอฟเฟกต์ ไม่มีการเรนเดอร์")
                    return
                project["effect_selected_clips"] = chosen
                project.setdefault("done", {})["effects"] = True
                save_project()
                log("⏸ เลือกเสียงแล้ว — กด ▶ ทำต่ออีกครั้งเพื่อเริ่มตัดต่อ")
                return
            render_video_selected()
            return
        project = state["project"]
        if state["busy"]:
            return
        if project and not video_mode:
            restored = relink_scene_images(project, state["folder"])
            if restored:
                save_project()
                refresh_table()
                log("ใช้รูปเดิมที่มีอยู่แล้ว — ฉาก " + ", ".join(map(str, restored)))
        state["history_renewed"] = False  # a lost chat may be replaced once per run
        if not project or not project.get("script"):
            messagebox.showinfo("เล่าภาพ", "เลือกไฟล์บทก่อน", parent=page)
            return
        if not project.get("audio"):
            messagebox.showinfo("เล่าภาพ", "เลือกไฟล์เสียงบรรยายก่อน", parent=page)
            return
        # The video Auto worker now owns Context and Ref preparation.
        # Never block on missing Prompt-Ref/refs before the worker can create them.
        if video_mode and not project.get("style_chosen"):
            project["style_chosen"] = True  # honor the style already shown in Auto
        if only is None and not project.get("style_chosen") and not any(
                s.get("image") for s in project.get("scenes") or []):
            # Before the style shapes the characters and pictures, ask once (people forget to switch it).
            chosen = ask_style()
            if chosen is None:
                return
            style_var.set(chosen)
            project["style_chosen"] = True
        if only is None and audio_changed():
            log("ไฟล์เสียงถูกเปลี่ยน (ตัดใหม่) หลังถอดเสียงไว้ — ถอดเสียงใหม่และวางแผนใหม่ (รูป/คลิปเดิมไม่ถูกใช้)")
            project["scenes"] = []
            project.pop("direction", None)
            project.pop("planned_windows", None)
            for key in ("transcribe", "plan", "storyboard", "images", "motion", "clips", "video"):
                project["done"].pop(key, None)
            try:
                project["duration"] = media_duration(project["audio"])
            except Exception:
                pass
        aspect = desired_aspect()
        if project.get("scenes") and project.get("aspect") and project["aspect"] != aspect:
            if video_mode:
                # Shots are framed for the picture shape: plan again (text only), then new pictures and clips.
                if not messagebox.askyesno(
                        "ออโต้", f"เปลี่ยนสัดส่วนเป็น {aspect} — จะวางแผนช็อตใหม่ให้เหมาะกับภาพ{'แนวตั้ง' if aspect == '9:16' else 'แนวนอน'} "
                        "แล้วสร้างรูปและคลิปใหม่ทั้งหมด (บทกับเสียงที่ถอดไว้ใช้ต่อได้) ต่อไหม?", parent=page):
                    return
                project["scenes"] = []
                project.pop("direction", None)
                for key in ("plan", "images", "motion", "clips", "video"):
                    project["done"].pop(key, None)
            else:
                if not messagebox.askyesno("เล่าภาพ", "เปลี่ยนสัดส่วนภาพ ต้องสร้างรูปฉากใหม่ทั้งหมด ต่อไหม?", parent=page):
                    return
                for scene in project["scenes"]:
                    scene.pop("image", None)
                    scene.pop("clip", None)
                for key in ("images", "motion", "clips"):
                    project["done"].pop(key, None)
        new_style = style_var.get() if style_var.get() in STYLES else "ปกติ"
        if (project.get("scenes") and any(s.get("image") for s in project["scenes"])
                and (project.get("style_mode") or "ปกติ") != new_style and only is None):
            # Pictures carry the look, so a new style needs new pictures (the plan stays).
            if not messagebox.askyesno("เล่าภาพ", f"เปลี่ยนสไตล์เป็น \"{new_style}\" ต้องสร้างรูปฉากใหม่ทั้งหมด ต่อไหม?", parent=page):
                return
            for scene in project["scenes"]:
                scene.pop("image", None)
                scene.pop("clip", None)
            for key in ("images", "motion", "clips"):
                project["done"].pop(key, None)
        if video_mode:
            if only not in (None, "analysis", "context", "ref_characters") and not attachment_folder():
                messagebox.showinfo("ออโต้", "ขั้นตอนนี้ต้องมีโฟลเดอร์เรฟก่อน — เริ่ม Auto ปกติเพื่อสร้าง Context/Ref อัตโนมัติ", parent=page)
                return
            # Plans made for one fixed clip length (before grok-lower 6/10/15 + Slow 2x) need re-planning.
            chosen_model = project.get("video_model")
            keeps_choice = chosen_model in (VIDEO_GROK_LOWER_MODEL, VIDEO_GROK_LITE_MODEL, VIDEO_MUSE_MODEL, *SEEDANCE_MODELS)
            changed_clip = bool(project.get("done", {}).get("plan") and (
                (not keeps_choice and chosen_model != VIDEO_AUTO_MODEL)
                or (not economy_on() and economy_auto_clip_choice(project) != int(project.get("planned_clip_choice") or 0))))
            project.update({"clip_seconds": VIDEO_AUTO_AVG_SECONDS,
                            "video_model": chosen_model if keeps_choice else VIDEO_AUTO_MODEL})
        else:
            changed_clip = False
        wanted = desired_count()
        if project.get("done", {}).get("plan") and only is None and (
                changed_clip or int(project.get("image_count", wanted)) != wanted):
            what = "ความยาวคลิป" if changed_clip else "จำนวนรูป"
            if not messagebox.askyesno(
                    "เล่าภาพ", f"เปลี่ยน{what}แล้ว ต้องวางแผนฉากใหม่ (รูปและคลิปเดิมจะไม่ถูกใช้) ต่อไหม?", parent=page):
                return
            project["scenes"] = []
            project.pop("direction", None)
            for key in ("plan", "images", "motion", "clips", "video"):
                project["done"].pop(key, None)
        if video_mode and not project.get("done", {}).get("plan") and project.get("done", {}).get("transcribe"):
            # Dialogue shots are cut at word times; older transcripts have none: listen again (local, free).
            transcript = Path(state["folder"]) / "transcript.json"
            try:
                has_words = any(s.get("words") for s in json.loads(transcript.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                has_words = False
            if not has_words and script_dialogues(story_script()):
                project["done"].pop("transcribe", None)
        project["image_count"] = wanted
        if (video_mode and not project.get("auto_progress_version")
                and not any(project.get("done", {}).values())
                and not project.get("scenes")):
            project["auto_progress_version"] = "one_page"
        if not video_mode:
            project["film"] = bool(film_var.get())  # what the checkbox shows is what the video gets
        project.update({"aspect": aspect,
                        "subtitles": bool(subtitle_var.get()),
                        "style_mode": style_var.get() if style_var.get() in STYLES else "ปกติ"})
        project["done"].pop("video", None)
        follow_active_account()
        save_project()
        if video_mode:
            toggle_settings(False)
        state["busy"], state["stop"] = True, False
        for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
            state.pop(transient, None)
        start_btn.config(state="disabled")

        def worker():
            current = None
            try:
                if video_mode:
                    state.pop("snapgen_credit_acceptance", None)
                    for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
                        state.pop(transient, None)
                    ui(refresh_snapgen_credit_warning)
                    project.setdefault("image_stage_providers", {}).pop("images", None)
                    if image_provider_choice is not None:
                        project["image_stage_providers"]["images"] = image_provider_choice
                keys = [only] if only else [k for k, _t, _w in stages]
                if (video_mode and only is None and stages is VIDEO_STAGES
                        and project.get("auto_progress_version") != "one_page"
                        and (project.get("scenes") or any(project.get("done", {}).values()))):
                    # Legacy partial films must not unexpectedly regenerate Ref
                    # sheets or repeat Prompt-Ref analysis on resume.
                    keys = [k for k, _t, _w in LEGACY_VIDEO_STAGES]
                # Project follow-up is optional and can still be invoked through the
                # installed ChatGPT extension; it must never gate Auto production.
                confirmed = False
                for key in keys:
                    current = key
                    if project["done"].get(key) and key != "video":
                        continue
                    if key in ("characters", "storyboard", "images"):
                        state["active_image_stage"] = key
                        image_provider_for(key)
                    if key in ("characters", "storyboard", "images") and not confirmed:
                        # Full Auto runs without review must not wait for another Continue.
                        needs_confirmation = not video_mode or bool(only) or review_var.get()
                        if needs_confirmation and not confirm_credits(character_limit=character_limit):
                            log("⏸ ยังไม่สร้างรูป — แผนฉากยังอยู่ แก้แล้วกดเริ่มเพื่อทำต่อได้")
                            ui(stage_var.set, "รอยืนยันก่อนสร้างรูป")
                            return
                        confirmed = True
                    ui(refresh_stages, key)
                    log(f"▶ {dict((k, t) for k, t, _w in stages)[key]}")
                    try:
                        if key == "characters" and character_limit:
                            stage_characters(limit=character_limit)
                        elif video_mode and only is None and key == "motion":
                            STAGE_FUNCS["clips"]()
                            project["done"]["clips"] = True
                        else:
                            STAGE_FUNCS[key]()
                    except RateLimited as exc:
                        if not ask_image_limit_fallback(key, exc):
                            raise
                        if key == "characters" and character_limit:
                            stage_characters(limit=character_limit)
                        else:
                            STAGE_FUNCS[key]()
                    except ImageProviderError as exc:
                        provider = image_provider_for(key)
                        if (video_mode and key in ("storyboard", "images") and provider == "snapgen"
                                and snapgen_temporarily_unavailable(exc)):
                            if key == "storyboard":
                                project["storyboard_provider"] = "gpt_web"
                            else:
                                project.setdefault("image_stage_providers", {})[key] = "gpt_web"
                            save_project()
                            log(f"SnapGen ไม่พร้อมให้บริการ — เปลี่ยน {key} ไปใช้ GPT Web และทำเฉพาะรูปที่ยังขาด")
                            STAGE_FUNCS[key]()
                        elif (video_mode and key in ("storyboard", "images") and provider == "gpt_web"
                              and ask_image_limit_fallback(key, exc)):
                            STAGE_FUNCS[key]()
                        else:
                            raise
                    if not (key == "characters" and character_limit):
                        project["done"][key] = True
                    save_project()
                    ui(refresh_stages)
                    if key == "effects" and video_mode and not only:
                        # Never fall through to render from effects selection.
                        state["effect_review_pending"] = True
                        project["effect_review_pending"] = True
                        save_project()
                        set_progress("effects", 1.0, "เลือกเสียงเอฟเฟกต์แล้ว · รอกด ▶ ทำต่อเพื่อตัดต่อ")
                        log("⏸ ถึงขั้นเลือกเสียงเอฟเฟกต์แล้ว — ห้ามรวม/เรนเดอร์โดยอัตโนมัติ")
                        return
                    if key == "plan" and review_var.get() and not only:
                        set_progress("plan", 1.0, "หยุดให้ตรวจแผน — แก้พรอมต์ได้ แล้วกดเริ่มเพื่อทำต่อ")
                        log("⏸ แผนพร้อมแล้ว ตรวจ/แก้ แล้วกด ▶ เริ่ม เพื่อสร้างรูปต่อ")
                        return
                if character_limit:
                    ui(stage_var.set, "ลองรูปตัวละครแล้ว — กดทำต่อเพื่อทำขั้นที่เหลือ")
                    return
                ui(lambda: (bar.configure(value=100), stage_var.set("เสร็จแล้ว 100%")))
                ui(detail_var.set, f"วิดีโอ: {project.get('last_video', '')}")
                notify = g.get("_snapgen_notify_done")
                if callable(notify):
                    ui(notify)
            except Stopped:
                log("⏸ หยุดแล้ว — กดเริ่มเพื่อทำต่อจากจุดเดิม")
                ui(stage_var.set, "หยุดแล้ว (ทำต่อได้)")
            except RateLimited as exc:
                if getattr(exc, "image_generation", False):
                    log("⛔ " + str(exc).splitlines()[0])
                    ui(stage_var.set, "ติดลิมิตสร้างรูป — กด ▶ ทำต่อ หลังเวลารีเซ็ต (งานที่ทำแล้วเก็บไว้ครบ)")
                    ui(detail_var.set, " ".join(str(exc).splitlines()[1:3]))
                else:
                    log("⛔ " + str(exc).splitlines()[0])
                    ui(stage_var.set, "ChatGPT จำกัดคำขอชั่วคราว — รอสักครู่แล้วกด ▶ ทำต่อ (งานที่ทำแล้วเก็บไว้ครบ)")
                    ui(detail_var.set, str(exc)[:200])
            except Exception as exc:
                log(f"❌ {current}: {exc}")
                ui(stage_var.set, "ติดปัญหา — แก้แล้วกดเริ่มเพื่อทำต่อ")
                ui(detail_var.set, str(exc)[:200])
            finally:
                save_project()
                state["busy"] = False
                state.pop("auto_yes", None)  # the next run asks again before spending credit
                state.pop("active_image_stage", None)
                ui(lambda: start_btn.config(state="normal", text="▶ ทำต่อ"))
                ui(refresh_all)
        threading.Thread(target=worker, daemon=True).start()

    def redo_from(title):
        """Do one stage again and every stage after it; earlier stages are kept."""
        project = state["project"]
        if state["busy"] or not project:
            return
        keys = [k for k, _t, _w in stages]
        titles = {t: k for k, t, _w in stages}
        if title not in titles:
            return
        redo = keys[keys.index(titles[title]):]
        names = ", ".join(t for k, t, _w in stages if k in redo)
        if not messagebox.askyesno(
                "ทำใหม่ตั้งแต่ขั้น", f"จะทำใหม่: {names}\nขั้นก่อนหน้านั้นเก็บไว้ใช้ต่อ\n\n"
                + ("รูป/คลิปเดิมของช็อตจะไม่ถูกใช้ (ไฟล์ยังอยู่ในโฟลเดอร์)\n\n" if {"plan", "images", "clips"} & set(redo) else "")
                + "เริ่มเลยไหม?", parent=page):
            return
        for key in redo:
            project["done"].pop(key, None)
        if "context" in redo:
            project.pop("context", None)
            project.pop("ghosts", None)
            project["force_new_context"] = True
        if "transcribe" in redo:
            try:
                (Path(state["folder"]) / "transcript.json").unlink()
            except OSError:
                pass
        if "plan" in redo:
            project["scenes"] = []
            project.pop("direction", None)
            project.pop("planned_windows", None)
        for scene in project.get("scenes") or []:
            if "storyboard" in redo:
                scene.pop("board", None)
                scene.pop("board_skipped", None)
            if "images" in redo:
                for key in ("image", "bad", "error"):
                    scene.pop(key, None)
            if "motion" in redo:
                scene.pop("motion_image", None)
            if "clips" in redo or "images" in redo:
                for key in ("clip", "clip_normal", "clip_error", "clip_fallback"):
                    scene.pop(key, None)
        if "images" in redo:
            project["images_verified"] = False
        save_project()
        refresh_all()
        log(f"↺ ทำใหม่ตั้งแต่ {title}")
        start_pipeline()

    def reset_history():
        """The only way this story gets a second GPT history: the user asks for it."""
        project = state["project"]
        if state["busy"] or not project:
            return
        if not messagebox.askyesno(
                "เล่าภาพ — เริ่มประวัติ GPT ใหม่",
                "ทุกขั้นของเรื่องนี้ใช้ประวัติ GPT เดียวกัน\n"
                "เริ่มใหม่เฉพาะเมื่อประวัติเดิมหายหรือใช้งานไม่ได้เท่านั้น\n\n"
                "แผนฉาก รูปตัวละคร และรูปที่ทำแล้วยังอยู่ครบ ประวัติใหม่จะได้รับบทและ Context ก่อนทำงานต่อ\n\nเริ่มประวัติใหม่ไหม?",
                parent=page):
            return
        project["conversation"] = {}
        project["image_chat"] = {}  # the picture chats were in the old account / history too
        project["history_seeded"] = False
        save_project()
        log("เริ่มประวัติ GPT ใหม่แล้ว — กดเริ่มเพื่อทำต่อ (จะส่งบทและ Context เข้าประวัติใหม่ก่อน)")

    def request_stop():
        state["redraw_queue"] = []
        state["clip_redo_queue"] = []
        if state["busy"]:
            state["stop"] = True
            log("กำลังหยุดหลังขั้นตอนย่อยที่ทำอยู่ ...")

    def story_script() -> str:
        """The story's script text, even after its file was moved or renamed.

        A copy is kept in the project folder (บท.txt) each time the file is read; when the file is
        gone, the copy is used, or a file with the same name is looked up in the usual places."""
        project, folder = state["project"], Path(state["folder"])
        if project.get("part_text"):
            return project["part_text"]  # cut from the whole story to match this narration
        copy = folder / "บท.txt"
        try:
            text = read_script(project["script"])
            if not copy.is_file() or copy.read_text(encoding="utf-8") != text:
                copy.write_text(text, encoding="utf-8")
            return text
        except OSError:
            pass
        name = Path(str(project.get("script") or "")).name
        home = Path.home()
        places = [folder, home / "Downloads", home / "Desktop", home / "Documents", home / "OneDrive"]
        places += [Path(f"{d}:/") for d in "DEFGH" if Path(f"{d}:/").exists()]
        for place in places:
            if not name or not place.is_dir():
                continue
            for depth in ("", "*/", "*/*/", "*/*/*/"):
                for found in place.glob(depth + name):
                    try:
                        text = read_script(found)
                    except Exception:
                        continue
                    log(f"ไฟล์บทถูกย้าย — ใช้ไฟล์ที่เจอ: {found}")
                    project["script"] = str(found)
                    save_project()
                    copy.write_text(text, encoding="utf-8")
                    return text
        if copy.is_file():
            log("ไม่พบไฟล์บทเดิม — ใช้สำเนาบทที่เก็บไว้ในโฟลเดอร์โปรเจกต์")
            return copy.read_text(encoding="utf-8")
        raise RuntimeError(f"ไม่พบไฟล์บท {name} (ถูกย้ายหรือลบ) — เปิดบทใหม่จากปุ่มเลือกบท แล้วกดทำต่อ")

    def _mtime(path) -> float:
        try:
            return os.path.getmtime(str(path)) if path else 0.0
        except OSError:
            return 0.0

    def edit_current_selected():
        selected = table.selection()
        if state["busy"] or len(selected) != 1:
            messagebox.showinfo("แก้รูปเดิม", "หยุดงานก่อน แล้วเลือกช็อตเดียวในตาราง", parent=page)
            return
        wish = simpledialog.askstring("แก้รูปเดิม", "เปลี่ยนรายละเอียดอะไรในภาพนี้?\nถ้าหน้าตา/ผม/ชุดไม่ตรงเรฟ ใช้ปุ่ม ‘แก้ให้ตรงเรฟ’", parent=page)
        if wish and wish.strip():
            edit_scene_image(int(selected[0]), wish.strip())

    def repair_identity_selected():
        project = state.get("project")
        selected = table.selection()
        if not project or state["busy"] or len(selected) != 1:
            messagebox.showinfo("แก้ให้ตรงเรฟ", "หยุดงานก่อน แล้วเลือกช็อตเดียวในตาราง", parent=page)
            return
        if video_mode:
            try:
                sync_auto_context()
            except (RuntimeError, OSError, ValueError) as exc:
                messagebox.showerror("Context ของ Auto", str(exc), parent=page)
                return
        index = int(selected[0])
        scene = project["scenes"][index]
        if not Path(scene.get("image") or "").is_file():
            messagebox.showinfo("แก้ให้ตรงเรฟ", "ช็อตนี้ยังไม่มีรูปให้แก้", parent=page)
            return
        contexts, names, scene_has_character = identity_repair_context_options(scene, project.get("context"), include_all=video_mode)
        if not names:
            messagebox.showinfo("แก้ให้ตรงเรฟ", "Context ของโปรเจกต์ยังไม่มีรายชื่อตัวละคร", parent=page)
            return
        pending = (project.get("identity_repairs_pending") or {}).get(str(index)) or scene.get("identity_repair") or {}
        win = tk.Toplevel(page)
        win.title(f"แก้ให้ตรงเรฟ — ช็อต {index + 1}")
        win.geometry("800x620")
        win.transient(root)
        selected_targets = {t["character"]: t for t in identity_repair_targets(pending) if t["character"] in contexts}
        names = list(dict.fromkeys(names))
        character = tk.StringVar(value=next(iter(selected_targets), names[0] if scene_has_character else "เลือกตัวละคร"))
        chosen_refs = []
        active_character = [None]
        tk.Label(win, text="เลือกตัวละครทีละคน เพิ่มเรฟได้หลายรูป แล้วแก้พร้อมกันในภาพเดียว", anchor="w").pack(fill="x", padx=12, pady=8)
        menu = ttk.Combobox(win, textvariable=character, values=names, state="readonly")
        menu.pack(fill="x", padx=12)
        if video_mode:
            tk.Label(win, text="เรฟที่เลือกจะบันทึกเมื่อสลับตัวละครหรือกดแก้ภาพ ไม่ต้องเพิ่มซ้ำ", anchor="w").pack(fill="x", padx=12)
        ref_label = tk.StringVar(value="")
        row = tk.Frame(win); row.pack(fill="x", padx=12, pady=5)
        tk.Label(row, textvariable=ref_label, anchor="w", wraplength=560, justify="left").pack(side="left", fill="x", expand=True)
        def refresh_refs():
            ref_label.set(" · ".join(Path(p).name for p in chosen_refs) or "ยังไม่ได้เลือกเรฟ")
        def browse():
            paths = filedialog.askopenfilenames(parent=win, title=f"เรฟของ {character.get()} (เลือกหลายรูปได้)",
                    initialdir=attachment_folder() or state["folder"],
                    filetypes=[("รูปภาพ", "*.png *.jpg *.jpeg *.webp")])
            if paths:
                chosen_refs[:] = list(dict.fromkeys([*chosen_refs, *paths]))
                refresh_refs()
        tk.Button(row, text="เพิ่มรูปเรฟ…", command=browse).pack(side="left", padx=4)
        def clear_refs():
            chosen_refs.clear()
            if video_mode:
                selected_targets.pop(active_character[0], None)
                refresh_targets()
            refresh_refs()
        tk.Button(row, text="ล้างเรฟ", command=clear_refs).pack(side="left")
        tk.Label(win, text="Context ของตัวละครที่เลือก", anchor="w").pack(fill="x", padx=12)
        context_box = tk.Text(win, height=5, wrap="word", font=("TkDefaultFont", 9))
        context_box.pack(fill="x", padx=12, pady=4)
        tk.Label(win, text="รายละเอียดที่ต้องแก้ของตัวละครนี้", anchor="w").pack(fill="x", padx=12)
        notes = tk.Entry(win); notes.pack(fill="x", padx=12, pady=4)
        tk.Label(win, text="รายการตัวละครที่จะส่งแก้พร้อมกัน (คลิกแถวเพื่อแก้รายการ)", anchor="w").pack(fill="x", padx=12)
        targets_box = tk.Listbox(win, height=5, exportselection=False)
        targets_box.pack(fill="both", expand=True, padx=12, pady=4)
        def refresh_targets():
            targets_box.delete(0, tk.END)
            for name, target in selected_targets.items():
                targets_box.insert(tk.END, f"{name} — {len(target['references'])} รูป: " +
                                   ", ".join(Path(p).name for p in target["references"]))
        def character_changed(_event=None):
            name = character.get()
            old_name = active_character[0]
            if video_mode and old_name and old_name != name and chosen_refs:
                if not add_target(old_name):
                    character.set(old_name)
                    return
            if video_mode and old_name == name:
                return
            active_character[0] = name
            context_box.config(state="normal"); context_box.delete("1.0", tk.END)
            if name in contexts:
                context_box.insert("1.0", character_description(contexts[name]) or json.dumps(contexts[name], ensure_ascii=False, indent=2))
            context_box.config(state="disabled")
            notes.delete(0, tk.END)
            previous = selected_targets.get(name, {})
            candidates = (character_ref_files(attachment_folder(), [name]) if video_mode and name in contexts
                          else match_reference_files(name, attachment_folder()))
            chosen_refs[:] = previous.get("references") or ([candidates[0][1]] if len(candidates) == 1 else [])
            notes.insert(0, previous.get("notes") or "")
            refresh_refs()
        def add_target(name=None):
            name = name or character.get()
            if name not in contexts or not chosen_refs:
                messagebox.showerror("แก้ให้ตรงเรฟ", "เลือกตัวละครและรูปเรฟก่อนเพิ่มรายการ", parent=win)
                return False
            try:
                from PIL import Image
                paths = []
                for raw in chosen_refs:
                    path = Path(raw).resolve()
                    if not path.is_file() or path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp") or path == Path(scene["image"]).resolve():
                        raise ValueError("เลือกเรฟตัวละครที่เป็นรูปสมบูรณ์ แยกจากรูปฉาก")
                    with Image.open(path) as img:
                        img.verify()
                    paths.append(str(path))
                other = {p for n,t in selected_targets.items() if n != name for p in t["references"]}
                if other.intersection(paths):
                    raise ValueError("รูปเรฟเดียวกันถูกเลือกให้ตัวละครคนอื่นแล้ว")
                if video_mode:
                    other_digests = {file_digest(p) for p in other if Path(p).is_file()}
                    source_digest = file_digest(scene["image"])
                    seen = set()
                    unique = []
                    for path in paths:
                        digest = file_digest(path)
                        if digest in other_digests:
                            raise ValueError("รูปเรฟเดียวกันถูกเลือกให้ตัวละครคนอื่นแล้ว")
                        if digest == source_digest:
                            raise ValueError("เลือกเฉพาะเรฟตัวละคร ไม่ใช่รูปช็อตเดิม")
                        if digest not in seen:
                            seen.add(digest)
                            unique.append(path)
                    paths = unique
                    chosen_refs[:] = paths
                    refresh_refs()
            except Exception as exc:
                messagebox.showerror("แก้ให้ตรงเรฟ", str(exc), parent=win)
                return False
            selected_targets[name] = {"character": name, "references": list(dict.fromkeys(paths)),
                "context": json.loads(json.dumps(contexts[name])), "notes": notes.get().strip()}
            refresh_targets()
            return True
        def pick_target(_event=None):
            rows = targets_box.curselection()
            if rows:
                character.set(list(selected_targets)[rows[0]])
                character_changed()
        def remove_target():
            rows = targets_box.curselection()
            if rows:
                removed = list(selected_targets)[rows[0]]
                selected_targets.pop(removed, None)
                if character.get() == removed:
                    chosen_refs.clear()
                    active_character[0] = None
                    character.set("เลือกตัวละคร")
                    character_changed()
                refresh_targets()
        actions = tk.Frame(win); actions.pack(fill="x", padx=12)
        tk.Button(actions, text="เพิ่ม / อัปเดตตัวละครนี้", command=add_target).pack(side="left")
        tk.Button(actions, text="นำตัวละครที่เลือกออก", command=remove_target).pack(side="left", padx=5)
        menu.bind("<<ComboboxSelected>>", character_changed)
        targets_box.bind("<<ListboxSelect>>", pick_target)
        character_changed()
        refresh_targets()
        def accept():
            if video_mode and chosen_refs and character.get() in contexts:
                if not add_target():
                    return
            if not selected_targets and not add_target():
                return
            # Validate all restored records again, before the provider chooser.
            try:
                from PIL import Image
                used = set()
                used_digests = set()
                for target in selected_targets.values():
                    if not target["references"]:
                        raise ValueError("มีตัวละครที่ยังไม่มีเรฟ")
                    for raw in target["references"]:
                        path = Path(raw).resolve()
                        if path == Path(scene["image"]).resolve() or path in used or not path.is_file():
                            raise ValueError("เรฟหาย ซ้ำ หรือเป็นรูปฉาก — ตรวจรายการตัวละครก่อนส่ง")
                        with Image.open(path) as img:
                            img.verify()
                        used.add(path)
                        if video_mode:
                            digest = file_digest(path)
                            if digest == file_digest(scene["image"]) or digest in used_digests:
                                raise ValueError("เรฟซ้ำหรือเป็นรูปช็อตเดิม — ตรวจรายการก่อนส่ง")
                            used_digests.add(digest)
            except Exception as exc:
                messagebox.showerror("แก้ให้ตรงเรฟ", str(exc), parent=win)
                return
            record = {"targets": list(selected_targets.values())}
            win.destroy()
            repair_identity(index, record)
        tk.Button(win, text="แก้ทุกตัวละครในรายการ — เลือกผู้สร้างรูปในขั้นถัดไป (อาจใช้เครดิต)", command=accept,
                  bg="#2563EB", fg="white").pack(fill="x", padx=12, pady=10)
        win.grab_set()

    def repair_identity(index, record, provider_choice=None, snapgen_credit_consent=False):
        project = state["project"]
        if state["busy"]:
            return
        scene = project["scenes"][index]
        source = scene.get("image")
        targets = identity_repair_targets(record)
        refs = identity_repair_refs(record)
        if not source or not Path(source).is_file() or not targets or not refs or any(
                not t["references"] for t in targets) or any(not Path(p).is_file() for p in refs):
            messagebox.showerror("แก้ให้ตรงเรฟ", "รูปฉากหรือเรฟถูกย้าย/ลบ — เลือกใหม่ก่อนใช้เครดิต", parent=page)
            return
        import hashlib
        source_digest = file_digest(source)
        if video_mode and any(file_digest(p) == source_digest for p in refs):
            messagebox.showerror("แก้ให้ตรงเรฟ", "รูปเรฟมีภาพช็อตเดิมอยู่ — เลือกเฉพาะเรฟตัวละคร", parent=page)
            return
        fingerprint = hashlib.sha256(Path(source).read_bytes() + b"".join(
            hashlib.sha256(Path(p).read_bytes()).digest() for p in refs)
            + json.dumps(record, ensure_ascii=False, sort_keys=True).encode()
            + (b"fresh-reference-only-v1" if video_mode else b"")).hexdigest()[:12]
        name = f"scene_{index + 1:03d}_identity_{fingerprint}"
        state["busy"], state["stop"] = True, False
        for key in ("snapgen_credit_acceptance", "motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
            state.pop(key, None)
        project.setdefault("image_stage_providers", {}).pop("images", None)
        if video_mode and provider_choice in VIDEO_AUTO_SCENE_PROVIDER_LABELS:
            project.setdefault("image_stage_providers", {})["images"] = provider_choice
        warning = project.get("snapgen_credit_warning")
        if (video_mode and provider_choice == "snapgen" and snapgen_credit_consent
                and credit_consent_required(project, None)):
            state["snapgen_credit_acceptance"] = {
                "ceiling": (warning or {}).get("used_credit") or 0,
                "allow_unknown": (warning or {}).get("used_credit") is None
                                  or bool((warning or {}).get("unverified")),
            }
        state["active_image_stage"] = "images"
        project.setdefault("identity_repairs_pending", {})[str(index)] = record
        save_project()
        bar.configure(value=0)
        stage_var.set(f"กำลังแก้เรฟช็อต {index + 1} — รอเลือกผู้สร้างรูป")
        detail_var.set("กำลังเปิดตัวเลือก GPT Web (Chrome) / SnapGen API — กรุณาเลือกหนึ่งรายการ")
        start_btn.config(state="disabled", text="⏳ กำลังแก้เรฟ…")
        outcome = {"stage": "", "detail": "", "request_started": False}
        def worker():
            face_crop_paths = []
            try:
                check_stop()
                log(f"แก้เรฟช็อต {index + 1}: {', '.join(t['character'] for t in targets)} · {len(refs)} รูป · ส่ง Context ตัวละครครบ")
                provider = image_provider_for("images")
                provider_labels = VIDEO_AUTO_SCENE_PROVIDER_LABELS if video_mode else IMAGE_PROVIDER_LABELS
                provider_label = provider_labels.get(provider, provider)
                provider_wait = {
                    "gpt_web": "กำลังรอ GPT Web ผ่าน Chrome ส่งรูปกลับ — ดูสถานะ Chrome ด้านล่างได้",
                    "snapgen": "กำลังรอ SnapGen API สร้างและส่งรูปกลับ",
                    "qwen": "กำลังรอ Qwen ในเครื่องสร้างรูปเสร็จ",
                }.get(provider, "กำลังรอผู้สร้างรูปส่งผลกลับ")
                ui(lambda: (stage_var.set(f"แก้เรฟช็อต {index + 1} · {provider_label}"),
                            detail_var.set(provider_wait),
                            start_btn.config(text="⏳ รอผลแก้เรฟ…")))
                log(f"แก้เรฟช็อต {index + 1}: เลือก {provider_label} — {provider_wait}")
                check_stop()
                images_dir = Path(state["folder"]) / "images"
                images_dir.mkdir(parents=True, exist_ok=True)
                capacity = (16 if provider in ("snapgen", "qwen") else 6) - (0 if video_mode else 1)
                if len(refs) > capacity:
                    raise ImageProviderError(f"ผู้สร้างรูปนี้รับเรฟตัวละครได้ {capacity} รูป — เลือกเรฟให้น้อยลงก่อนส่ง")
                repair_targets = [dict(t) for t in targets]
                if video_mode:
                    for target in repair_targets:
                        target.pop("face_reference", None)
                for target in ([] if video_mode else repair_targets[:max(0, capacity - len(refs))]):
                    try:
                        import tempfile
                        from PIL import Image, ImageOps
                        with Image.open(target["references"][0]) as ref_image:
                            ref_image = ImageOps.exif_transpose(ref_image).convert("RGB")
                            face_crop = ref_image.crop((0, 0, ref_image.width, max(1, round(ref_image.height * 0.55))))
                        fd, face_crop_path = tempfile.mkstemp(prefix="tidmunz-identity-face-", suffix=".jpg")
                        os.close(fd)
                        face_crop_paths.append(face_crop_path)
                        face_crop.save(face_crop_path, format="JPEG", quality=94)
                        target["face_reference"] = face_crop_path
                    except Exception as exc:
                        log(f"สร้างภาพครอปใบหน้าไม่สำเร็จ จะใช้เรฟเต็มตามปกติ: {exc}")
                repair_record = ({"targets": repair_targets} if "targets" in record else repair_targets[0])
                outcome["request_started"] = True
                prompt = scene_prompt(scene)
                if video_mode:
                    prompt = (
                        "Create an image from scratch using the original shot prompt below. "
                        "Use the attached character references strictly for identity; do not edit or copy "
                        "any previous shot, reference pose or reference composition. "
                        "Follow the original prompt for camera, framing, action, setting, all other people "
                        "and story details. The selected identity references take priority for the corrected characters.\n\n"
                        + prompt
                    )
                out = make_image(prompt, refs, images_dir, name, project["aspect"],
                                 board=None if video_mode else source, identity_repair=repair_record,
                                 fresh_chat=video_mode, exact_identity_refs=video_mode)
                if scene.get("image") != source or file_digest(source) != source_digest:
                    raise ImageProviderError(f"รูปต้นฉบับเปลี่ยนระหว่างทำงาน — เก็บผลไว้ที่ {out} ยังไม่แทนรูปในโปรเจกต์")
                scene.setdefault("image_history", []).append({"image": source, "clip": scene.get("clip")})
                scene["image"] = out
                scene["identity_repair"] = record
                for key in ("error", "bad", "motion_image", "seen", "prompt_review", "clip", "clip_normal",
                            "clip_review", "clip_error", "clip_use_until", "clip_use_from", "clip_cuts"):
                    scene.pop(key, None)
                for key in ("motion", "clips", "video"):
                    project.setdefault("done", {}).pop(key, None)
                project["images_verified"] = False
                project["identity_repairs_pending"].pop(str(index), None)
                log(f"✓ แก้เรฟช็อต {index + 1} ได้รูปใหม่แล้ว — ตรวจภาพก่อนกดสร้างคลิป; เก็บรูป/คลิปเดิมไว้ในประวัติ")
                outcome.update(stage=f"แก้เรฟช็อต {index + 1} เสร็จแล้ว", detail="รูปใหม่บันทึกแล้ว ตรวจภาพก่อนกดสร้างคลิป")
            except Stopped:
                if outcome["request_started"]:
                    log("หยุดแก้เรฟ — รูปและคลิปเดิมยังอยู่; คำขอที่ส่งแล้วอาจยังทำงาน ตรวจผลก่อนส่งซ้ำ")
                    outcome.update(stage=f"หยุดแก้เรฟช็อต {index + 1}",
                                   detail="คำขอที่ส่งแล้วอาจยังทำงาน ตรวจผลก่อนส่งซ้ำ; รูปเดิมยังอยู่")
                else:
                    log("ยกเลิกแก้เรฟก่อนส่งรูป — ยังไม่ได้ส่งคำขอและรูปเดิมยังอยู่")
                    outcome.update(stage=f"ยกเลิกแก้เรฟช็อต {index + 1}", detail="ยังไม่ได้ส่งคำขอสร้างรูป")
            except Exception as exc:
                log(f"❌ แก้เรฟช็อต {index + 1}: {exc}")
                outcome.update(stage=f"แก้เรฟช็อต {index + 1} ไม่สำเร็จ — ตรวจข้อความ error ก่อนทำต่อ",
                               detail=str(exc)[:240])
            finally:
                for face_crop_path in face_crop_paths:
                    try:
                        Path(face_crop_path).unlink(missing_ok=True)
                    except OSError:
                        pass
                save_project()
                state["busy"] = False
                state.pop("active_image_stage", None)
                def finish_ui():
                    refresh_all()
                    if outcome["stage"]:
                        stage_var.set(outcome["stage"])
                        detail_var.set(outcome["detail"])
                    start_btn.config(state="normal", text="▶ ทำต่อ")
                ui(finish_ui)
        threading.Thread(target=worker, daemon=True).start()

    def reserve_manual_lane(kind, selected):
        """Two independent cloud lanes; reserve shots until their entire job settles."""
        with state["lock"]:
            lanes = state.setdefault("manual_lanes", {})
            if state["busy"] and not lanes:
                return False
            if kind in lanes or any(set(selected) & set(shots) for shots in lanes.values()):
                return False
            lanes[kind] = list(selected)
            state["busy"] = True
            if len(lanes) == 1:
                state["stop"] = False
            return True

    def release_manual_lane(kind):
        with state["lock"]:
            state.setdefault("manual_lanes", {}).pop(kind, None)
            state.setdefault("visible_jobs", {}).pop(kind, None)
            state["busy"] = bool(state["manual_lanes"])

    def regenerate_selected(only=None, ask=True):
        project = state["project"]
        selected = sorted(only if only is not None else (int(i) for i in table.selection()))
        if not project or not selected:
            messagebox.showinfo("เล่าภาพ", "เลือกฉากในตารางก่อน (คลิกแถว กด Ctrl เพื่อเลือกหลายฉาก)", parent=page)
            return
        if state["busy"] and (not state.get("manual_lanes") or "images" in state["manual_lanes"]
                or any(set(selected) & set(shots) for shots in state["manual_lanes"].values())):
            state.setdefault("redraw_queue", []).extend(selected)
            log(f"รอคิว: ฉาก {', '.join(str(i + 1) for i in selected)} จะเจนรูปใหม่ทันทีที่งานปัจจุบันเสร็จ")
            return
        if ask and not messagebox.askyesno("เล่าภาพ", f"สร้างรูปใหม่ {len(selected)} ฉาก (ใช้เครดิต {len(selected)} รูป)?", parent=page):
            return
        follow_active_account()
        if not reserve_manual_lane("images", selected):
            return
        for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
            state.pop(transient, None)

        def worker():
            before = {i: (project["scenes"][i].get("image"), _mtime(project["scenes"][i].get("image"))) for i in selected}
            try:
                if video_mode:
                    state.pop("snapgen_credit_acceptance", None)
                    for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
                        state.pop(transient, None)
                    ui(refresh_snapgen_credit_warning)
                    project.setdefault("image_stage_providers", {}).pop("images", None)
                stage_images(selected, selected_redraw=video_mode)
                if video_mode:
                    for i in selected:
                        if (project["scenes"][i].get("image"), _mtime(project["scenes"][i].get("image"))) != before[i]:
                            project["scenes"][i].pop("clip", None)
                    project["done"].pop("clips", None)
            except Exception as exc:
                log(f"❌ {exc}")
            finally:
                project["done"].pop("video", None)
                save_project()
                release_manual_lane("images")
                ui(refresh_all)
                # Only say "done" for shots that really got a new picture.
                made = [i + 1 for i in selected
                        if (project["scenes"][i].get("image"), _mtime(project["scenes"][i].get("image"))) != before[i]]
                failed = [i + 1 for i in selected if i + 1 not in made]
                if made:
                    log(f"สร้างรูปใหม่เสร็จ: ช็อต {', '.join(map(str, made))} — กด '{render_action_label}' เพื่อทำวิดีโออีกรอบ")
                if failed:
                    log(f"❌ ยังไม่ได้รูปใหม่: ช็อต {', '.join(map(str, failed))} — ดูข้อความ error ด้านบน")
        threading.Thread(target=worker, daemon=True).start()

    def fix_request(index: int, problem: str) -> str:
        """Ask GPT (in this story's history) to rewrite one shot so a seen problem does not happen again."""
        project = state["project"]
        scene = project["scenes"][index]
        notes = "; ".join(scene.get("fix_notes") or [])
        what = "วิดีโอ" if video_mode else "รูป"
        return (
            f"ช็อตที่ {index + 1} เจน{what}ออกมามีปัญหา: {problem}. "
            + (f"ปัญหาที่เคยเจอในช็อตนี้แล้ว (ห้ามกลับมาอีก): {notes}. " if notes else "")
            + f"เขียนคำสั่ง{what}ช็อตนี้ใหม่แบบเข้มงวด ให้ปัญหานี้ไม่เกิดอีกแน่นอน แต่ยังเป็นช็อตเดิมของเรื่องเดิม: "
            "คงเหตุการณ์ตามคำบรรยาย ตัวละครเดิม สถานที่เดิม อารมณ์ และความต่อเนื่องกับช็อตก่อน/หลัง "
            + ("และคงองค์ประกอบ ขนาดภาพ มุมกล้อง ตำแหน่งตัวละครตามสตอรี่บอร์ด/ภาพแรกเดิมของช็อตนี้ แก้เฉพาะสิ่งที่เป็นปัญหา. "
               if video_mode else "และคงขนาดภาพ มุมกล้องเดิม แก้เฉพาะสิ่งที่เป็นปัญหา. ")
            + "หลักการ: "
            "1) บอกร่างกายที่ถูกต้องของทุกตัวในเฟรมชัดเจนในทางบวกตั้งแต่ประโยคแรก และย้ำอีกครั้งตอนกลาง "
            "(ตาม 'ร่างกายที่ถูกต้อง' ด้านล่าง เช่น 'พญานาคเป็นงูยักษ์ ไม่มีแขนขา', 'ม้ามีสี่ขา', 'คนมือละ 5 นิ้ว'); "
            "2) ตัดการกระทำที่ทำให้เกิดปัญหาออกทั้งหมด แทนด้วยการกระทำที่ร่างกายนั้นทำได้จริงและไม่มีทางทำให้เกิดปัญหานั้น "
            "(เช่น พญานาคถือดาบ → ฟาดหาง ฉกด้วยเขี้ยว); ใช้การเคลื่อนไหวน้อยลงและชัดขึ้น 1 อย่าง; "
            "3) forbid = รายการสิ่งที่ห้ามปรากฏเด็ดขาดตลอดคลิป สั้นๆ คั่นด้วยจุลภาค ระบุเจ้าของเสมอ เพราะคนในเฟรมยังต้องมีมือ "
            "(เช่น มือบนตัวพญานาค, ขาบนตัวพญานาค, พญานาคถืออาวุธ — ห้ามเขียนแค่ 'มือ' เฉยๆ); "
            "4) " + SCOPE_RULE + "แก้เฉพาะปัญหาที่แจ้ง ห้ามเปลี่ยนเรื่องหรือเพิ่มสิ่งใหม่ที่บทไม่มี; "
            + ("ภาพสมจริงแบบภาพยนตร์ ไม่มีตัวหนังสือ. " if video_mode else "คงสไตล์ภาพเดิมของเรื่อง ไม่มีตัวหนังสือ. ")
            + "ตอบ JSON เท่านั้น {\"prompt\":\"\",\"video_prompt\":\"\",\"forbid\":\"\",\"change\":\"\"} "
            "prompt = ภาพแรกของช็อต (ใช้เมื่อวาดภาพใหม่), video_prompt = การเคลื่อนไหวตลอดคลิป, change = สรุปสั้นๆ ว่าแก้อะไร.\n\n"
            f"{story_anchor(index)}\n"
            f"prompt เดิม: {scene.get('prompt', '')}\n"
            + (f"video_prompt เดิม: {scene.get('video_prompt', '')}" if video_mode else "")
        )

    def fix_problem_selected():
        """Tell GPT what went wrong in the selected shots; it rewrites them and they are made again."""
        project = state["project"]
        selected = sorted(int(i) for i in table.selection())
        if not project or not selected:
            messagebox.showinfo("แก้ช็อต", "เลือกช็อตที่มีปัญหาในตารางก่อน (Ctrl+คลิก เลือกได้หลายช็อต)", parent=page)
            return
        if state["busy"]:
            messagebox.showinfo("แก้ช็อต", "กำลังทำงานอยู่ — กดหยุด หรือรอให้เสร็จก่อน", parent=page)
            return
        problem = simpledialog.askstring(
            "แก้ช็อตที่มีปัญหา",
            f"ช็อต {', '.join(str(i + 1) for i in selected)} มีปัญหาอะไร?\n"
            "(เช่น พญานาคมีมือโผล่ขึ้นมาตอนต่อสู้ / หน้าตัวละครเปลี่ยน / ภาพเป็นการ์ตูน)", parent=page)
        if not problem or not problem.strip():
            return
        problem = problem.strip()
        follow_active_account()
        state["busy"], state["stop"] = True, False
        for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
            state.pop(transient, None)

        def worker():
            try:
                if video_mode:
                    state.pop("snapgen_credit_acceptance", None)
                    for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
                        state.pop(transient, None)
                    ui(refresh_snapgen_credit_warning)
                    project.setdefault("image_stage_providers", {}).pop("images", None)
                ensure_story_in_history()
                ensure_continuity()
                ensure_bodies()
                redraw = []
                for i in selected:
                    scene = project["scenes"][i]
                    set_progress("clips" if video_mode else "images", 0,
                                 f"GPT กำลังเขียนคำสั่งช็อต {i + 1} ใหม่เพื่อแก้: {problem[:40]}")
                    reply = with_retries(f"แก้ช็อต {i + 1}", lambda i=i: parse_json_reply(chat(fix_request(i, problem))))
                    if not str(reply.get("prompt") or "").strip():
                        raise RuntimeError(f"GPT ไม่ได้ส่ง prompt ใหม่ของช็อต {i + 1}")
                    scene.setdefault("prompt_before_fix", scene.get("prompt", ""))
                    scene["prompt"] = str(reply["prompt"]).strip()
                    if video_mode and str(reply.get("video_prompt") or "").strip():
                        scene["video_prompt"] = str(reply["video_prompt"]).strip()
                    scene.setdefault("fix_notes", []).append(problem)
                    forbid = merge_forbid(reply.get("negative"), reply.get("forbid"))
                    if forbid:  # the fix's own bans: kept apart and sent first, not lost in the shot's main list
                        scene["fix_forbid"] = merge_forbid(scene.get("fix_forbid"), forbid)
                    log(f"🛠 ช็อต {i + 1}: {reply.get('change') or 'เขียน prompt ใหม่แล้ว'}"
                        + (f" · ห้ามเด็ดขาด (แก้ปัญหา): {scene['fix_forbid']}" if scene.get("fix_forbid") else ""))
                    if not video_mode:
                        redraw.append(i)  # เล่าภาพ: the picture is the result
                    save_project()
                    ui(refresh_table)
                if redraw:
                    log(f"วาดภาพเริ่มต้นใหม่: ช็อต {', '.join(str(i + 1) for i in redraw)}")
                    stage_images(redraw)
                if video_mode:
                    # ออโต้: keep the first picture; making the video again uses credits, so ask first.
                    shots = ", ".join(str(i + 1) for i in selected)
                    set_progress("clips", 0, f"แก้คำสั่งช็อต {shots} แล้ว — รอยืนยันเจนวิดีโอ")
                    if not ask_on_ui("เจนวิดีโอใหม่?",
                                     f"แก้คำสั่งวิดีโอช็อต {shots} แล้ว (ดูได้ใน Log/ดับเบิลคลิกในตาราง)\n\n"
                                     f"เจนวิดีโอใหม่ {len(selected)} คลิปเลยไหม? (ใช้เครดิตวิดีโอ)\n"
                                     "ถ้าภาพแรกก็มีปัญหาเดียวกัน ให้ตอบ 'ไม่' แล้วกด 'สร้างรูปใหม่ช็อตที่เลือก' ก่อน"):
                        log(f"⏸ ยังไม่เจนวิดีโอ — คำสั่งใหม่บันทึกแล้ว กด '🎬 เจนวิดีโอใหม่ช็อตที่เลือก' เมื่อพร้อม")
                        ui(stage_var.set, "แก้คำสั่งแล้ว ยังไม่เจนวิดีโอ")
                        return
                    remake_clips(selected)
                log(f"✓ แก้ช็อตเสร็จ — กด '{render_action_label}' เพื่อรวมวิดีโออีกรอบ")
            except Exception as exc:
                log(f"❌ แก้ช็อตไม่สำเร็จ: {exc}")
            finally:
                project["done"].pop("video", None)
                save_project()
                state["busy"] = False
                ui(refresh_all)
        threading.Thread(target=worker, daemon=True).start()

    def remake_clips(selected):
        """Worker thread: make the clips of these shots again with their current prompts (and show it)."""
        project = state["project"]
        for i in selected:
            _track_visible_job(state, "videos", i + 1, "queued")
        shots = ", ".join(str(i + 1) for i in selected)
        log(f"🎬 กำลังเจนวิดีโอใหม่: ช็อต {shots}")
        ui(stage_var.set, f"กำลังเจนวิดีโอใหม่ ช็อต {shots}")
        for i in selected:
            scene = project["scenes"][i]
            if scene.get("clip_uuid"):
                # The user pressed make-again on purpose: an old unresolved receipt must not block it forever.
                scene.setdefault("clip_failed_jobs", []).append({"uuid": scene.pop("clip_uuid"),
                                                                 "error": "replaced by a manual remake"})
                scene.pop("clip_terminal_error", None)
            for key in ("clip", "clip_normal", "clip_error", "clip_review", "clip_use_until", "clip_use_from", "clip_cuts"):
                project["scenes"][i].pop(key, None)
        project["done"].pop("clips", None)
        try:
            stage_clips(selected)
        finally:
            for i in selected:
                _track_visible_job(state, "videos", i + 1, None)
        log(f"✓ เจนวิดีโอใหม่เสร็จ: ช็อต {shots}")

    def remake_clips_selected(only=None):
        """Button: make the video of the selected shots again (custom redo, nothing else changes)."""
        project = state["project"]
        selected = sorted(only if only is not None else (int(i) for i in table.selection()))
        if not project or not selected:
            messagebox.showinfo("เจนวิดีโอใหม่", "เลือกช็อตในตารางก่อน (Ctrl+คลิก เลือกได้หลายช็อต)", parent=page)
            return
        if state["busy"] and (not state.get("manual_lanes") or "videos" in state["manual_lanes"]
                or any(set(selected) & set(shots) for shots in state["manual_lanes"].values())):
            state.setdefault("clip_redo_queue", []).extend(selected)
            log("รอคิววิดีโอ: รอช่องวิดีโอหรือรูปของช็อตเดียวกัน ไม่ขวางงานรูปช็อตอื่น")
            return
        missing = [i + 1 for i in selected if not (project["scenes"][i].get("image") and os.path.isfile(project["scenes"][i]["image"]))]
        if missing:
            messagebox.showinfo("เจนวิดีโอใหม่", f"ช็อต {', '.join(map(str, missing))} ยังไม่มีรูป — สร้างรูปก่อน", parent=page)
            return
        if not messagebox.askyesno("เจนวิดีโอใหม่", f"เจนวิดีโอใหม่ช็อต {', '.join(str(i + 1) for i in selected)} "
                                   f"({len(selected)} คลิป ใช้เครดิตวิดีโอ)?", parent=page):
            return
        follow_active_account()
        if not reserve_manual_lane("videos", selected):
            return
        for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
            state.pop(transient, None)

        def worker():
            try:
                remake_clips(selected)
                log("กด 'ต่อวิดีโอใหม่' เพื่อรวมวิดีโออีกรอบ")
            except Exception as exc:
                log(f"❌ เจนวิดีโอใหม่ไม่สำเร็จ: {exc}")
                ui(stage_var.set, "เจนวิดีโอใหม่ไม่สำเร็จ")
            finally:
                project["done"].pop("video", None)
                save_project()
                release_manual_lane("videos")
                ui(refresh_all)
        threading.Thread(target=worker, daemon=True).start()

    def edit_scene_image(index, wish):
        """Small change on the existing picture: send it back to GPT with the wish, keep everything else."""
        project = state["project"]
        scene = project["scenes"][index]
        state["busy"], state["stop"] = True, False
        for transient in ("motion_planned_only", "motion_text_only", "snapgen_resubmit_confirmed"):
            state.pop(transient, None)

        def worker():
            try:
                imgmod = runtime.get("_imgmod") or g.get("_imgmod")
                current = scene["image"]
                ensure_bodies()
                provider = image_provider_for("images")
                # Image 1 = the picture to change; image 2 = its storyboard panel (layout); then identities.
                board = scene.get("board") if scene.get("board") and os.path.isfile(scene["board"]) else None
                refs = [p for p in (attachments_for(scene) if video_mode else
                                    [character_refs().get(c) for c in scene.get("characters") or []]) if p]
                if provider not in ("qwen", "snapgen"):
                    refs = refs[:3]
                prompt = (f"แก้ไขรูปที่ 1 (รูปเดิมของช็อตนี้) เฉพาะจุดนี้: {wish}\n"
                          "คงองค์ประกอบ ตัวละคร มุมกล้อง แสง และสไตล์เดิมทั้งหมด เปลี่ยนเฉพาะสิ่งที่สั่ง ภาพเดียวเต็มเฟรม ไม่มีตัวหนังสือ.\n"
                          "รูปนี้ต้องยังเป็นช็อตเดิมของเรื่องเดิม: ตัวละครเป็นคน/สิ่งมีชีวิตเดิม หน้าตาและรูปร่างเดิม "
                          "ห้ามแปลงร่างเป็นสิ่งอื่น ห้ามเพิ่มตัวละครใหม่ เหตุการณ์ยังตรงกับคำบรรยาย.\n"
                          f"{story_anchor(index)}\nภาพนี้คือ: {scene.get('prompt', '')}"
                          + ("\nรูปที่ 2: สตอรี่บอร์ดของช็อตนี้ — คงองค์ประกอบ ขนาดภาพ มุมกล้อง และตำแหน่งตัวละครตามนี้"
                             if board else "")
                          + ("\n" + "\n".join(f"รูปที่ {k}: หน้าตา/รูปร่าง/ชุดของ {Path(p).stem} เท่านั้น"
                                               for k, p in enumerate(refs, 3 if board else 2)) if refs else ""))
                edit_refs = [current, *([board] if board else []), *refs]
                if provider == "qwen":
                    log(f"แก้ฉาก {index + 1}: Qwen 2.1 ในเครื่อง · แนบไฟล์ {len(edit_refs)} รูป")
                    out = qwen_generate_image(prompt, edit_refs, str(Path(current).parent),
                                              f"scene_{index + 1:03d}_edit", project["aspect"],
                                              high_res=bool(project.get("qwen_2k")))
                elif provider == "snapgen":
                    out = generate_via_snapgen(prompt, edit_refs, Path(current).parent,
                                               f"scene_{index + 1:03d}_edit", project["aspect"])
                    if project.get("qwen_2k"):
                        if project.get("upscale_provider") in UPSCALE_MODELS:
                            out = local_ai_upscale_2k(out, project["aspect"], str(Path(current).parent),
                                                     f"scene_{index + 1:03d}_edit",
                                                     UPSCALE_MODELS[project["upscale_provider"]])
                        else:
                            out = qwen_image_to_image_2k(out, refs, prompt, project["aspect"],
                                                        str(Path(current).parent), f"scene_{index + 1:03d}_edit")
                else:
                    out = with_retries(f"แก้ฉาก {index + 1}", lambda: imgmod.generate_image(
                        prompt, output_dir=str(Path(current).parent), name_hint=f"scene_{index + 1:03d}_edit", is_edit=True,
                        ref_images=[base64.b64encode(Path(p).read_bytes()).decode("ascii") for p in edit_refs],
                        aspect_ratio=project["aspect"], save_sidecar=False,
                        conversation_state=project.setdefault("conversation", {}), conversation_save_fn=save_project))
                target = Path(current).with_suffix(Path(out).suffix or ".png")
                Path(current).unlink(missing_ok=True)
                shutil.move(str(out), str(target))
                scene["image"] = str(target)
                scene.pop("bad", None)
                scene["prompt"] = scene.get("prompt", "") + f" (แก้: {wish})"
                project["images_verified"] = False
                log(f"✓ แก้ฉาก {index + 1}: {wish}")
            except Exception as exc:
                log(f"❌ แก้ฉาก {index + 1} ไม่สำเร็จ: {exc}")
            finally:
                project["done"].pop("video", None)
                save_project()
                state["busy"] = False
                ui(refresh_all)
        threading.Thread(target=worker, daemon=True).start()

    def edit_video_prompt(_event=None):
        selection = table.selection()
        if not state["project"] or len(selection) != 1:
            messagebox.showinfo("พรอมต์วิดีโอ", "เลือกช็อตเดียวในตารางก่อน", parent=page)
            return
        scene = state["project"]["scenes"][int(selection[0])]
        win = tk.Toplevel(page)
        win.title(f"พรอมต์วิดีโอ ช็อต {int(selection[0]) + 1}")
        win.geometry("980x380")
        buttons = tk.Frame(win)
        buttons.pack(side="bottom", anchor="e", padx=8, pady=(0, 8))
        text = tk.Text(win, wrap="word", height=12)
        text.pack(fill="both", expand=True, padx=8, pady=8)
        text.insert("1.0", scene.get("video_prompt", ""))

        def save():
            scene["video_prompt"] = text.get("1.0", tk.END).strip()
            scene.pop("prompt_review", None)  # discard the previous prompt's translation
            scene["manual_video_prompt_key"] = operator_visual_review_key(scene)
            if scene.get("image") and os.path.isfile(scene["image"]):
                scene["motion_image"] = file_digest(scene["image"])  # typed by hand: Auto keeps it
            save_project()
            refresh_table()
            win.destroy()
        def ask_gpt():
            save()
            gpt_video_prompt_selected()
        make_styled_button(buttons, "SECONDARY", "GPT เขียนพรอมต์วิดีโอใหม่ (ดูรูป)", command=ask_gpt).pack(side="left", padx=4)
        make_styled_button(buttons, "PRIMARY", "บันทึกพรอมต์วิดีโอ", command=save).pack(side="left", padx=4)

    def gpt_video_prompt_selected():
        project = state["project"]
        selected = sorted(int(i) for i in table.selection())
        if not project or not selected:
            messagebox.showinfo("พรอมต์วิดีโอ", "เลือกช็อตในตารางก่อน", parent=page)
            return
        if state["busy"]:
            messagebox.showinfo("พรอมต์วิดีโอ", "กำลังทำงานอยู่ — กดหยุด หรือรอให้เสร็จก่อน", parent=page)
            return
        missing = [i + 1 for i in selected if not (project["scenes"][i].get("image")
                                                  and os.path.isfile(project["scenes"][i]["image"]))]
        if missing:
            messagebox.showinfo("พรอมต์วิดีโอ", f"ช็อต {', '.join(map(str, missing))} ยังไม่มีรูป — สร้างหรือนำเข้ารูปก่อน", parent=page)
            return
        follow_active_account()
        state["busy"], state["stop"] = True, False
        for transient in ("motion_planned_only", "motion_text_only"):
            state.pop(transient, None)

        def worker():
            try:
                stage_motion(selected, force=True)
                log(f"✓ GPT เขียนพรอมต์วิดีโอใหม่แล้ว: ช็อต {', '.join(str(i + 1) for i in selected)} — กด 'สร้างคลิป' เมื่อพร้อม")
            except Exception as exc:
                log(f"❌ GPT แก้พรอมต์วิดีโอไม่สำเร็จ: {exc}")
            finally:
                save_project()
                state["busy"] = False
                ui(refresh_all)
        threading.Thread(target=worker, daemon=True).start()

    def edit_prompt(_event=None):
        selection = table.selection()
        if not selection:
            return
        index = int(selection[0])
        scene = state["project"]["scenes"][index]
        win = tk.Toplevel(page)
        win.title(f"แก้ฉาก {int(selection[0]) + 1}")
        win.geometry("980x380")
        buttons = tk.Frame(win)
        buttons.pack(side="bottom", anchor="e", padx=8, pady=(0, 8))
        text = tk.Text(win, wrap="word", height=12)
        text.pack(fill="both", expand=True, padx=8, pady=8)
        text.insert("1.0", scene.get("prompt", ""))

        def save():
            scene["prompt"] = text.get("1.0", tk.END).strip()
            save_project()
            refresh_table()
            win.destroy()

        tk.Label(buttons, text="แก้นิดเดียวจากรูปเดิม (เช่น เปลี่ยนศาลเป็นศาลเจ้าจีน):").pack(side="left", padx=(0, 4))
        fix_entry = tk.Entry(buttons, width=34)
        fix_entry.pack(side="left", padx=4)

        def fix_from_current():
            wish = fix_entry.get().strip()
            if not wish:
                messagebox.showinfo("เล่าภาพ", "พิมพ์สิ่งที่อยากแก้ในช่องก่อน", parent=win)
                return
            if not (scene.get("image") and os.path.isfile(scene["image"])):
                messagebox.showinfo("เล่าภาพ", "ฉากนี้ยังไม่มีรูปเดิม — ใช้ 'บันทึกแล้วเจนรูปใหม่'", parent=win)
                return
            save()
            if state["busy"]:
                messagebox.showinfo("เล่าภาพ", "บันทึก prompt แล้ว แต่ตอนนี้กำลังทำงานอยู่ — กดแก้จากรูปเดิมอีกครั้งเมื่องานเสร็จ", parent=win)
                return
            edit_scene_image(index, wish)
        make_styled_button(buttons, "SECONDARY", "แก้จากรูปเดิม", command=fix_from_current).pack(side="left", padx=4)

        def save_and_redraw():
            save()
            if state["busy"]:
                # Keep the user's edit and draw it as soon as the current job ends.
                state.setdefault("redraw_queue", []).append(index)
                log(f"บันทึก prompt ฉาก {index + 1} แล้ว — รอคิว จะเจนรูปใหม่ทันทีที่งานปัจจุบันเสร็จ")
                return
            regenerate_selected([index], ask=False)
        make_styled_button(buttons, "SECONDARY", "บันทึก", command=save).pack(side="left", padx=4)
        make_styled_button(buttons, "PRIMARY", "บันทึกพรอมต์ภาพแล้วสร้างรูปใหม่", command=save_and_redraw).pack(side="left", padx=4)

    def show_preview(_event=None):
        selection = table.selection()
        scenes = (state["project"] or {}).get("scenes") or []
        if not selection or int(selection[0]) >= len(scenes):
            return
        if not video_mode and not state["busy"]:
            if relink_scene_images(state["project"], state["folder"]):
                save_project()
                refresh_table()
        image = scenes[int(selection[0])].get("image")
        if not image or not os.path.isfile(image):
            preview.config(image="", text=scenes[int(selection[0])].get("error") or "ยังไม่มีรูป", wraplength=280)
            return
        try:
            from PIL import Image, ImageTk
            with Image.open(image) as original:
                pic = original.convert("RGB")
            # Fit the preview column (portrait pictures use its height).
            pic.thumbnail((max(120, preview_box.winfo_width() - 8), max(120, preview_box.winfo_height() - 8)))
            photo = ImageTk.PhotoImage(pic)
            preview.config(image=photo, text="")
            preview.image = photo
        except Exception as exc:
            preview.config(image="", text=f"เปิดรูปไม่ได้: {exc}")

    def use_scene_image(source=None):
        selected = table.selection()
        if state["busy"]:
            messagebox.showinfo("เล่าภาพ", "หยุดงานและรอให้เสร็จก่อนเปลี่ยนรูป", parent=page)
            return
        if not state["project"] or len(selected) != 1:
            messagebox.showinfo("เล่าภาพ", "เลือกฉากเดียวในตารางก่อนวางหรือเปลี่ยนรูป", parent=page)
            return
        if source is None:
            source = filedialog.askopenfilename(parent=page, title="เลือกรูปแทนฉากที่เลือก",
                filetypes=[("Images", "*.png *.jpg *.jpeg *.webp *.bmp")])
            if not source:
                return
        index = int(selected[0])
        try:
            with state["lock"]:
                import_scene_image(state["project"], state["folder"], index, source)
                save_project()
            refresh_all()
            show_preview()
            log(f"ใช้รูปใหม่ฉาก {index + 1} แล้ว — เก็บบทและตัวละครของฉากเดิมครบ")
        except Exception as exc:
            messagebox.showerror("เล่าภาพ", f"รับรูปใหม่ไม่สำเร็จ: {exc}", parent=page)

    def paste_scene_image(_event=None):
        from PIL import Image, ImageGrab
        try:
            clip = ImageGrab.grabclipboard()
            if isinstance(clip, (list, tuple)):
                clip = next((p for p in clip if Path(p).suffix.lower() in
                             (".png", ".jpg", ".jpeg", ".webp", ".bmp")), None)
            if clip is None or not isinstance(clip, (Image.Image, str)):
                messagebox.showinfo("เล่าภาพ", "คลิปบอร์ดยังไม่มีรูปหรือไฟล์รูป", parent=page)
            else:
                use_scene_image(clip)
        except Exception as exc:
            messagebox.showerror("เล่าภาพ", f"วางรูปไม่สำเร็จ: {exc}", parent=page)
        return "break"

    def reload_scene_images():
        if state["project"] and not state["busy"]:
            with state["lock"]:
                changed = relink_scene_images(state["project"], state["folder"])
                if changed:
                    save_project()
            refresh_all()
            show_preview()

    if not video_mode:
        image_tools = tk.Frame(preview_box, bg="#F1F5F9")
        image_tools.pack(side="bottom", fill="x")
        for title, action in (("เลือกรูป", use_scene_image), ("วางรูป", paste_scene_image),
                              ("โหลดใหม่", reload_scene_images)):
            tk.Button(image_tools, text=title, command=action).pack(side="left", expand=True, fill="x")
        table.bind("<Control-v>", paste_scene_image)
        preview.bind("<Control-v>", paste_scene_image)
        enable_drop(preview_box, use_scene_image)

        def watch_scene_images():
            try:
                if state["project"] and not state["busy"]:
                    with state["lock"]:
                        changed = relink_scene_images(state["project"], state["folder"])
                        if changed:
                            save_project()
                    if changed:
                        refresh_all()
                        show_preview()
            except OSError:
                pass  # A file may be in the middle of a copy; retry on the next tick.
            finally:
                page.after(1500, watch_scene_images)
        page.after(1500, watch_scene_images)

    def run_redraw_queue():
        queue = state.get("redraw_queue") or []
        lanes = state.get("manual_lanes") or {}
        if queue and state["project"] and (not state["busy"] or (lanes and "images" not in lanes
                and not any(set(queue) & set(shots) for shots in lanes.values()))):
            state["redraw_queue"] = []
            regenerate_selected(sorted(set(queue)), ask=True)
        clips = state.get("clip_redo_queue") or []
        lanes = state.get("manual_lanes") or {}
        if clips and state["project"] and (not state["busy"] or (lanes and "videos" not in lanes
                and not any(set(clips) & set(shots) for shots in lanes.values()))):
            state["clip_redo_queue"] = []
            remake_clips_selected(sorted(set(clips)))
        page.after(2000, run_redraw_queue)
    page.after(2000, run_redraw_queue)

    table.bind("<Double-1>", edit_video_prompt if video_mode else edit_prompt)
    table.bind("<<TreeviewSelect>>", show_preview)
    g["video_auto_open_project" if video_mode else "narrate_open_project"] = open_project
    try:
        # Come back to the story that was open last time (after an update/restart nothing is lost).
        last = last_project_file().read_text(encoding="utf-8").strip()
        if last and os.path.isfile(os.path.join(last, "project.json")):
            page.after(300, lambda: load_saved_project(last, quiet=True))
    except OSError:
        pass
    def page_folder() -> Path:
        """What the top-right 'เปิดโฟลเดอร์' opens on this page: the open story's folder."""
        if state.get("folder") and os.path.isdir(state["folder"]):
            return Path(state["folder"])
        return export_root() / work_dir_name

    runtime["auto_folder" if video_mode else "narrate_folder"] = page_folder

    if video_mode:
        def mobile_snapshot() -> dict:
            """What the phone's ออโต้ page shows (file paths: the mobile controller turns them into links)."""
            project = state.get("project") or {}
            shots = []
            for i, sc in enumerate(project.get("scenes") or []):
                image = sc.get("image") if sc.get("image") and os.path.isfile(str(sc["image"])) else ""
                shots.append({"n": i + 1, "start": round(float(sc.get("start") or 0), 1),
                              "text": str(sc.get("text") or "")[:140], "image": image,
                              "clip": bool(sc.get("clip") and os.path.isfile(str(sc["clip"]))),
                              "review": str((sc.get("clip_review") or {}).get("verdict") or ""),
                              "error": str(sc.get("error") or sc.get("clip_error") or "")[:120]})
            base = export_root() / work_dir_name
            stories = sorted((p.parent for p in base.glob("*/project.json")), key=lambda p: p.stat().st_mtime,
                             reverse=True)[:15] if base.is_dir() else []
            video = str(project.get("last_video") or "")
            try:
                percent = float(bar.cget("value") or 0)
            except (tk.TclError, ValueError):
                percent = 0.0
            return {"title": Path(state["folder"]).name if state.get("folder") else "", "busy": bool(state["busy"]),
                    "stage": stage_var.get(), "detail": detail_var.get(),
                    "effect_review_pending": bool(state.get("effect_review_pending")), "percent": percent,
                    "log": log_box.get("1.0", "end").strip()[-3000:], "shots": shots,
                    "video": video if video and os.path.isfile(video) else "",
                    "done_video": bool((project.get("done") or {}).get("video")),
                    "stories": [p.name for p in stories]}

        def mobile_open(name: str) -> str:
            folder = export_root() / work_dir_name / str(name)
            if state["busy"]:
                raise ValueError("ออโต้กำลังทำงานอยู่ — กดหยุดก่อนเปลี่ยนเรื่อง")
            if not (folder / "project.json").is_file() or not load_saved_project(str(folder), quiet=True):
                raise ValueError("เปิดเรื่องนี้ไม่ได้")
            return f"เปิดเรื่อง {folder.name} แล้ว"

        def mobile_start(provider=None) -> str:
            if provider not in (None, "gpt_web", "snapgen"):
                raise ValueError("auto_start รองรับ provider เฉพาะ gpt_web หรือ snapgen")
            if state["busy"]:
                raise ValueError("ออโต้กำลังทำงานอยู่แล้ว")
            if not state.get("project"):
                raise ValueError("ยังไม่ได้เปิดเรื่อง — เลือกเรื่องก่อน")
            state["auto_yes"] = True  # started from the phone: nobody is at the PC to answer questions
            if provider is None:
                start_pipeline()
            else:
                start_pipeline(image_provider_choice=provider)
            return "เริ่ม / ทำต่อแล้ว ดูความคืบหน้าในหน้านี้"

        def mobile_stop() -> str:
            request_stop()
            return "สั่งหยุดแล้ว (หยุดหลังขั้นที่กำลังทำ)"

        def mobile_identity_options(shot_number):
            project = state.get("project") or {}
            if state["busy"]:
                raise ValueError("ออโต้กำลังทำงานอยู่ — หยุดหรือรอให้เสร็จก่อนแก้เรฟ")
            try:
                shot_number = int(shot_number)
                if not 1 <= shot_number <= len(project.get("scenes") or []):
                    raise ValueError
                index = shot_number - 1
                scene = project["scenes"][index]
            except (TypeError, ValueError, KeyError, IndexError):
                raise ValueError("เลือกช็อตที่มีอยู่ในโปรเจกต์ก่อน")
            if not Path(scene.get("image") or "").is_file():
                raise ValueError("ช็อตนี้ยังไม่มีรูปให้แก้")
            contexts = {c["name"]: c for c in (project.get("context") or {}).get("characters", [])
                        if isinstance(c, dict) and c.get("name")}
            pending = (project.get("identity_repairs_pending") or {}).get(str(index)) or scene.get("identity_repair") or {}
            characters = []
            for name in scene.get("characters") or []:
                context = contexts.get(name)
                if not context:
                    continue
                matches = match_reference_files(name, attachment_folder())
                refs = [{"label": label, "path": str(Path(path).resolve())} for label, path in matches]
                previous = next((t for t in identity_repair_targets(pending) if t["character"] == name), {})
                for previous_ref in reversed(previous.get("references") or []):
                    if Path(previous_ref).is_file() and all(Path(item["path"]).resolve() != Path(previous_ref).resolve() for item in refs):
                        refs.insert(0, {"label": Path(previous_ref).stem, "path": str(Path(previous_ref).resolve())})
                characters.append({"name": name, "context": character_description(context)
                                   or json.dumps(context, ensure_ascii=False, indent=2),
                                   "notes": previous.get("notes", ""),
                                   "references": refs})
            if not characters:
                raise ValueError("ช็อตนี้ไม่มีตัวละครที่พบใน Context ของโปรเจกต์")
            warning = project.get("snapgen_credit_warning")
            return {"shot": index + 1, "characters": characters,
                    "snapgen_credit_warning": credit_warning_text(warning),
                    "snapgen_credit_consent_required": credit_consent_required(project, None)}

        def mobile_repair_identity(shot_number, character, reference, notes, provider, accept_credit):
            project = state.get("project") or {}
            if state["busy"]:
                raise ValueError("ออโต้กำลังทำงานอยู่ — รอให้จบก่อน")
            try:
                shot_number = int(shot_number)
                if not 1 <= shot_number <= len(project.get("scenes") or []):
                    raise ValueError
                index = shot_number - 1
                scene = project["scenes"][index]
            except (TypeError, ValueError, KeyError, IndexError):
                raise ValueError("ไม่พบช็อตนี้ในโปรเจกต์")
            contexts = {c["name"]: c for c in (project.get("context") or {}).get("characters", [])
                        if isinstance(c, dict) and c.get("name")}
            if character not in (scene.get("characters") or []) or character not in contexts:
                raise ValueError("ตัวละครนี้ไม่ได้อยู่ในช็อต หรือไม่มี Context ให้ใช้อ้างอิง")
            path = Path(reference).resolve()
            if path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp") or not path.is_file():
                raise ValueError("เลือกหรืออัปโหลดไฟล์เรฟรูปก่อน")
            if path == Path(scene.get("image") or "").resolve():
                raise ValueError("เลือกรูปเรฟตัวละครแยกจากรูปช็อต")
            try:
                from PIL import Image
                with Image.open(path) as ref_image:
                    ref_image.verify()
            except Exception:
                raise ValueError("เปิดไฟล์เรฟนี้ไม่ได้ เลือกรูปที่สมบูรณ์ก่อน")
            if provider not in {"gpt_web", "snapgen"}:
                raise ValueError("เลือก GPT Web (Chrome) หรือ SnapGen API")
            warning = project.get("snapgen_credit_warning")
            if (provider == "snapgen" and credit_consent_required(project, None)
                    and not accept_credit):
                raise ValueError(credit_warning_text(warning) + " — ยืนยันคำเตือนก่อนใช้ API หรือเลือก GPT Web")
            record = {"character": character, "reference": str(path),
                      "context": json.loads(json.dumps(contexts[character], ensure_ascii=False)),
                      "notes": str(notes or "").strip()[:1000]}
            repair_identity(index, record, provider_choice=provider,
                            snapgen_credit_consent=bool(accept_credit))
            return f"เริ่มแก้เรฟช็อต {index + 1} ผ่าน {'SnapGen API' if provider == 'snapgen' else 'GPT Web (Chrome)'} แล้ว — ดูสถานะในหน้าออโต้"

        runtime["mobile_auto"] = {"snapshot": mobile_snapshot, "open": mobile_open,
                                  "start": mobile_start, "stop": mobile_stop,
                                  "repair_options": mobile_identity_options,
                                  "repair_identity": mobile_repair_identity}
    else:
        # Distinct from "mobile_auto": this controller owns the desktop เล่าภาพ page.
        # Its callbacks are invoked on Tk's main thread by MobileController.tick().
        def narrate_mobile_snapshot():
            project = state.get("project") or {}
            scenes = project.get("scenes") or []
            base = export_root() / work_dir_name
            folders = sorted((p.parent for p in base.glob("*/project.json")),
                             key=lambda p: p.stat().st_mtime, reverse=True)[:30] if base.is_dir() else []
            shots = [{"n": i + 1, "text": str(sc.get("text") or "")[:120],
                      "image": str(sc["image"]) if sc.get("image") and os.path.isfile(str(sc["image"])) else "",
                      "error": str(sc.get("error") or "")[:150]}
                     for i, sc in enumerate(scenes[:120])]
            video = str(project.get("last_video") or "")
            return {"title": Path(state["folder"]).name if state.get("folder") else "",
                    "stories": [p.name for p in folders],
                    "busy": bool(state["busy"]),
                    "stage": str(stage_var.get()),
                    "detail": str(detail_var.get())[:280],
                    "percent": auto_saved_percent(project, stages),
                    "log": log_box.get("1.0", "end").strip()[-3200:],
                    "images_done": sum(bool(sc.get("image") and os.path.isfile(str(sc["image"])))
                                       for sc in scenes),
                    "scenes_total": len(scenes),
                    "done": {key: bool((project.get("done") or {}).get(key))
                             for key, _label, _weight in stages},
                    "shots": shots,
                    "video": video if video and os.path.isfile(video) else "",
                    "has_script": bool(project.get("script")),
                    "has_audio": bool(project.get("audio")),
                    "last_error": str(state.get("last_error") or "")[:250]}

        def narrate_mobile_open(name):
            if state["busy"]:
                raise ValueError("หน้าเล่าภาพกำลังทำงานอยู่ — ห้ามเปลี่ยนเรื่อง")
            name = str(name or "").strip()
            base = (export_root() / work_dir_name).resolve()
            folder = (base / name).resolve()
            if not name or folder.parent != base or not (folder / "project.json").is_file():
                raise ValueError("ไม่พบโปรเจกต์เล่าภาพนี้")
            if not load_saved_project(folder, quiet=True):
                raise ValueError("เปิดโปรเจกต์เล่าภาพไม่สำเร็จ")
            return f"เปิดโปรเจกต์เล่าภาพ {folder.name} แล้ว"

        def narrate_mobile_start(confirmed=False):
            if confirmed is not True:
                raise ValueError("ต้องยืนยันว่าอาจมีการสร้างรูปและใช้เครดิตก่อนทำต่อ")
            if state["busy"]:
                raise ValueError("เล่าภาพกำลังทำงานอยู่แล้ว")
            project = state.get("project") or {}
            if not project or not project.get("script") or not project.get("audio"):
                raise ValueError("โปรเจกต์ต้องมีไฟล์บทและไฟล์เสียงก่อน")
            if not project.get("style_chosen") and not any(sc.get("image") for sc in project.get("scenes") or []):
                raise ValueError("ตั้งค่าสไตล์ครั้งแรกในโปรแกรมบนคอมก่อน เพื่อไม่ให้มีหน้าต่างถามค้าง")
            if (project.get("scenes") and project.get("aspect")
                    and project["aspect"] != desired_aspect()):
                raise ValueError("สัดส่วนเปลี่ยน — ตรวจและยืนยันบนโปรแกรมคอมก่อน")
            if (project.get("scenes") and any(sc.get("image") for sc in project["scenes"])
                    and (project.get("style_mode") or "ปกติ") != style_var.get()):
                raise ValueError("สไตล์เปลี่ยน — ยืนยันบนคอมก่อนทำต่อ")
            if audio_changed():
                raise ValueError("ไฟล์เสียงมีการเปลี่ยนแปลง — ตรวจบนคอมก่อนทำต่อ")
            if (project.get("done", {}).get("plan") and
                    int(project.get("image_count") or 0) != desired_count()):
                raise ValueError("จำนวนรูปเปลี่ยน — ตรวจและยืนยันการวางแผนใหม่บนคอมก่อน")
            auto = runtime.get("mobile_auto") or {}
            if callable(auto.get("snapshot")) and auto["snapshot"]().get("busy"):
                raise ValueError("วิดีโอออโต้กำลังทำงานอยู่ — ยังไม่เริ่มเล่าภาพซ้อน")
            state["auto_yes"] = True  # web user explicitly confirmed this single run
            try:
                start_pipeline()
            finally:
                if not state["busy"]:
                    state.pop("auto_yes", None)
            if not state["busy"]:
                raise ValueError("ยังไม่เริ่มงาน โปรดดู Log หน้าเล่าภาพ")
            return "สั่งทำต่อหน้าเล่าภาพแล้ว — ตรวจสถานะและ Log ก่อนสั่งซ้ำ"

        def narrate_mobile_stop():
            if not state["busy"]:
                return "เล่าภาพไม่ได้กำลังทำงาน"
            request_stop()
            return "รับคำสั่งหยุดแล้ว — หยุดหลังขั้นตอนย่อยที่กำลังทำ"

        runtime["mobile_narrate"] = {"snapshot": narrate_mobile_snapshot,
                                     "open": narrate_mobile_open,
                                     "start": narrate_mobile_start, "stop": narrate_mobile_stop}
    return {"open_project": open_project, "refresh_clip_info": refresh_clip_info, "busy": lambda: state["busy"],
            "stage_var": stage_var}
