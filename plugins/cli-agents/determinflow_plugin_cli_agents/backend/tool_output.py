"""Keep tool text, never image data, in session records and events."""
from __future__ import annotations

import json
from typing import Any

IMAGE_PLACEHOLDER = "[图片]"


def _is_image(value: Any) -> bool:
    # MCP 图片块带 data，Claude 图片块带 source。
    return isinstance(value, dict) and value.get("type") == "image" and ("data" in value or "source" in value)


def drop_images(value: Any) -> Any:
    """Remove image blocks at any depth. A value holding nothing else becomes the placeholder."""
    if _is_image(value):
        return IMAGE_PLACEHOLDER
    if isinstance(value, list):
        kept = [drop_images(item) for item in value if not _is_image(item)]
        return kept if kept or not value else IMAGE_PLACEHOLDER
    if isinstance(value, dict):
        return {key: drop_images(item) for key, item in value.items()}
    return value


def raw_output_text(value: Any) -> str:
    value = drop_images(value)
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def acp_content_text(tool: dict[str, Any]) -> str:
    blocks = [item.get("content") or {} for item in tool.get("content") or [] if item.get("type") == "content"]
    text = "\n".join(block["text"] for block in blocks if block.get("type") == "text")
    return text or (IMAGE_PLACEHOLDER if any(map(_is_image, blocks)) else "")


def drop_image_notes(text: str, prefix: str) -> str:
    """Drop the lines a CLI adds in place of an image, so the tool's own text stays intact."""
    lines = text.split("\n")
    kept = [line for line in lines if not (line.startswith(prefix) and line.endswith("]"))]
    if len(kept) == len(lines):
        return text
    return "\n".join(kept) or IMAGE_PLACEHOLDER
