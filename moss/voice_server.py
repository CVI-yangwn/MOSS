"""
Qwen3 Voice Server — ASR + TTS (Streaming)
Uses FasterQwen3TTS for CUDA-graph accelerated streaming generation.
Port 8200.
"""

import io
import os
import json
import base64
import threading
import logging
import time
import tempfile
import subprocess
import numpy as np
import torch
import librosa
import soundfile as sf
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
import uvicorn

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger("voice_server")

MODEL_DIR = os.path.expanduser(os.environ.get("VOICE_MODEL_DIR", "~/models"))
ASR_MODEL_PATH = f"{MODEL_DIR}/Qwen3-ASR-1.7B"
TTS_MODEL_PATH = f"{MODEL_DIR}/Qwen3-TTS-12Hz-0.6B-CustomVoice"
TTS_BASE_PATH = f"{MODEL_DIR}/Qwen3-TTS-12Hz-0.6B-Base"
VOICE_CLONE_DIR = os.environ.get("VOICE_CLONE_DIR", os.path.join(os.path.dirname(os.path.dirname(__file__)), "persist", "voice_clones"))
DEVICE = os.environ.get("VOICE_DEVICE", "cuda:7")
IN_SAMPLE_RATE = 16000

app = FastAPI(title="Qwen3 Voice Server")


@app.middleware("http")
async def request_logger(request, call_next):
    from starlette.requests import Request
    start = time.time()
    client = request.client.host if request.client else "?"
    path = request.url.path
    if path == "/health":
        return await call_next(request)
    body_bytes = await request.body()
    body_preview = ""
    if body_bytes:
        try:
            body_json = json.loads(body_bytes)
            preview = {k: (f"<{len(v)} chars>" if isinstance(v, str) and len(v) > 100 else v) for k, v in body_json.items()}
            body_preview = json.dumps(preview, ensure_ascii=False)[:300]
        except Exception:
            body_preview = f"<{len(body_bytes)} bytes>"
    # Reconstruct request body for downstream
    async def receive():
        return {"type": "http.request", "body": body_bytes}
    request = Request(request.scope, receive)
    response = await call_next(request)
    elapsed = time.time() - start
    log.info(f"[REQ] {client} {request.method} {path} | body={body_preview} | status={response.status_code} | {elapsed:.2f}s")
    return response


asr_model = None
tts_model = None       # FasterQwen3TTS (CustomVoice)
tts_base_model = None  # FasterQwen3TTS (Base, for voice cloning)
asr_lock = threading.Lock()
tts_lock = threading.Lock()
clone_lock = threading.Lock()

# Cached voice clone prompts (multi-voice: voice_id -> prompt)
_voice_clone_prompts: dict = {}  # {voice_id: prompt_items}
_voice_clone_default: str | None = None  # Last registered voice_id (used as default)


def decode_audio(audio_bytes: bytes, target_sr: int = IN_SAMPLE_RATE) -> np.ndarray:
    """Decode audio bytes (any format incl. WebM/Opus) to numpy via ffmpeg fallback."""
    try:
        audio_np, _ = librosa.load(io.BytesIO(audio_bytes), sr=target_sr, mono=True)
        return audio_np
    except Exception:
        pass
    tmp_in = tempfile.NamedTemporaryFile(suffix='.webm', delete=False)
    tmp_out = tempfile.NamedTemporaryFile(suffix='.wav', delete=False)
    try:
        tmp_in.write(audio_bytes)
        tmp_in.close()
        tmp_out.close()
        subprocess.run(
            ['ffmpeg', '-y', '-i', tmp_in.name, '-ar', str(target_sr), '-ac', '1', '-f', 'wav', tmp_out.name],
            capture_output=True, timeout=30
        )
        audio_np, _ = librosa.load(tmp_out.name, sr=target_sr, mono=True)
        return audio_np
    finally:
        os.unlink(tmp_in.name)
        os.unlink(tmp_out.name)


def load_models():
    global asr_model, tts_model, tts_base_model, _voice_clone_prompts, _voice_clone_default
    log.info(f"Loading Qwen3-ASR on {DEVICE}...")
    start = time.time()

    from qwen_asr import Qwen3ASRModel
    asr_model = Qwen3ASRModel.from_pretrained(
        ASR_MODEL_PATH,
        dtype=torch.bfloat16,
        device_map=DEVICE,
        max_new_tokens=512,
    )
    log.info(f"ASR loaded in {time.time() - start:.1f}s")

    log.info(f"Loading FasterQwen3TTS CustomVoice on {DEVICE}...")
    t2 = time.time()
    from faster_qwen3_tts import FasterQwen3TTS
    tts_model = FasterQwen3TTS.from_pretrained(
        TTS_MODEL_PATH,
        device=DEVICE,
        dtype=torch.bfloat16,
    )
    log.info(f"TTS CustomVoice loaded in {time.time() - t2:.1f}s")

    log.info(f"Loading FasterQwen3TTS Base (voice clone) on {DEVICE}...")
    t3 = time.time()
    tts_base_model = FasterQwen3TTS.from_pretrained(
        TTS_BASE_PATH,
        device=DEVICE,
        dtype=torch.bfloat16,
    )
    log.info(f"TTS Base loaded in {time.time() - t3:.1f}s")

    # Load all cached voice clone prompts from subdirectories
    os.makedirs(VOICE_CLONE_DIR, exist_ok=True)

    # Migrate old single-voice format (default_ref.wav) to new multi-voice format
    old_ref = os.path.join(VOICE_CLONE_DIR, "default_ref.wav")
    old_meta = os.path.join(VOICE_CLONE_DIR, "default_prompt.json")
    if os.path.exists(old_ref) and not os.path.isdir(os.path.join(VOICE_CLONE_DIR, "default")):
        new_dir = os.path.join(VOICE_CLONE_DIR, "default")
        os.makedirs(new_dir, exist_ok=True)
        os.rename(old_ref, os.path.join(new_dir, "ref.wav"))
        if os.path.exists(old_meta):
            os.rename(old_meta, os.path.join(new_dir, "meta.json"))

    # Scan all voice subdirectories
    for entry in sorted(os.listdir(VOICE_CLONE_DIR)):
        voice_dir = os.path.join(VOICE_CLONE_DIR, entry)
        if not os.path.isdir(voice_dir):
            continue
        ref_path = os.path.join(voice_dir, "ref.wav")
        if not os.path.exists(ref_path):
            continue
        try:
            ref_text = None
            meta_path = os.path.join(voice_dir, "meta.json")
            if os.path.exists(meta_path):
                with open(meta_path, 'r') as f:
                    meta = json.load(f)
                    ref_text = meta.get("ref_text")
            items = tts_base_model.model.create_voice_clone_prompt(
                ref_audio=ref_path,
                ref_text=ref_text,
                x_vector_only_mode=(ref_text is None),
            )
            _voice_clone_prompts[entry] = items
            _voice_clone_default = entry
            log.info(f"Loaded voice clone: {entry}")
        except Exception as e:
            log.warning(f"Failed to load voice clone '{entry}': {e}")

    log.info(f"Loaded {len(_voice_clone_prompts)} voice clone(s)")
    log.info(f"All models loaded in {time.time() - start:.1f}s")


@app.on_event("startup")
def startup():
    load_models()


@app.get("/health")
def health():
    return {
        "status": "ok",
        "asr_loaded": asr_model is not None,
        "tts_loaded": tts_model is not None,
        "tts_base_loaded": tts_base_model is not None,
        "voice_clone_ready": len(_voice_clone_prompts) > 0,
        "voice_count": len(_voice_clone_prompts),
        "device": DEVICE,
    }


@app.post("/v1/asr")
def asr_endpoint(request_data: dict):
    """Speech-to-text: audio in -> text out."""
    audio_b64 = request_data.get("audio", "")
    if not audio_b64:
        return JSONResponse({"error": "audio field required"}, status_code=400)

    language = request_data.get("language")

    try:
        audio_bytes = base64.b64decode(audio_b64)
        audio_np = decode_audio(audio_bytes)
    except Exception as e:
        return JSONResponse({"error": f"Audio decode failed: {e}"}, status_code=400)

    with asr_lock:
        try:
            results = asr_model.transcribe(
                audio=(audio_np, IN_SAMPLE_RATE),
                language=language,
            )
            text = results[0].text if results else ""
            detected_lang = results[0].language if results else None
        except Exception as e:
            log.error(f"ASR error: {e}")
            return JSONResponse({"error": str(e)}, status_code=500)

    return {"text": text, "language": detected_lang}


@app.post("/v1/tts")
def tts_endpoint(request_data: dict):
    """Text-to-speech: text in -> audio out."""
    text = request_data.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "text field required"}, status_code=400)

    language = request_data.get("language", "Chinese")
    speaker = request_data.get("speaker", "Vivian")
    instruct = request_data.get("instruct", "")

    if len(text) > 500:
        text = text[:500] + "..."

    with tts_lock:
        try:
            wavs, sr = tts_model.generate_custom_voice(
                text=text,
                speaker=speaker,
                language=language,
                instruct=instruct if instruct else None,
            )
        except Exception as e:
            log.error(f"TTS error: {e}")
            return JSONResponse({"error": str(e)}, status_code=500)

    wav_data = wavs[0]
    if isinstance(wav_data, torch.Tensor):
        wav_data = wav_data.cpu().numpy()

    buf = io.BytesIO()
    sf.write(buf, wav_data, sr, format='WAV')
    audio_b64 = base64.b64encode(buf.getvalue()).decode()
    duration = len(wav_data) / sr

    return {"audio": audio_b64, "duration": duration, "sample_rate": sr}


@app.post("/v1/tts/stream")
def tts_stream_endpoint(request_data: dict):
    """Streaming TTS for preset voices. Returns SSE with audio chunks."""
    text = request_data.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "text field required"}, status_code=400)

    language = request_data.get("language", "Chinese")
    speaker = request_data.get("speaker", "Vivian")
    instruct = request_data.get("instruct", "")

    if len(text) > 500:
        text = text[:500] + "..."

    def generate():
        total_samples = 0
        chunk_idx = 0
        with tts_lock:
            try:
                for audio_chunk, sr, timing in tts_model.generate_custom_voice_streaming(
                    text=text,
                    speaker=speaker,
                    language=language,
                    instruct=instruct if instruct else None,
                    chunk_size=12,
                ):
                    pcm_int16 = (audio_chunk * 32767).clip(-32768, 32767).astype(np.int16)
                    pcm_b64 = base64.b64encode(pcm_int16.tobytes()).decode()
                    is_final = timing.get("is_final", False)
                    total_samples += len(audio_chunk)
                    evt = json.dumps({"type": "audio_chunk", "data": pcm_b64, "sr": sr, "index": chunk_idx, "is_final": is_final})
                    yield f"data: {evt}\n\n"
                    chunk_idx += 1
            except Exception as e:
                log.error(f"TTS stream error: {e}")
                yield f"data: {json.dumps({'type': 'error', 'error': str(e)})}\n\n"
                return
        duration = total_samples / 24000
        yield f"data: {json.dumps({'type': 'done', 'chunks': chunk_idx, 'duration': round(duration, 2)})}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@app.post("/v1/tts/clone/stream")
def tts_clone_stream_endpoint(request_data: dict):
    """Streaming TTS for cloned voices. Returns SSE with audio chunks."""
    text = request_data.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "text field required"}, status_code=400)
    if tts_base_model is None:
        return JSONResponse({"error": "Base TTS model not loaded"}, status_code=503)

    voice_id = request_data.get("voice_id", "") or _voice_clone_default
    if not voice_id or voice_id not in _voice_clone_prompts:
        return JSONResponse({"error": f"Voice '{voice_id}' not registered"}, status_code=400)

    language = request_data.get("language", "Chinese")
    if len(text) > 500:
        text = text[:500] + "..."

    def generate():
        total_samples = 0
        chunk_idx = 0
        with clone_lock:
            try:
                for audio_chunk, sr, timing in tts_base_model.generate_voice_clone_streaming(
                    text=text,
                    language=language,
                    voice_clone_prompt=_voice_clone_prompts[voice_id],
                    chunk_size=12,
                ):
                    pcm_int16 = (audio_chunk * 32767).clip(-32768, 32767).astype(np.int16)
                    pcm_b64 = base64.b64encode(pcm_int16.tobytes()).decode()
                    is_final = timing.get("is_final", False)
                    total_samples += len(audio_chunk)
                    evt = json.dumps({"type": "audio_chunk", "data": pcm_b64, "sr": sr, "index": chunk_idx, "is_final": is_final})
                    yield f"data: {evt}\n\n"
                    chunk_idx += 1
            except Exception as e:
                log.error(f"TTS clone stream error: {e}")
                yield f"data: {json.dumps({'type': 'error', 'error': str(e)})}\n\n"
                return
        duration = total_samples / 24000
        yield f"data: {json.dumps({'type': 'done', 'chunks': chunk_idx, 'duration': round(duration, 2)})}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


@app.post("/v1/voice/chat")
def voice_chat(request_data: dict):
    """Audio in -> ASR text out (+ optional TTS acknowledgment)."""
    audio_b64 = request_data.get("audio", "")
    if not audio_b64:
        return JSONResponse({"error": "audio field required"}, status_code=400)

    generate_audio = request_data.get("generate_audio", False)

    try:
        audio_bytes = base64.b64decode(audio_b64)
        audio_np = decode_audio(audio_bytes)
    except Exception as e:
        return JSONResponse({"error": f"Audio decode failed: {e}"}, status_code=400)

    # ASR
    with asr_lock:
        try:
            results = asr_model.transcribe(audio=(audio_np, IN_SAMPLE_RATE), language=None)
            text = results[0].text if results else ""
        except Exception as e:
            return JSONResponse({"error": f"ASR failed: {e}"}, status_code=500)

    # Optionally generate TTS acknowledgment
    audio_resp_b64 = None
    duration = 0.0
    if generate_audio and text:
        with tts_lock:
            try:
                wavs, sr = tts_model.generate_custom_voice(
                    text=f"好的，我已收到：{text}",
                    speaker="Vivian",
                    language="Chinese",
                )
                wav_data = wavs[0]
                if isinstance(wav_data, torch.Tensor):
                    wav_data = wav_data.cpu().numpy()
                buf = io.BytesIO()
                sf.write(buf, wav_data, sr, format='WAV')
                audio_resp_b64 = base64.b64encode(buf.getvalue()).decode()
                duration = len(wav_data) / sr
            except Exception as e:
                log.error(f"TTS in voice_chat error: {e}")

    return {"text": text, "audio": audio_resp_b64, "duration": duration}


@app.post("/v1/voice/tts")
def voice_tts(request_data: dict):
    """Alias for /v1/tts for backward compat."""
    return tts_endpoint(request_data)


@app.post("/v1/voice/clone/register")
def register_voice_clone(request_data: dict):
    """Register a reference audio for voice cloning.

    Args:
        audio: base64-encoded audio (10-30s of clear speech)
        voice_id: unique identifier for this voice (slug, required)
        name: display name (optional, defaults to voice_id)
        ref_text: optional transcript of the audio (improves quality via ICL mode)
    """
    global _voice_clone_prompts, _voice_clone_default
    audio_b64 = request_data.get("audio", "")
    ref_text = request_data.get("ref_text")
    voice_id = request_data.get("voice_id", "").strip()
    name = request_data.get("name", "").strip() or voice_id

    if not audio_b64:
        return JSONResponse({"error": "audio field required"}, status_code=400)
    if not voice_id:
        return JSONResponse({"error": "voice_id field required"}, status_code=400)
    if not all(c.isalnum() or c in '-_' for c in voice_id):
        return JSONResponse({"error": "voice_id must be alphanumeric/dash/underscore"}, status_code=400)
    if tts_base_model is None:
        return JSONResponse({"error": "Base TTS model not loaded"}, status_code=503)

    try:
        audio_bytes = base64.b64decode(audio_b64)
        audio_np = decode_audio(audio_bytes, target_sr=24000)
        duration = len(audio_np) / 24000
        if duration < 3:
            return JSONResponse({"error": f"Audio too short ({duration:.1f}s), need at least 3s"}, status_code=400)
        if duration > 60:
            audio_np = audio_np[:60 * 24000]
            duration = 60.0
    except Exception as e:
        return JSONResponse({"error": f"Audio decode failed: {e}"}, status_code=400)

    with clone_lock:
        try:
            voice_dir = os.path.join(VOICE_CLONE_DIR, voice_id)
            os.makedirs(voice_dir, exist_ok=True)
            ref_path = os.path.join(voice_dir, "ref.wav")
            sf.write(ref_path, audio_np, 24000, format='WAV')

            meta_path = os.path.join(voice_dir, "meta.json")
            with open(meta_path, 'w') as f:
                json.dump({"name": name, "ref_text": ref_text, "duration": duration, "created_at": time.time()}, f)

            items = tts_base_model.model.create_voice_clone_prompt(
                ref_audio=(audio_np, 24000),
                ref_text=ref_text,
                x_vector_only_mode=(ref_text is None),
            )
            _voice_clone_prompts[voice_id] = items
            _voice_clone_default = voice_id
            log.info(f"Voice clone registered: {voice_id} ({duration:.1f}s, mode={'icl' if ref_text else 'xvector'})")
            return {"success": True, "voice_id": voice_id, "duration": duration, "mode": "icl" if ref_text else "xvector"}
        except Exception as e:
            log.error(f"Voice clone registration failed: {e}")
            return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/v1/tts/clone")
def tts_clone_endpoint(request_data: dict):
    """Text-to-speech using cloned voice."""
    global _voice_clone_prompts, _voice_clone_default
    text = request_data.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "text field required"}, status_code=400)
    if tts_base_model is None:
        return JSONResponse({"error": "Base TTS model not loaded"}, status_code=503)

    voice_id = request_data.get("voice_id", "") or _voice_clone_default
    if not voice_id or voice_id not in _voice_clone_prompts:
        return JSONResponse({"error": f"Voice '{voice_id}' not registered. Call /v1/voice/clone/register first"}, status_code=400)

    language = request_data.get("language", "Chinese")
    if len(text) > 500:
        text = text[:500] + "..."

    with clone_lock:
        try:
            wavs, sr = tts_base_model.generate_voice_clone(
                text=text,
                language=language,
                voice_clone_prompt=_voice_clone_prompts[voice_id],
            )
        except Exception as e:
            log.error(f"TTS clone error: {e}")
            return JSONResponse({"error": str(e)}, status_code=500)

    wav_data = wavs[0]
    if isinstance(wav_data, torch.Tensor):
        wav_data = wav_data.cpu().numpy()

    buf = io.BytesIO()
    sf.write(buf, wav_data, sr, format='WAV')
    audio_b64 = base64.b64encode(buf.getvalue()).decode()
    duration = len(wav_data) / sr

    return {"audio": audio_b64, "duration": duration, "sample_rate": sr, "voice": voice_id}


@app.get("/v1/voice/clone/status")
def clone_status():
    """Check if voice clones are registered."""
    voices = []
    for vid in _voice_clone_prompts:
        meta_path = os.path.join(VOICE_CLONE_DIR, vid, "meta.json")
        meta = {}
        if os.path.exists(meta_path):
            with open(meta_path, 'r') as f:
                meta = json.load(f)
        voices.append({
            "id": vid,
            "name": meta.get("name", vid),
            "duration": meta.get("duration"),
            "has_ref_text": meta.get("ref_text") is not None,
        })
    return {
        "registered": len(voices) > 0,
        "default": _voice_clone_default,
        "voices": voices,
    }


@app.get("/v1/voice/clone/list")
def clone_list():
    """List all registered voice clones."""
    voices = []
    for vid in _voice_clone_prompts:
        meta_path = os.path.join(VOICE_CLONE_DIR, vid, "meta.json")
        meta = {}
        if os.path.exists(meta_path):
            with open(meta_path, 'r') as f:
                meta = json.load(f)
        voices.append({
            "id": vid,
            "name": meta.get("name", vid),
            "duration": meta.get("duration"),
            "mode": "icl" if meta.get("ref_text") else "xvector",
            "created_at": meta.get("created_at"),
        })
    return {"voices": voices, "default": _voice_clone_default}


@app.delete("/v1/voice/clone/{voice_id}")
def delete_voice_clone(voice_id: str):
    """Delete a registered voice clone."""
    global _voice_clone_default
    if voice_id not in _voice_clone_prompts:
        return JSONResponse({"error": f"Voice '{voice_id}' not found"}, status_code=404)

    with clone_lock:
        del _voice_clone_prompts[voice_id]
        voice_dir = os.path.join(VOICE_CLONE_DIR, voice_id)
        import shutil
        if os.path.isdir(voice_dir):
            shutil.rmtree(voice_dir)
        if _voice_clone_default == voice_id:
            _voice_clone_default = next(iter(_voice_clone_prompts), None)
        log.info(f"Voice clone deleted: {voice_id}")

    return {"success": True, "remaining": len(_voice_clone_prompts)}


@app.post("/v1/voice/clone/reload")
def reload_voice_clones():
    """Reload all voice clones from disk. Called after register/delete on another instance."""
    global _voice_clone_prompts, _voice_clone_default
    if tts_base_model is None:
        return JSONResponse({"error": "Base model not loaded"}, status_code=503)

    with clone_lock:
        new_prompts = {}
        new_default = None
        os.makedirs(VOICE_CLONE_DIR, exist_ok=True)
        for entry in sorted(os.listdir(VOICE_CLONE_DIR)):
            voice_dir = os.path.join(VOICE_CLONE_DIR, entry)
            if not os.path.isdir(voice_dir):
                continue
            ref_path = os.path.join(voice_dir, "ref.wav")
            if not os.path.exists(ref_path):
                continue
            if entry in _voice_clone_prompts:
                new_prompts[entry] = _voice_clone_prompts[entry]
                new_default = entry
                continue
            try:
                ref_text = None
                meta_path = os.path.join(voice_dir, "meta.json")
                if os.path.exists(meta_path):
                    with open(meta_path, 'r') as f:
                        meta = json.load(f)
                        ref_text = meta.get("ref_text")
                items = tts_base_model.model.create_voice_clone_prompt(
                    ref_audio=ref_path,
                    ref_text=ref_text,
                    x_vector_only_mode=(ref_text is None),
                )
                new_prompts[entry] = items
                new_default = entry
                log.info(f"Reloaded voice clone: {entry}")
            except Exception as e:
                log.warning(f"Failed to reload voice clone '{entry}': {e}")

        _voice_clone_prompts = new_prompts
        _voice_clone_default = new_default

    return {"success": True, "loaded": len(_voice_clone_prompts)}
def rename_voice_clone(voice_id: str, request_data: dict):
    """Rename a registered voice clone (display name only)."""
    if voice_id not in _voice_clone_prompts:
        return JSONResponse({"error": f"Voice '{voice_id}' not found"}, status_code=404)
    new_name = request_data.get("name", "").strip()
    if not new_name:
        return JSONResponse({"error": "name field required"}, status_code=400)

    meta_path = os.path.join(VOICE_CLONE_DIR, voice_id, "meta.json")
    meta = {}
    if os.path.exists(meta_path):
        with open(meta_path, 'r') as f:
            meta = json.load(f)
    meta["name"] = new_name
    with open(meta_path, 'w') as f:
        json.dump(meta, f)
    log.info(f"Voice clone renamed: {voice_id} -> {new_name}")
    return {"success": True, "voice_id": voice_id, "name": new_name}


@app.get("/v1/voice/clone/{voice_id}/preview")
def preview_voice_clone(voice_id: str):
    """Return a short TTS sample of the cloned voice for preview."""
    if voice_id not in _voice_clone_prompts:
        return JSONResponse({"error": f"Voice '{voice_id}' not found"}, status_code=404)
    if tts_base_model is None:
        return JSONResponse({"error": "Base TTS model not loaded"}, status_code=503)

    with clone_lock:
        try:
            wavs, sr = tts_base_model.generate_voice_clone(
                text="你好，这是我的声音。",
                language="Chinese",
                voice_clone_prompt=_voice_clone_prompts[voice_id],
            )
        except Exception as e:
            log.error(f"Preview TTS error: {e}")
            return JSONResponse({"error": str(e)}, status_code=500)

    wav_data = wavs[0]
    if isinstance(wav_data, torch.Tensor):
        wav_data = wav_data.cpu().numpy()

    buf = io.BytesIO()
    sf.write(buf, wav_data, sr, format='WAV')
    audio_b64 = base64.b64encode(buf.getvalue()).decode()
    duration = len(wav_data) / sr
    return {"audio": audio_b64, "duration": duration, "sample_rate": sr, "voice": voice_id}


@app.get("/v1/voice/clone/{voice_id}/ref_audio")
def get_ref_audio(voice_id: str):
    """Return the original reference audio (seed) used for cloning."""
    voice_dir = os.path.join(VOICE_CLONE_DIR, voice_id)
    ref_path = os.path.join(voice_dir, "ref.wav")
    if not os.path.exists(ref_path):
        return JSONResponse({"error": f"Reference audio for '{voice_id}' not found"}, status_code=404)
    data, sr = sf.read(ref_path)
    buf = io.BytesIO()
    sf.write(buf, data, sr, format='WAV')
    audio_b64 = base64.b64encode(buf.getvalue()).decode()
    duration = len(data) / sr
    return {"audio": audio_b64, "duration": round(duration, 2), "sample_rate": sr, "voice_id": voice_id}


if __name__ == "__main__":
    import argparse, sys
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8200)
    parser.add_argument("--device", type=str, default=None)
    args = parser.parse_args()
    if args.device:
        os.environ["VOICE_DEVICE"] = args.device
        # Re-read since module-level already captured it
        sys.modules[__name__].DEVICE = args.device
    uvicorn.run(app, host="0.0.0.0", port=args.port)
