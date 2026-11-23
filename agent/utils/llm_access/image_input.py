"""Build OpenAI-compatible user content with images for multimodal models.

Blackboard images are stored either as local file names (``tmp_imgs/xxx.png``)
or as full URLs. Local files and URLs pointing to the local ``tmp_imgs``
directory are encoded as base64 data URLs so the model provider can read them
even when it cannot reach this server.

Before encoding, a locally-loaded image can optionally be downscaled so its
longer edge is at most ``image_max_dimension`` pixels. This cuts the
vision-token cost of large charts/photos. The policy is driven by the
``image_downsample`` config key (see :func:`resolve_image_max_dimension`) and
only affects the bytes sent to the model — files under ``tmp_imgs`` are never
modified. External ``http(s)`` URLs and ``data:`` URLs are passed through
unchanged (they are not downloaded or re-decoded here).
"""

import base64
import io
import mimetypes
import os
from functools import lru_cache
from urllib.parse import urlparse

from PIL import Image

from utils.get_config import config_data
from agent.utils.llm_access.LLM import get_current_phase

LOCAL_IMAGE_DIR = "tmp_imgs"
MAX_IMAGE_BYTES = 20 * 1024 * 1024

# Values accepted by the ``image_downsample`` config key.
DOWNSAMPLE_ALL = "all"
DOWNSAMPLE_EXCEPT_OBSERVE = "except_observe"
DOWNSAMPLE_NONE = "none"
_DOWNSAMPLE_MODES = (DOWNSAMPLE_ALL, DOWNSAMPLE_EXCEPT_OBSERVE, DOWNSAMPLE_NONE)
DEFAULT_DOWNSAMPLE_MODE = DOWNSAMPLE_EXCEPT_OBSERVE
DEFAULT_MAX_DIMENSION = 1568


def resolve_image_max_dimension():
    """Return the max image dimension (px) to apply for the current LLM call.

    ``0`` means "do not downscale". Derived from the ``image_downsample`` mode
    and ``image_max_dimension`` in ``config.yaml``, combined with the current
    LLM phase (:func:`agent.utils.llm_access.LLM.get_current_phase`):

    - ``all``            -> always downscale;
    - ``except_observe`` -> downscale unless the current phase is ``observe``;
    - ``none``           -> never downscale.

    An unknown/missing mode falls back to ``except_observe``.
    """
    mode = str(config_data.get("image_downsample", DEFAULT_DOWNSAMPLE_MODE) or "").strip().lower()
    if mode not in _DOWNSAMPLE_MODES:
        mode = DEFAULT_DOWNSAMPLE_MODE
    if mode == DOWNSAMPLE_NONE:
        return 0
    if mode == DOWNSAMPLE_EXCEPT_OBSERVE and get_current_phase() == "observe":
        return 0
    try:
        value = int(config_data.get("image_max_dimension", DEFAULT_MAX_DIMENSION))
    except (TypeError, ValueError):
        value = DEFAULT_MAX_DIMENSION
    return value if value > 0 else 0


def _downscale_image_bytes(data, max_dim):
    """Downscale ``data`` so its longer edge is at most ``max_dim`` pixels.

    Returns ``(bytes, mime)`` for the resized image (JPEG stays JPEG at
    quality 85, everything else becomes PNG), or ``(data, None)`` when no
    resize is needed or the image cannot be decoded/re-encoded — the caller then
    keeps the original bytes and mime type.
    """
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception:
        return data, None
    try:
        width, height = image.size
        longest = max(width, height)
        if longest <= max_dim:
            return data, None
        image_format = (image.format or "").upper()
        scale = max_dim / float(longest)
        new_size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
        resample = getattr(Image, "Resampling", Image).LANCZOS
        resized = image.resize(new_size, resample)
        buffer = io.BytesIO()
        if image_format in ("JPEG", "JPG"):
            resized.convert("RGB").save(buffer, format="JPEG", quality=85, optimize=True)
            return buffer.getvalue(), "image/jpeg"
        resized.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue(), "image/png"
    except Exception:
        return data, None
    finally:
        image.close()


@lru_cache(maxsize=256)
def _encode_local_image(path, mtime_ns, size, max_dim):
    try:
        with open(path, "rb") as image_file:
            data = image_file.read()
    except OSError:
        return None
    mime_type = mimetypes.guess_type(path)[0] or "image/png"
    if max_dim:
        data, resized_mime = _downscale_image_bytes(data, max_dim)
        if resized_mime:
            mime_type = resized_mime
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def _local_image_data_url(filename, max_dim=0):
    if not filename:
        return None
    path = os.path.join(LOCAL_IMAGE_DIR, filename)
    try:
        stat = os.stat(path)
    except OSError:
        return None
    if not os.path.isfile(path) or stat.st_size > MAX_IMAGE_BYTES:
        return None
    mime_type = mimetypes.guess_type(path)[0]
    if not mime_type or not mime_type.startswith("image/"):
        return None
    return _encode_local_image(path, stat.st_mtime_ns, stat.st_size, int(max_dim or 0))


def _resolve_image_url(value, max_dim=0):
    text = str(value or "").strip()
    if not text:
        return None
    # A usable image reference is a single clean token. HTML fragments and
    # multi-line strings (e.g. an accidentally captured iframe) must not be sent
    # as an image_url, otherwise the model gateway rejects the whole request.
    if any(ch.isspace() for ch in text) or "<" in text or ">" in text:
        return None
    if text.startswith("data:image/"):
        return text

    parsed = urlparse(text)
    if parsed.scheme in ("http", "https"):
        if "/tmp_imgs/" in parsed.path.replace("\\", "/"):
            return _local_image_data_url(os.path.basename(parsed.path), max_dim)
        return text

    if text.startswith("file://"):
        text = urlparse(text).path

    filename = os.path.basename(text.replace("\\", "/"))
    return _local_image_data_url(filename, max_dim)


def _image_label(value, index):
    text = str(value or "").strip()
    if not text or text.startswith("data:image/"):
        return f"image_{index}"
    parsed = urlparse(text)
    if parsed.scheme in ("http", "https"):
        return os.path.basename(parsed.path) or text
    return os.path.basename(text.replace("\\", "/")) or text


def build_user_content(text, images=None, max_dim=0):
    """Return a plain string when there are no usable images, else content parts.

    ``max_dim`` > 0 downscales locally-loaded images to that longer-edge size
    before encoding (see :func:`resolve_image_max_dimension`); ``0`` disables it.
    """
    parts = [{"type": "text", "text": text or ""}]
    seen = set()
    for index, image in enumerate(images or [], 1):
        url = _resolve_image_url(image, max_dim)
        if not url or url in seen:
            continue
        seen.add(url)
        parts.append({
            "type": "text",
            "text": f"Image filename: {_image_label(image, index)}",
        })
        parts.append({"type": "image_url", "image_url": {"url": url}})
    if len(parts) == 1:
        return text
    return parts
