"""Minimal zero-dependency SAIG OpenAI-compatible client with automatic offline fallback."""
from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _load_env() -> dict[str, str]:
    env = dict(os.environ)
    for p in (
        Path(__file__).resolve().parent.parent / ".env",
        Path.cwd() / ".env",
        Path.cwd().parent / ".env",
    ):
        if p.is_file():
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


def get_config() -> dict[str, str]:
    env = _load_env()
    return {
        "base": env.get("SAIG_API_BASE", "https://llm.markyin.com/v1").rstrip("/"),
        "key": env.get("SAIG_API_KEY", ""),
        "model": env.get("SAIG_MODEL", "qwen3.8-flash"),
        "strong_model": env.get("SAIG_STRONG_MODEL", "qwen4-max"),
        "image_model": env.get("SAIG_IMAGE_MODEL", "qwen-image-2.0"),
    }


def chat(
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float = 0.4,
    max_tokens: int = 1200,
    timeout: int = 25,
) -> tuple[str | None, str]:
    """Return (content, mode) where mode is 'live:<model>' or 'fallback:<reason>'."""
    cfg = get_config()
    if not cfg["key"]:
        return None, "fallback:no_api_key"
    use_model = model or cfg["model"]
    payload = json.dumps(
        {
            "model": use_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{cfg['base']}/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg['key']}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["choices"][0]["message"]["content"].strip()
        return text, f"live:{use_model}"
    except Exception as exc:
        return None, f"fallback:{type(exc).__name__}"


def chat_json(
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    temperature: float = 0.3,
    max_tokens: int = 1500,
    timeout: int = 30,
) -> tuple[Any | None, str]:
    raw, mode = chat(messages, model=model, temperature=temperature, max_tokens=max_tokens, timeout=timeout)
    if not raw:
        return None, mode
    # Strip markdown fences if present
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)
    for candidate in (cleaned, raw):
        try:
            return json.loads(candidate), mode
        except Exception:
            pass
    m = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", raw)
    if m:
        try:
            return json.loads(m.group(1)), mode
        except Exception:
            pass
    return None, f"fallback:json_parse_error"


def generate_image(
    prompt: str,
    save_path: Path,
    *,
    model: str | None = None,
    size: str = "1024x1024",
    timeout: int = 45,
) -> tuple[bool, str]:
    """Generate image via SAIG /v1/images/generations and write to save_path."""
    cfg = get_config()
    if not cfg["key"]:
        return False, "fallback:no_api_key"
    use_model = model or cfg["image_model"]
    payload = json.dumps(
        {
            "model": use_model,
            "prompt": prompt,
            "n": 1,
            "size": size,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{cfg['base']}/images/generations",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg['key']}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        item = data["data"][0]
        save_path.parent.mkdir(parents=True, exist_ok=True)
        if item.get("b64_json"):
            save_path.write_bytes(base64.b64decode(item["b64_json"]))
            return True, f"live:{use_model}"
        if item.get("url"):
            with urllib.request.urlopen(item["url"], timeout=timeout) as img_resp:
                save_path.write_bytes(img_resp.read())
            return True, f"live:{use_model}"
        return False, "fallback:empty_image_response"
    except Exception as exc:
        return False, f"fallback:{type(exc).__name__}"
