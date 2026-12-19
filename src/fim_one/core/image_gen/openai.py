"""OpenAI-compatible image generation provider.

Works with any proxy that implements the ``POST /v1/images/generations``
endpoint (the same interface as DALL-E), e.g. UniAPI's ``nano-banana-2``.
"""

from __future__ import annotations

import base64
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

from .base import BaseImageGen, ImageResult

_DEFAULT_BASE = "https://api.openai.com/v1"


class OpenAIImageGen(BaseImageGen):
    """Generate images via the OpenAI Images API (``/v1/images/generations``).

    Compatible with any relay/proxy that exposes the same endpoint, such as
    UniAPI (model ``gemini-nano-banana-2``).
    """

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
    ) -> None:
        self._api_key = api_key or os.environ.get("IMAGE_GEN_API_KEY", "")
        self._model = model or os.environ.get("IMAGE_GEN_MODEL", "") or "dall-e-3"
        self._base_url = (
            base_url or os.environ.get("IMAGE_GEN_BASE_URL", "") or _DEFAULT_BASE
        ).rstrip("/")

    async def generate(
        self,
        prompt: str,
        *,
        aspect_ratio: str = "1:1",
        output_dir: str,
    ) -> ImageResult:
        """Call the OpenAI-compatible images/generations endpoint."""
        url = f"{self._base_url}/images/generations"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        # Map aspect ratio to size (OpenAI Images API uses WxH).
        gpt_image = _is_gpt_image_model(self._model)
        size = _aspect_to_size(aspect_ratio, gpt_image=gpt_image)

        payload: dict[str, Any] = {
            "model": self._model,
            "prompt": prompt,
            "n": 1,
        }
        # gpt-image-* always returns base64 and rejects ``response_format``;
        # dall-e and relay models default to URLs and need it spelled out.
        if not gpt_image:
            payload["response_format"] = "b64_json"
        if size:
            payload["size"] = size

        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        items = data.get("data", [])
        if not items:
            raise ValueError("OpenAI Images API returned no data")

        image_b64 = items[0].get("b64_json", "")
        if not image_b64:
            raise ValueError("OpenAI Images API response contained no image data")

        image_bytes = base64.b64decode(image_b64)

        # Default to png; the API doesn't always specify mime type.
        ext = ".png"
        slug = re.sub(r"[^\w]+", "_", prompt[:40]).strip("_").lower()
        filename = f"{int(time.time())}_{slug}{ext}"

        out_path = Path(output_dir) / filename
        # The output directory is the conversation's workspace, which
        # sandboxed code can write to: never through a symlink left there.
        from fim_one.core.security import safe_fs

        _root, _parts = safe_fs.anchor_of(Path(output_dir))
        safe_fs.write_bytes(_root, (*_parts, filename), image_bytes)

        url_path = Path(output_dir).as_posix()
        return ImageResult(
            file_path=str(out_path),
            url=f"/{url_path}/{filename}",
            prompt=prompt,
            model=self._model,
        )


def _is_gpt_image_model(model: str) -> bool:
    return model.lower().startswith("gpt-image")


def _aspect_to_size(aspect_ratio: str, *, gpt_image: bool = False) -> str | None:
    """Best-effort mapping from aspect ratio to OpenAI ``size`` param.

    gpt-image-* only accepts 1024x1024 / 1536x1024 / 1024x1536, so wide and
    tall ratios snap to the nearest of those; dall-e keeps its own sizes.
    """
    if gpt_image:
        mapping = {
            "1:1": "1024x1024",
            "16:9": "1536x1024",
            "9:16": "1024x1536",
            "4:3": "1536x1024",
            "3:4": "1024x1536",
        }
    else:
        mapping = {
            "1:1": "1024x1024",
            "16:9": "1792x1024",
            "9:16": "1024x1792",
            "4:3": "1024x768",
            "3:4": "768x1024",
        }
    return mapping.get(aspect_ratio)
