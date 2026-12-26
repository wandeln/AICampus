"""
Image generation (text→image) via the configured image endpoint.

Separate from llm_service.py because it is a different model with its own
client (OpenAI-compatible /v1/images/generations, e.g. vLLM-Omni +
Qwen-Image). The configuration (URL/key/model) is provided by get_effective_llm_config()
under the keys api_url_image / api_key_image / model_image (global, admin).
"""

import asyncio
import base64
import functools
import logging
from io import BytesIO
from time import monotonic
from typing import Optional

from httpx import AsyncClient
from PIL import Image
from openai import (
    APIConnectionError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    BadRequestError,
)

from services.i18n import tr
from services.llm_service import record_llm_debug_entry

logger = logging.getLogger("aicampus.image_service")

DEFAULT_IMAGE_SIZE = "1024x1024"
# Accepted sizes verified against the running endpoint (probe 12/2026;
# it rounds edges down to multiples of 32, so 1280x720 would not be 16:9).
ALLOWED_IMAGE_SIZES = {"512x512", "768x768", "1024x1024", "1024x768", "768x1024",
                       "1536x864", "864x1536"}

# MIME → file extension (for save_upload/replace_file).
_MIME_TO_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}

# Max. edge length of the source image for the edit call. Larger images are
# scaled down so that the (base64) transfer and the model do not work with
# excessively large inputs.
MAX_EDIT_INPUT_PX = 2048


def downscale_for_edit(data: bytes, max_px: int = MAX_EDIT_INPUT_PX) -> tuple[bytes, Optional[str]]:
    """Scales a source image for the edit call: longest edge <= max_px px.

    Small images stay unchanged (mime=None). Transparency is re-encoded as PNG,
    otherwise as JPEG (q90). On decode error unchanged.
    Returns: (bytes, mime) — mime=None ⇒ unchanged, keep the old mime.
    """
    try:
        im = Image.open(BytesIO(data))
        im.load()
        w, h = im.size
        longest = max(w, h)
        if longest <= max_px:
            return data, None
        scale = max_px / longest
        nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
        has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
        if has_alpha:
            im = im.convert("RGBA")
            out = BytesIO()
            im.resize((nw, nh), Image.LANCZOS).save(out, "PNG")
            return out.getvalue(), "image/png"
        im = im.convert("RGB")
        out = BytesIO()
        im.resize((nw, nh), Image.LANCZOS).save(out, "JPEG", quality=90)
        return out.getvalue(), "image/jpeg"
    except Exception:  # noqa: BLE001 — decode error ⇒ pass through unchanged
        return data, None


def reencode(data: bytes, ext: str, max_px: Optional[int] = None) -> bytes:
    """Convert an image to the format of the extension (optionally smaller).
    Raises ValueError if it cannot be decoded."""
    try:
        im = Image.open(BytesIO(data))
        im.load()
        if max_px:
            im.thumbnail((max_px, max_px), Image.LANCZOS)
        out = BytesIO()
        if ext in (".jpg", ".jpeg"):
            rgba = im.convert("RGBA")  # transparency → white
            Image.alpha_composite(Image.new("RGBA", im.size, "white"), rgba).convert("RGB").save(
                out, "JPEG", quality=90)
        else:
            im.save(out, ext.lstrip(".").upper())
        return out.getvalue()
    except Exception as e:  # noqa: BLE001 — Pillow raises many types on broken files
        raise ValueError(f"image cannot be decoded: {e}") from e


def is_transparent(data: bytes) -> bool:
    """Does the image have (nearly) invisible areas?"""
    try:
        return Image.open(BytesIO(data)).convert("RGBA").getchannel("A").getextrema()[0] < 32
    except Exception:  # noqa: BLE001
        return False


def closest_size(data: bytes) -> str:
    """Largest allowed output size with the most similar aspect ratio."""
    try:
        w, h = Image.open(BytesIO(data)).size
    except Exception:  # noqa: BLE001
        return DEFAULT_IMAGE_SIZE
    return min(("1024x1024", "1024x768", "768x1024", "1536x864", "864x1536"),
               key=lambda s: abs(w / h - int(s.split("x")[0]) / int(s.split("x")[1])))


# The image model computes one image at a time (studio, profile picture, MCP).
_one_image = asyncio.Semaphore(1)


def _queued(fn):
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        async with _one_image:
            return await fn(*args, **kwargs)
    return wrapper


@_queued
async def generate_image(
    prompt: str,
    size: str = DEFAULT_IMAGE_SIZE,
    config: Optional[dict] = None,
    timeout: float = 180.0,
) -> dict:
    """Generates an image (text→image) via the global image endpoint.

    config: From get_effective_llm_config() — uses the keys
    "api_url_image", "api_key_image", "model_image".

    Returns:
        {"success": True, "data": {"png_bytes": bytes, "mime": str,
         "revised_prompt": str, "model": str, "url": Optional[str],
         "latency_ms": int}}
        OR {"success": False, "error": str}
    """
    cfg = config or {}
    api_url = cfg.get("api_url_image")
    api_key = cfg.get("api_key_image") or "sk-default"
    model = cfg.get("model_image")
    if not api_url or not model:
        return {"success": False, "error": tr("Image endpoint is not configured (Admin → LLM settings).")}
    if size not in ALLOWED_IMAGE_SIZES:
        size = DEFAULT_IMAGE_SIZE

    client = AsyncOpenAI(base_url=api_url, api_key=api_key, timeout=timeout)
    start = monotonic()
    png_bytes: Optional[bytes] = None
    revised_prompt = ""
    url: Optional[str] = None
    error: Optional[str] = None
    try:
        response = await client.images.generate(model=model, prompt=prompt, n=1, size=size)
        items = getattr(response, "data", None) or []
        item = items[0] if items else None
        b64 = getattr(item, "b64_json", None) if item else None
        url = getattr(item, "url", None) if item else None
        revised_prompt = (getattr(item, "revised_prompt", None) or "") if item else ""
        if b64:
            png_bytes = base64.b64decode(b64)
        elif url:
            # Fallback for endpoints that return a URL instead of base64.
            async with AsyncClient(timeout=60) as http:
                r = await http.get(url)
                r.raise_for_status()
                png_bytes = r.content
        if png_bytes is None:
            error = tr("The endpoint returned no image data.")
    except APIConnectionError as e:
        error = tr("No connection to the image endpoint: {error}", error=str(e))
    except APITimeoutError:
        error = tr("Timeout during image generation (>180 s).")
    except AuthenticationError as e:
        error = tr("Authentication failed: {error}", error=str(e))
    except BadRequestError as e:
        error = tr("Image request rejected (possibly wrong model or size): {error}", error=str(e))
    except Exception as e:  # noqa: BLE001 — error message to the UI, no crash
        error = tr("Error during image generation: {error}", error=str(e))
    finally:
        await client.close()

    latency_ms = int((monotonic() - start) * 1000)
    success = png_bytes is not None
    record_llm_debug_entry(
        label="IMAGE_GENERATE",
        model=model,
        url=api_url,
        system_prompt="",
        prompt=prompt,
        response=f"Bild erzeugt ({size}, {len(png_bytes) if png_bytes else 0} Bytes)" if success else "(keine Bilddaten)",
        success=success,
        error=error or "",
        attempts=1,
    )
    if not success:
        return {"success": False, "error": error or tr("Unknown error.")}
    return {
        "success": True,
        "data": {
            "png_bytes": png_bytes,
            "mime": "image/png",
            "revised_prompt": revised_prompt,
            "model": model,
            "url": url,
            "latency_ms": latency_ms,
        },
    }


@_queued
async def edit_image(
    prompt: str,
    base_image: tuple[bytes, str],
    size: str = DEFAULT_IMAGE_SIZE,
    config: Optional[dict] = None,
    timeout: float = 180.0,
) -> dict:
    """Generates an edited image (image→image) via the image endpoint
    (POST /v1/images/edits). `base_image` = (bytes, mime) of the source image;
    `prompt` describes the desired change. Same return as generate_image()."""
    cfg = config or {}
    api_url = cfg.get("api_url_image")
    api_key = cfg.get("api_key_image") or "sk-default"
    model = cfg.get("model_image")
    if not api_url or not model:
        return {"success": False, "error": tr("Image endpoint is not configured (Admin → LLM settings).")}
    if size not in ALLOWED_IMAGE_SIZES:
        size = DEFAULT_IMAGE_SIZE
    base_bytes, base_mime = base_image

    client = AsyncOpenAI(base_url=api_url, api_key=api_key, timeout=timeout)
    start = monotonic()
    png_bytes: Optional[bytes] = None
    revised_prompt = ""
    url: Optional[str] = None
    error: Optional[str] = None
    try:
        ext = _MIME_TO_EXT.get(base_mime, ".png")
        response = await client.images.edit(
            model=model,
            image=("base" + ext, base_bytes, base_mime),
            prompt=prompt,
            n=1,
            size=size,
        )
        items = getattr(response, "data", None) or []
        item = items[0] if items else None
        b64 = getattr(item, "b64_json", None) if item else None
        url = getattr(item, "url", None) if item else None
        revised_prompt = (getattr(item, "revised_prompt", None) or "") if item else ""
        if b64:
            png_bytes = base64.b64decode(b64)
        elif url:
            async with AsyncClient(timeout=60) as http:
                r = await http.get(url)
                r.raise_for_status()
                png_bytes = r.content
        if png_bytes is None:
            error = tr("The endpoint returned no image data.")
    except APIConnectionError as e:
        error = tr("No connection to the image endpoint: {error}", error=str(e))
    except APITimeoutError:
        error = tr("Timeout during image editing (>180 s).")
    except AuthenticationError as e:
        error = tr("Authentication failed: {error}", error=str(e))
    except BadRequestError as e:
        error = tr("Image edit rejected (possibly wrong model, size or source image): {error}", error=str(e))
    except Exception as e:  # noqa: BLE001 — error message to the UI, no crash
        error = tr("Error during image editing: {error}", error=str(e))
    finally:
        await client.close()

    latency_ms = int((monotonic() - start) * 1000)
    success = png_bytes is not None
    record_llm_debug_entry(
        label="IMAGE_EDIT",
        model=model,
        url=api_url,
        system_prompt="",
        prompt=prompt,
        response=f"Bild bearbeitet ({size}, {len(png_bytes) if png_bytes else 0} Bytes)" if success else "(keine Bilddaten)",
        success=success,
        error=error or "",
        attempts=1,
    )
    if not success:
        return {"success": False, "error": error or tr("Unknown error.")}
    return {
        "success": True,
        "data": {
            "png_bytes": png_bytes,
            "mime": "image/png",
            "revised_prompt": revised_prompt,
            "model": model,
            "url": url,
            "latency_ms": latency_ms,
        },
    }
