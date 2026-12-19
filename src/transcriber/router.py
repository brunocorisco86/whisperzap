"""Rotas FastAPI para o serviço de Transcrição Whisper."""

import os
import uuid
import time
import shutil
import tempfile
import logging
from typing import Optional
from fastapi import APIRouter, File, UploadFile, Query, HTTPException, status
from src.transcriber.schemas import TranscriptionBase64Request, TranscriptionResponse
from src.transcriber.service import whisper_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="", tags=["Speech to Text"])


@router.post(
    "/transcribe",
    response_model=TranscriptionResponse,
    status_code=status.HTTP_200_OK,
    summary="Transcreve arquivo de áudio para texto com Dynamic Priming",
    description="Recebe arquivo de áudio (WhatsApp .ogg/.opus, .mp3, .wav, .m4a) e processa via faster-whisper com Dynamic Prompt Priming.",
)
async def transcribe_audio_file(
    file: UploadFile = File(..., description="Arquivo de áudio para transcrição"),
    language: Optional[str] = Query(default="pt", description="Código do idioma (ex: pt, en)"),
    audio_id: Optional[str] = Query(default=None, description="Identificador único customizado do áudio"),
    speaker: Optional[str] = Query(default=None, description="Nome ou identificador do interlocutor para Dynamic Priming"),
    prompt: Optional[str] = Query(default=None, description="Contexto ou vocabulário adicional opcional"),
) -> TranscriptionResponse:
    """Endpoint para transcrição de áudio."""
    start_time = time.perf_counter()

    if not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Arquivo de áudio não fornecido ou inválido.",
        )

    MAX_FILE_SIZE = 25 * 1024 * 1024  # 25 MB
    if file.size and file.size > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Arquivo de áudio excede o limite máximo permitido de 25 MB ({round(file.size / (1024*1024), 2)} MB).",
        )

    assigned_id = audio_id or f"audio_{uuid.uuid4().hex[:10]}"
    file_extension = os.path.splitext(file.filename)[1] or ".ogg"

    # Salva o arquivo temporariamente para o CTranslate2/faster-whisper processar via libav
    with tempfile.NamedTemporaryFile(suffix=file_extension, delete=False) as tmp_file:
        tmp_path = tmp_file.name
        shutil.copyfileobj(file.file, tmp_file)

    try:
        text, detected_lang, lang_prob, duration, segments, prosody = await whisper_service.transcribe_audio(
            audio_path_or_file=tmp_path,
            language=language,
            speaker=speaker,
            custom_prompt=prompt,
        )
    except Exception as exc:
        logger.error(f"Erro ao transcrever arquivo de áudio '{file.filename}': {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Erro interno no processamento de transcrição: {str(exc)}",
        )
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    duration_ms = (time.perf_counter() - start_time) * 1000

    return TranscriptionResponse(
        audio_id=assigned_id,
        language=detected_lang,
        language_probability=lang_prob,
        duration=duration,
        text=text,
        segments=segments,
        prosody=prosody,
        processing_time_ms=round(duration_ms, 2),
    )


@router.post(
    "/transcribe/base64",
    response_model=TranscriptionResponse,
    status_code=status.HTTP_200_OK,
    summary="Transcreve áudio codificado em base64",
    description="Recebe áudio em base64 (enviado diretamente pelo WhatsApp / Evolution API) e processa via faster-whisper.",
)
async def transcribe_audio_base64(
    payload: TranscriptionBase64Request,
) -> TranscriptionResponse:
    """Endpoint para transcrição de áudio a partir de payload JSON base64."""
    import base64

    start_time = time.perf_counter()
    assigned_id = payload.audio_id or f"audio_{uuid.uuid4().hex[:10]}"

    raw_base64 = (payload.base64 or "").strip()
    if not raw_base64 or len(raw_base64) < 32:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payload base64 vazio ou inválido. Verifique se o áudio foi extraído corretamente da Evolution API.",
        )

    if "," in raw_base64:
        raw_base64 = raw_base64.split(",", 1)[1]

    try:
        audio_bytes = base64.b64decode(raw_base64)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"String base64 inválida: {str(exc)}",
        )

    if not audio_bytes or len(audio_bytes) < 32:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Arquivo de áudio decodificado é vazio ou corrompido.",
        )

    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp_file:
        tmp_path = tmp_file.name
        tmp_file.write(audio_bytes)

    try:
        text, detected_lang, lang_prob, duration, segments, prosody = await whisper_service.transcribe_audio(
            audio_path_or_file=tmp_path,
            language=payload.language,
            speaker=payload.speaker,
            custom_prompt=payload.prompt,
        )
    except Exception as exc:
        logger.error(f"Erro ao transcrever áudio base64: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Erro interno no processamento de transcrição: {str(exc)}",
        )
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    duration_ms = (time.perf_counter() - start_time) * 1000

    return TranscriptionResponse(
        audio_id=assigned_id,
        language=detected_lang,
        language_probability=lang_prob,
        duration=duration,
        text=text,
        segments=segments,
        prosody=prosody,
        processing_time_ms=round(duration_ms, 2),
    )


@router.post(
    "/api/v1/transcribe/upload-gemini",
    status_code=status.HTTP_200_OK,
    summary="Transcreve áudio enviado manualmente via Google AI Studio (Gemini Free Tier)",
)
async def upload_audio_gemini(
    file: UploadFile = File(..., description="Arquivo de áudio (.ogg, .opus, .mp3, .wav, .m4a, .webm, .mp4)"),
):
    """Recebe áudio em memória (zero disco), respeita o limite diário Free Tier e transcreve via Gemini STT."""
    import base64
    from src.config import settings
    from src.ai_gateway.gemini_usage import gemini_usage_tracker
    from src.ai_gateway.providers.gemini import GeminiProvider
    from src.dictionary.service import dictionary_service

    if not file.filename:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Arquivo de áudio não fornecido.")

    if not settings.GEMINI_API_KEY or str(settings.GEMINI_API_KEY).startswith("sua_chave"):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="GEMINI_API_KEY não configurada.")

    if not gemini_usage_tracker.is_within_budget():
        gemini_usage_tracker.record_skipped_audio(reason="budget")
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Limite diário (Free Tier) ou mensal atingido.",
        )

    raw_bytes = await file.read()
    max_bytes = 15 * 1024 * 1024  # 15 MB
    if not raw_bytes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Arquivo de áudio vazio.")
    if len(raw_bytes) > max_bytes:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Arquivo excede 15 MB.")

    ext = os.path.splitext(file.filename)[1].lower()
    mime_map = {
        ".ogg": "audio/ogg",
        ".opus": "audio/ogg",
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".m4a": "audio/mp4",
        ".mp4": "audio/mp4",
        ".webm": "audio/webm",
        ".aac": "audio/aac",
        ".flac": "audio/flac",
    }
    mime_type = (file.content_type or "").split(";")[0].strip().lower()
    if not mime_type.startswith("audio/"):
        mime_type = mime_map.get(ext, "audio/ogg")

    vocab_hint = None
    try:
        vocab_hint = ", ".join(t.term for t in dictionary_service.list_terms()[:20] if t.term)
    except Exception:
        pass

    b64 = base64.b64encode(raw_bytes).decode("ascii")
    gemini_model = getattr(settings, "GEMINI_AUDIO_MODEL", "auto")
    provider = GeminiProvider(api_key=settings.GEMINI_API_KEY, model_name=gemini_model)

    t0 = time.perf_counter()
    try:
        raw_text = await provider.transcribe_audio_base64(
            data_base64=b64,
            mime_type=mime_type,
            vocabulary_hint=vocab_hint,
            model_name=gemini_model,
        )
    except Exception as exc:
        logger.error(f"Erro ao transcrever upload manual via Gemini: {exc}")
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Falha no Gemini STT: {exc}")

    latency_s = round(time.perf_counter() - t0, 2)
    revised_text = dictionary_service.apply_lexical_corrections((raw_text or "").strip())
    model_used = getattr(provider, "last_transcribed_model", gemini_model)

    return {
        "filename": file.filename,
        "mime_type": mime_type,
        "bytes": len(raw_bytes),
        "model_used": model_used,
        "latency_s": latency_s,
        "raw_text": raw_text,
        "text": revised_text,
    }

