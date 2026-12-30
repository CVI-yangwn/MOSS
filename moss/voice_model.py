"""
Voice model proxy — MOSS calls this module, which forwards to the
standalone MiniCPM-o inference server at http://127.0.0.1:8200.

The inference server runs in its own venv (transformers==4.44.2) and keeps
the model permanently loaded on GPU. This module is just a thin HTTP client.
"""

import os
import io
import base64
import logging
import requests
from typing import Optional, Generator
from dataclasses import dataclass

logger = logging.getLogger(__name__)

VOICE_SERVER_URL = os.environ.get("VOICE_SERVER_URL", "http://127.0.0.1:8200")
SAMPLE_RATE = 16000


@dataclass
class VoiceResponse:
    text: str
    audio_base64: Optional[str] = None
    duration: float = 0.0


@dataclass
class StreamChunk:
    text: str = ""
    audio_wav: Optional[bytes] = None
    sampling_rate: int = SAMPLE_RATE
    is_final: bool = False


class VoiceModel:
    """Proxy to standalone voice inference server."""

    def __init__(self):
        self._session = requests.Session()
        self._session.trust_env = False  # bypass system proxy

    @property
    def is_available(self) -> bool:
        try:
            resp = self._session.get(f"{VOICE_SERVER_URL}/health", timeout=3)
            return resp.status_code == 200 and resp.json().get("model_loaded", False)
        except Exception:
            return False

    @property
    def is_loaded(self) -> bool:
        return self.is_available

    def chat(self, audio_base64: str, text: Optional[str] = None, language: str = 'zh') -> VoiceResponse:
        """Voice chat: audio in -> text + audio out."""
        payload = {"audio": audio_base64}
        if text:
            payload["text"] = text
        payload["language"] = language

        resp = self._session.post(
            f"{VOICE_SERVER_URL}/v1/voice/chat",
            json=payload,
            timeout=120,
        )
        resp.raise_for_status()
        data = resp.json()

        if "error" in data:
            raise RuntimeError(data["error"])

        return VoiceResponse(
            text=data.get("text", ""),
            audio_base64=data.get("audio"),
            duration=data.get("duration", 0.0),
        )

    def stream_chat(self, audio_base64: str, text: Optional[str] = None) -> Generator[StreamChunk, None, None]:
        """Streaming voice chat (collects all at once from server, yields single chunk)."""
        payload = {"audio": audio_base64}
        if text:
            payload["text"] = text

        resp = self._session.post(
            f"{VOICE_SERVER_URL}/v1/voice/stream",
            json=payload,
            timeout=120,
        )
        resp.raise_for_status()
        data = resp.json()

        if "error" in data:
            raise RuntimeError(data["error"])

        yield StreamChunk(
            text=data.get("text", ""),
            audio_wav=base64.b64decode(data["audio"]) if data.get("audio") else None,
            is_final=False,
        )
        yield StreamChunk(is_final=True)


_voice_model: Optional[VoiceModel] = None


def get_voice_model() -> VoiceModel:
    global _voice_model
    if _voice_model is None:
        _voice_model = VoiceModel()
    return _voice_model
