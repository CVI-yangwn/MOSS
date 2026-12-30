"""Voice API routes (ASR, TTS, cloning, streaming)."""

import asyncio
import json
import logging
import os
import threading
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import JSONResponse
from starlette.responses import StreamingResponse

router = APIRouter()
log = logging.getLogger("moss")

_tts_pool_lock = threading.Lock()
_tts_pool_cache: list[str] = []
_tts_pool_cache_time: float = 0
_tts_pool_index = 0


def _voice_session():
    import requests as req
    s = req.Session()
    s.trust_env = False
    return s


def _primary_voice_url():
    return os.environ.get("VOICE_SERVER_URL", "http://127.0.0.1:8200")


def _get_tts_pool():
    pool_env = os.environ.get("VOICE_TTS_POOL", "")
    if pool_env:
        return [u.strip() for u in pool_env.split(",") if u.strip()]
    primary = _primary_voice_url()
    # If primary is not localhost, use it directly (remote mode)
    if "127.0.0.1" not in primary and "localhost" not in primary:
        return [primary]
    base = "http://127.0.0.1"
    pool = []
    for port in range(8200, 8208):
        try:
            resp = _voice_session().get(f"{base}:{port}/health", timeout=1)
            if resp.status_code == 200 and resp.json().get("tts_loaded"):
                pool.append(f"{base}:{port}")
        except Exception:
            pass
    return pool if pool else [primary]


def _pick_tts_url():
    global _tts_pool_index, _tts_pool_cache, _tts_pool_cache_time
    now = time.time()
    with _tts_pool_lock:
        if now - _tts_pool_cache_time > 60 or not _tts_pool_cache:
            _tts_pool_cache = _get_tts_pool()
            _tts_pool_cache_time = now
        pool = _tts_pool_cache
        if not pool:
            return _primary_voice_url()
        url = pool[_tts_pool_index % len(pool)]
        _tts_pool_index += 1
    return url


def _broadcast_clone_reload():
    """Notify all pool instances to reload voice clones from disk."""
    pool = _get_tts_pool()
    primary = _primary_voice_url()
    for url in pool:
        if url == primary:
            continue
        try:
            _voice_session().post(f"{url}/v1/voice/clone/reload", timeout=30)
        except Exception:
            pass


@router.get("/api/voice/status")
async def voice_status():
    voice_url = _primary_voice_url()
    try:
        resp = _voice_session().get(f"{voice_url}/health", timeout=3)
        data = resp.json()
        return JSONResponse({"available": data.get("asr_loaded", False), "loaded": data.get("tts_loaded", False), "model": "Qwen3-ASR+TTS"})
    except Exception:
        return JSONResponse({"available": False, "loaded": False, "model": "Qwen3-ASR+TTS"})


@router.post("/api/voice/asr")
async def voice_asr(request: Request):
    body = await request.json()
    audio_b64 = body.get("audio", "")
    if not audio_b64:
        return JSONResponse({"error": "audio field is required"}, status_code=400)
    voice_url = _primary_voice_url()

    def _call():
        return _voice_session().post(f"{voice_url}/v1/asr", json={"audio": audio_b64}, timeout=30).json()

    try:
        return JSONResponse(await asyncio.to_thread(_call))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/voice/chat")
async def voice_chat(request: Request):
    body = await request.json()
    audio_b64 = body.get("audio", "")
    if not audio_b64:
        return JSONResponse({"error": "audio field is required"}, status_code=400)
    voice_url = _primary_voice_url()

    def _call():
        return _voice_session().post(f"{voice_url}/v1/voice/chat", json={
            "audio": audio_b64, "generate_audio": body.get("generate_audio", False),
        }, timeout=60).json()

    try:
        return JSONResponse(await asyncio.to_thread(_call))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/voice/tts")
async def voice_tts(request: Request):
    body = await request.json()
    text = body.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "text required"}, status_code=400)
    voice_url = _pick_tts_url()

    def _call():
        return _voice_session().post(f"{voice_url}/v1/tts", json={
            "text": text, "language": body.get("language", "Chinese"), "speaker": body.get("speaker", "Vivian"),
        }, timeout=60).json()

    try:
        return JSONResponse(await asyncio.to_thread(_call))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/voice/clone/register")
async def voice_clone_register(request: Request):
    body = await request.json()
    voice_url = _primary_voice_url()

    def _reg():
        resp = _voice_session().post(f"{voice_url}/v1/voice/clone/register", json=body, timeout=120)
        return resp.json(), resp.status_code

    try:
        result, status = await asyncio.to_thread(_reg)
        if status == 200 and result.get("success"):
            asyncio.get_event_loop().run_in_executor(None, _broadcast_clone_reload)
        return JSONResponse(result, status_code=status)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/voice/clone/status")
async def voice_clone_status():
    try:
        return JSONResponse(_voice_session().get(f"{_primary_voice_url()}/v1/voice/clone/status", timeout=5).json())
    except Exception:
        return JSONResponse({"registered": False, "voices": []})


@router.get("/api/voice/clone/list")
async def voice_clone_list():
    presets = [{"id": "_vivian", "name": "Vivian (女)", "type": "preset"}]
    try:
        data = _voice_session().get(f"{_primary_voice_url()}/v1/voice/clone/list", timeout=5).json()
        clones = [{"type": "clone", **v} for v in data.get("voices", [])]
        return JSONResponse({"voices": presets + clones, "default": data.get("default")})
    except Exception:
        return JSONResponse({"voices": presets, "default": None})


@router.delete("/api/voice/clone/{voice_id}")
async def voice_clone_delete(voice_id: str):
    try:
        resp = _voice_session().delete(f"{_primary_voice_url()}/v1/voice/clone/{voice_id}", timeout=10)
        result = resp.json()
        if resp.status_code == 200 and result.get("success"):
            asyncio.get_event_loop().run_in_executor(None, _broadcast_clone_reload)
        return JSONResponse(result, status_code=resp.status_code)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/voice/clone/{voice_id}/rename")
async def voice_clone_rename(voice_id: str, request: Request):
    body = await request.json()
    try:
        resp = _voice_session().post(f"{_primary_voice_url()}/v1/voice/clone/{voice_id}/rename", json=body, timeout=10)
        return JSONResponse(resp.json(), status_code=resp.status_code)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/voice/clone/{voice_id}/preview")
async def voice_clone_preview(voice_id: str):
    try:
        resp = _voice_session().get(f"{_pick_tts_url()}/v1/voice/clone/{voice_id}/preview", timeout=30)
        return JSONResponse(resp.json(), status_code=resp.status_code)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/voice/clone/{voice_id}/ref_audio")
async def voice_clone_ref_audio(voice_id: str):
    try:
        resp = _voice_session().get(f"{_primary_voice_url()}/v1/voice/clone/{voice_id}/ref_audio", timeout=15)
        return JSONResponse(resp.json(), status_code=resp.status_code)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/voice/tts/stream")
async def voice_tts_stream(request: Request):
    body = await request.json()
    text = body.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "text required"}, status_code=400)
    voice_url = _pick_tts_url()
    voice_id = body.get("voice_id", "")
    language = body.get("language", "Chinese")

    if voice_id and voice_id.startswith("_"):
        speaker_map = {"_vivian": "Vivian"}
        target_url = f"{voice_url}/v1/tts/stream"
        payload = {"text": text, "language": language, "speaker": speaker_map.get(voice_id, "Vivian")}
    else:
        target_url = f"{voice_url}/v1/tts/clone/stream"
        payload = {"text": text, "language": language}
        if voice_id:
            payload["voice_id"] = voice_id

    def proxy_sse():
        try:
            resp = _voice_session().post(target_url, json=payload, timeout=60, stream=True)
            if resp.status_code != 200:
                yield f"data: {json.dumps({'type': 'error', 'message': resp.text[:200]})}\n\n"
                return
            for line in resp.iter_lines(decode_unicode=True):
                if line:
                    yield line + "\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"

    return StreamingResponse(proxy_sse(), media_type="text/event-stream")


@router.websocket("/ws/voice/stream")
async def voice_stream(websocket: WebSocket):
    await websocket.accept()
    try:
        from ..voice_model import get_voice_model
    except ImportError:
        from voice_model import get_voice_model

    vm = get_voice_model()
    if not vm.is_available:
        await websocket.send_json({"type": "error", "message": "Voice model not available"})
        await websocket.close()
        return

    import websockets
    voice_ws = None

    async def connect():
        nonlocal voice_ws
        try:
            voice_ws = await websockets.connect("ws://127.0.0.1:8200/ws/voice/stream", max_size=50 * 1024 * 1024)
        except Exception as e:
            await websocket.send_json({"type": "error", "message": f"Cannot connect: {e}"})
            return False
        return True

    async def forward():
        try:
            async for msg in voice_ws:
                await websocket.send_text(msg)
        except Exception:
            pass

    if not await connect():
        await websocket.close()
        return

    forward_task = asyncio.create_task(forward())
    audio_buffer = []

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            msg_type = data.get("type")
            if msg_type == "audio_data":
                await voice_ws.send(raw)
            elif msg_type == "audio_chunk":
                audio_buffer.append(data.get("data", ""))
            elif msg_type == "end_of_speech":
                if not audio_buffer:
                    await websocket.send_json({"type": "error", "message": "No audio received"})
                    continue
                import base64 as b64
                combined = b"".join(b64.b64decode(c) for c in audio_buffer)
                audio_buffer.clear()
                await voice_ws.send(json.dumps({"type": "audio_data", "audio": b64.b64encode(combined).decode(), "text": data.get("text")}))
            elif msg_type == "interrupt":
                audio_buffer.clear()
                if voice_ws:
                    await voice_ws.send(json.dumps({"type": "interrupt"}))
    except WebSocketDisconnect:
        pass
    except Exception as e:
        log.error("voice_stream error: %s", e)
    finally:
        forward_task.cancel()
        if voice_ws:
            await voice_ws.close()
