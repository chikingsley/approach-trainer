"""Client for the Peacockery Voice HTTP API (text + async R2 batch ASR).

Replaces the retired ``superwhisper.peacockery.studio`` service client while keeping the
``SuperwhisperClient`` (``generate`` / ``generate_json``) and ``transcribe_file`` interface
expected by ``approach_trainer`` callers. All Superwhisper-backed traffic passes through
Peacockery Voice's server-side ``SuperwhisperGate``.

Config comes from the environment (or the nearest ``.env`` / ``.dev.vars`` walking up from this
file): ``PEACOCKERY_VOICE_BASE_URL`` (defaults to ``https://voice-lab.peacockery.studio``) and
``PEACOCKERY_VOICE_API_KEY`` (falling back to ``PEACOCKERY_VOICE_LAB_API_KEY``).
"""

from __future__ import annotations

import json
import mimetypes
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

import httpx

if TYPE_CHECKING:
    from collections.abc import Sequence

DEFAULT_BASE_URL = "https://voice-lab.peacockery.studio"
MODEL_ID = "anthropic-claude-sonnet-4-6"
DEFAULT_ASR_MODEL = "elevenlabs-scribe_v3"

_TEXT_PATH = "/v1/text"
_UPLOADS_PATH = "/v1/uploads"
_TRANSCRIPTIONS_PATH = "/v1/transcriptions"
_JOBS_PATH = "/v1/jobs"
_HTTP_TIMEOUT = 180.0
_POLL_INITIAL_SECONDS = 2.0
_POLL_MAX_SECONDS = 10.0
_POLL_DEADLINE_SECONDS = 1800.0

_LEGACY_MODEL_ALIASES: dict[str, str] = {
    "claude-sonnet-4-6": "anthropic-claude-sonnet-4-6",
    "claude-sonnet-5": "anthropic-claude-sonnet-5",
    "claude-sonnet-5-5": "anthropic-claude-sonnet-5-5",
    "scribe-v2": "elevenlabs-scribe_v2",
    "scribe-v3": "elevenlabs-scribe_v3",
}

_EXTENSION_MIME: dict[str, str] = {
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".mp4": "audio/mp4",
    ".oga": "audio/ogg",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
}


def parse_json_text(text: str) -> object:
    """Parse the first JSON value in a model response.

    Tolerates ```json fences, prose before the value, and trailing text after it.
    """
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    starts = [i for i in (stripped.find("{"), stripped.find("[")) if i != -1]
    value, _end = json.JSONDecoder().raw_decode(stripped, min(starts) if starts else 0)
    return value


def _normalize_model(model: str) -> str:
    """Map retired short aliases onto Peacockery Voice public model IDs."""
    return _LEGACY_MODEL_ALIASES.get(model, model)


def _content_type_for_path(path: Path) -> str:
    """Infer an allowed Peacockery Voice media content type from ``path``."""
    suffix = path.suffix.lower()
    if suffix in _EXTENSION_MIME:
        return _EXTENSION_MIME[suffix]
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed:
        return guessed
    return "audio/wav"


def _load_env_file(start: Path) -> dict[str, str]:
    """Best-effort parse of the nearest ``.env`` or ``.dev.vars`` walking up from ``start``."""
    for directory in (start, *start.parents):
        for filename in (".env", ".dev.vars"):
            env_path = directory / filename
            if not env_path.is_file():
                continue
            values: dict[str, str] = {}
            for raw_line in env_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
            if values:
                return values
    return {}


def _resolve_target() -> tuple[str, str]:
    """Return ``(base_url, api_key)`` from environment variables or a nearby dotenv file."""
    base = os.environ.get("PEACOCKERY_VOICE_BASE_URL")
    key = os.environ.get("PEACOCKERY_VOICE_API_KEY") or os.environ.get(
        "PEACOCKERY_VOICE_LAB_API_KEY"
    )
    if not base or not key:
        fallback = _load_env_file(Path(__file__).resolve().parent)
        base = base or fallback.get("PEACOCKERY_VOICE_BASE_URL")
        key = (
            key
            or fallback.get("PEACOCKERY_VOICE_API_KEY")
            or fallback.get("PEACOCKERY_VOICE_LAB_API_KEY")
        )
    if not key:
        msg = (
            "PEACOCKERY_VOICE_API_KEY (or PEACOCKERY_VOICE_LAB_API_KEY) must be set "
            "(in the environment or a .env / .dev.vars file)."
        )
        raise RuntimeError(msg)
    return (base or DEFAULT_BASE_URL).rstrip("/"), key


def _make_client() -> httpx.Client:
    """Build an httpx client bound to the Peacockery Voice base URL and Bearer key."""
    base, key = _resolve_target()
    return httpx.Client(
        base_url=base,
        headers={"Authorization": f"Bearer {key}"},
        timeout=_HTTP_TIMEOUT,
    )


def _upload_file(client: httpx.Client, path: Path) -> str:
    """Reserve, upload bytes directly to R2, and complete an upload; return ``input_key``."""
    data = path.read_bytes()
    content_type = _content_type_for_path(path)
    reserve_resp = client.post(
        _UPLOADS_PATH,
        json={
            "content_type": content_type,
            "filename": path.name,
            "size_bytes": len(data),
        },
    )
    reserve_resp.raise_for_status()
    reservation: dict[str, Any] = reserve_resp.json()
    upload_id = str(reservation["upload_id"])
    input_key = str(reservation["input_key"])
    transfer: dict[str, Any] = reservation["transfer"]

    completed_parts: list[dict[str, Any]] = []
    with httpx.Client(timeout=_HTTP_TIMEOUT) as r2_client:
        if transfer["kind"] == "single":
            put_resp = r2_client.put(
                str(transfer["url"]),
                headers=dict(transfer.get("headers") or {}),
                content=data,
            )
            put_resp.raise_for_status()
        else:
            part_size = int(transfer["part_size_bytes"])
            for part in transfer["parts"]:
                part_number = int(part["part_number"])
                start = (part_number - 1) * part_size
                end = min(len(data), start + part_size)
                put_resp = r2_client.put(
                    str(part["url"]),
                    headers=dict(part.get("headers") or {}),
                    content=data[start:end],
                )
                put_resp.raise_for_status()
                etag = put_resp.headers.get("etag", "").strip()
                completed_parts.append({"etag": etag, "part_number": part_number})

    complete_resp = client.post(
        f"{_UPLOADS_PATH}/{upload_id}/complete",
        json={"parts": completed_parts},
    )
    complete_resp.raise_for_status()
    return input_key


def _normalize_transcription_job(job: dict[str, Any]) -> dict[str, Any]:
    """Map a completed Peacockery Voice ``JobView`` onto legacy ``transcribe_file`` keys."""
    result: dict[str, Any] = dict(job.get("result") or {})
    content: dict[str, Any] = dict(result.get("content") or {})

    raw_words = ((content.get("words") or {}).get("items")) or []
    words = [
        {
            "end": item.get("end_seconds"),
            "speaker": item.get("speaker"),
            "start": item.get("start_seconds"),
            "text": item.get("text", ""),
        }
        for item in raw_words
    ]

    raw_turns = ((content.get("speaker_turns") or {}).get("items")) or []
    turns = [
        {
            "end": item.get("end_seconds"),
            "speaker": item.get("speaker"),
            "start": item.get("start_seconds"),
            "text": item.get("text", ""),
        }
        for item in raw_turns
    ]

    return {
        "job_id": job.get("job_id"),
        "language": result.get("language"),
        "result": result,
        "transcript": str(result.get("text") or ""),
        "turns": turns,
        "words": words,
    }


class SuperwhisperClient:
    """Text generation via the Peacockery Voice ``POST /v1/text`` endpoint."""

    def __init__(self, *, model: str = MODEL_ID) -> None:
        """Build the client, resolving the Peacockery Voice base URL and Bearer key."""
        self._model = _normalize_model(model)
        self._client = _make_client()

    def generate(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int = 1024,
        model: str | None = None,
        system: str | None = None,
        response_format: dict[str, object] | None = None,
    ) -> str:
        """Return generated text for a chat ``messages`` list."""
        del response_format
        outbound_messages = list(messages)
        if system is not None:
            outbound_messages = [{"role": "system", "content": system}, *outbound_messages]
        payload: dict[str, object] = {
            "maxOutputTokens": max_tokens,
            "messages": outbound_messages,
            "model": _normalize_model(model or self._model),
            "routing": {"attemptTimeoutMs": 120_000},
        }
        response = self._client.post(_TEXT_PATH, json=payload)
        response.raise_for_status()
        return str(response.json()["text"])

    def generate_json(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int = 1024,
        model: str | None = None,
        system: str | None = None,
        response_format: dict[str, object] | None = None,
    ) -> object:
        """Return the model's response parsed as JSON."""
        return parse_json_text(
            self.generate(
                messages,
                max_tokens=max_tokens,
                model=model,
                system=system,
                response_format=response_format,
            )
        )

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()

    def __enter__(self) -> Self:
        """Enter a context manager, returning ``self``."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Exit the context manager, closing the HTTP client."""
        self.close()


def transcribe_file(
    path: str | Path,
    *,
    asr_model: str = DEFAULT_ASR_MODEL,
    language: str | None = None,
    diarize: bool = False,
    detail: Sequence[str] | None = None,
    timestamps: bool = False,
    formats: Sequence[str] | None = None,
) -> dict[str, object]:
    """Upload one local audio file to Peacockery Voice, run batch ASR, and return its result."""
    del detail, timestamps, formats
    resolved = Path(path).resolve()
    payload: dict[str, object] = {
        "asr_model": _normalize_model(asr_model),
    }
    if language is not None:
        payload["language"] = language
    if diarize:
        payload["diarize"] = True

    with _make_client() as client:
        payload["input_key"] = _upload_file(client, resolved)
        create_resp = client.post(_TRANSCRIPTIONS_PATH, json=payload)
        create_resp.raise_for_status()
        job: dict[str, Any] = create_resp.json()
        job_id = str(job["job_id"])

        deadline = time.monotonic() + _POLL_DEADLINE_SECONDS
        delay = _POLL_INITIAL_SECONDS
        while job.get("status") not in {"succeeded", "failed"}:
            if time.monotonic() >= deadline:
                msg = f"Peacockery Voice transcription job {job_id} timed out"
                raise TimeoutError(msg)
            time.sleep(delay)
            delay = min(_POLL_MAX_SECONDS, delay * 1.5)
            poll_resp = client.get(f"{_JOBS_PATH}/{job_id}")
            poll_resp.raise_for_status()
            job = poll_resp.json()

    if job.get("status") == "failed":
        msg = f"Peacockery Voice transcription job {job_id} failed: {job.get('error')}"
        raise RuntimeError(msg)
    return _normalize_transcription_job(job)
