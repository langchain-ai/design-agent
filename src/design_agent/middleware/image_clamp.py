"""Resize inline model images without changing stored messages or sandbox files.

The MIME type is read from the bytes, never trusted from the label: the sandbox's `read_file`
can hand back a valid WebP labeled `application/octet-stream`, and the provider rejects the label
before it looks at the image. A format the model API does not take, or bytes that do not decode,
drop just that block; the text beside it still reaches the model. Existing history is corrected
on the way out too, so a thread holding a mislabeled or oversized image heals on its next call
without its checkpoint being rewritten.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import threading
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import cast

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AnyMessage
from PIL import Image

#: Long-edge cap, safely under the model API's 2000px limit for a request with many images.
_MAX_EDGE = 1500
#: Keep resized transparent images as PNG only when the encoded PNG stays within 5 MB.
_MAX_PNG_BYTES = 5 * 1024 * 1024
#: Cap cached clamped outputs across threads; digest keys avoid pinning full-size originals.
_CACHE_SIZE = 48
_CACHE_LOCK = threading.Lock()
#: sha256(payload) -> None (drop), (None, mime) (in-limit; reuse caller's payload), or (shrunk, mime).
_SHRINK_CACHE: OrderedDict[bytes, tuple[str | None, str] | None] = OrderedDict()
#: Placeholder when every block in a message was an unreadable or unsupported image.
_DROPPED_IMAGE_NOTE = "[Image omitted: unreadable or unsupported format.]"
#: The image formats the model API accepts, keyed by what Pillow reads from the bytes.
_MEDIA_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}
_Block = str | dict[str, object]


def has_transparency(image: Image.Image) -> bool:
    """True when `image` actually carries transparent pixels, not just an opaque alpha channel."""
    if not image.has_transparency_data:
        return False
    band = (
        image.getchannel("A") if "A" in image.getbands() else image.convert("RGBA").getchannel("A")
    )
    lo, _ = cast("tuple[int, int]", band.getextrema())
    return lo < 255


def encode_image(image: Image.Image, *, jpeg_quality: int = 82) -> tuple[str, str]:
    """Encode `image` as `(base64, media_type)`: PNG when transparent and <= 5 MB, else JPEG."""
    if has_transparency(image):
        rgba = image if image.mode == "RGBA" else image.convert("RGBA")
        output = io.BytesIO()
        rgba.save(output, format="PNG")
        if output.tell() <= _MAX_PNG_BYTES:
            return base64.b64encode(output.getvalue()).decode("ascii"), "image/png"
        rgb = rgba.convert("RGB")
    else:
        rgb = image if image.mode == "RGB" else image.convert("RGB")
    output = io.BytesIO()
    rgb.save(output, format="JPEG", quality=jpeg_quality)
    return base64.b64encode(output.getvalue()).decode("ascii"), "image/jpeg"


def _clear_cache() -> None:
    with _CACHE_LOCK:
        _SHRINK_CACHE.clear()


def _shrink_payload(data: str) -> tuple[str, str] | None:
    """Validate and shrink a base64 image payload, cached by payload digest."""
    digest = hashlib.sha256(data.encode("utf-8", errors="surrogatepass")).digest()
    with _CACHE_LOCK:
        if digest in _SHRINK_CACHE:
            _SHRINK_CACHE.move_to_end(digest)
            cached = _SHRINK_CACHE[digest]
            if cached is None:
                return None
            cached_data, cached_mime = cached
            return (data if cached_data is None else cached_data), cached_mime

    computed: tuple[str | None, str] | None
    try:
        with Image.open(io.BytesIO(base64.b64decode(data, validate=True))) as image:
            mime = _MEDIA_TYPES.get(image.format or "")
            if mime is None:
                computed = None
            else:
                # Image.open reads only the header; decode now so truncated payloads are dropped.
                image.load()
                width, height = image.size
                if max(width, height) <= _MAX_EDGE:
                    computed = (None, mime)
                else:
                    scale = _MAX_EDGE / max(width, height)
                    size = (max(1, round(width * scale)), max(1, round(height * scale)))
                    mode = "RGBA" if has_transparency(image) else "RGB"
                    resized = image.convert(mode).resize(size, Image.Resampling.LANCZOS)
                    computed = encode_image(resized)
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        # Invalid image bytes are removed, and text in the message is kept.
        computed = None

    with _CACHE_LOCK:
        _SHRINK_CACHE[digest] = computed
        _SHRINK_CACHE.move_to_end(digest)
        while len(_SHRINK_CACHE) > _CACHE_SIZE:
            _SHRINK_CACHE.popitem(last=False)

    if computed is None:
        return None
    shrunk, resolved_mime = computed
    return (data if shrunk is None else shrunk), resolved_mime


def _shrink(data: object, media_type: object) -> tuple[str, str] | None:
    """Return (base64, MIME) for a supported image, shrunk when oversized; None to drop it.

    Small images keep their exact bytes after decode validation; only the label is corrected.
    Oversized images with real transparency stay PNG while under 5 MB, else fall back to JPEG.
    """
    del media_type  # A label can be wrong; the bytes say what the image is.
    if not isinstance(data, str):
        return None
    return _shrink_payload(data)


def _clamp_data_url(url: str) -> tuple[str, str] | None:
    """Clamp a `data:...;base64,...` URL; return `(url, mime)`, or None to drop."""
    header, original = url.split(",", 1)
    media_type = header[5:].split(";", 1)[0]
    result = _shrink(original, media_type)
    if result is None:
        return None
    data, mime = result
    if data == original and mime == media_type:
        return url, mime
    return f"data:{mime};base64,{data}", mime


def _clamp_block(block: _Block) -> _Block | None:
    if isinstance(block, str):
        return block
    kind = block.get("type")
    if kind == "image":
        source = block.get("source")
        if isinstance(source, dict) and source.get("type") == "base64":
            result = _shrink(source.get("data"), source.get("media_type"))
            if result is None:
                return None
            data, mime = result
            return (
                block
                if data == source.get("data") and mime == source.get("media_type")
                else {
                    **block,
                    "source": {**source, "data": data, "media_type": mime},
                }
            )
        field = "data" if block.get("source_type") == "base64" else "base64"
        if field in block:
            result = _shrink(block[field], block.get("mime_type"))
            if result is None:
                return None
            data, mime = result
            if data == block[field] and mime == block.get("mime_type"):
                return block
            return {**block, field: data, "mime_type": mime}
        url = block.get("url")
        if isinstance(url, str) and url.startswith("data:") and ";base64," in url:
            clamped_data = _clamp_data_url(url)
            if clamped_data is None:
                return None
            clamped_url, mime = clamped_data
            if clamped_url == url and ("mime_type" not in block or block.get("mime_type") == mime):
                return block
            updated: dict[str, object] = {**block, "url": clamped_url}
            if "mime_type" in block:
                updated["mime_type"] = mime
            return updated
    if kind == "image_url":
        image_url = block.get("image_url")
        url = image_url.get("url") if isinstance(image_url, dict) else image_url
        if isinstance(url, str) and url.startswith("data:") and ";base64," in url:
            clamped_data = _clamp_data_url(url)
            if clamped_data is None:
                return None
            clamped_url, _ = clamped_data
            if clamped_url == url:
                return block
            return {
                **block,
                "image_url": (
                    {**image_url, "url": clamped_url}
                    if isinstance(image_url, dict)
                    else clamped_url
                ),
            }
    return block


def _clamp_request(request: ModelRequest) -> ModelRequest:
    messages: list[AnyMessage] = []
    changed = False
    for message in request.messages:
        if isinstance(message.content, str):
            messages.append(message)
            continue
        # Message content is the dynamic boundary; all other data stays typed.
        original = cast(list[_Block], message.content)
        content = [result for block in original if (result := _clamp_block(block)) is not None]
        if original and not content:
            content = [{"type": "text", "text": _DROPPED_IMAGE_NOTE}]
        if content == original:
            messages.append(message)
        else:
            changed = True
            messages.append(message.model_copy(update={"content": content}))
    return request.override(messages=messages) if changed else request


class ImageClampMiddleware(AgentMiddleware):
    """Limit inline images to a 1500-pixel long edge before each model call."""

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        return handler(_clamp_request(request))

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        return await handler(await asyncio.to_thread(_clamp_request, request))
