"""Testes unitários para transcrição via Google AI Studio (Gemini) e controle de orçamento mensal."""

from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from src.ai_gateway.gemini_usage import GeminiUsageTracker
from src.ai_gateway.providers.gemini import GeminiProvider


def test_gemini_usage_tracker_budget_and_skip(tmp_path, monkeypatch):
    storage = tmp_path / "gemini_usage.json"
    tracker = GeminiUsageTracker(path=str(storage))

    monkeypatch.setattr("src.ai_gateway.gemini_usage.settings.GEMINI_MONTHLY_BUDGET_USD", 100.0)
    monkeypatch.setattr("src.ai_gateway.gemini_usage.settings.GEMINI_AUDIO_INPUT_COST_PER_1M", 0.30)
    monkeypatch.setattr("src.ai_gateway.gemini_usage.settings.GEMINI_OUTPUT_COST_PER_1M", 0.40)

    tracker.record_usage(
        model="gemini-2.5-flash-lite",
        usage_metadata={"promptTokenCount": 1_000_000, "candidatesTokenCount": 500_000, "totalTokenCount": 1_500_000},
        is_audio=True,
    )
    tracker.record_skipped_audio(reason="filter")
    tracker.record_skipped_audio(reason="budget")

    report = tracker.get_monthly_report()
    assert report["requests"] == 1
    assert report["audios_transcribed"] == 1
    assert report["audios_skipped_filter"] == 1
    assert report["audios_blocked_budget"] == 1
    assert report["estimated_cost_usd"] == pytest.approx(0.50, abs=1e-4)
    assert report["estimated_remaining_usd"] == pytest.approx(99.50, abs=1e-4)
    assert report["budget_used_percent"] == pytest.approx(0.50, abs=1e-2)
    assert report["within_budget"] is True
    assert tracker.is_within_budget() is True
    assert "ai_studio_usage" in report["official_dashboards"]


def test_gemini_usage_tracker_budget_exceeded(tmp_path, monkeypatch):
    storage = tmp_path / "gemini_usage.json"
    tracker = GeminiUsageTracker(path=str(storage))

    monkeypatch.setattr("src.ai_gateway.gemini_usage.settings.GEMINI_MONTHLY_BUDGET_USD", 0.10)
    monkeypatch.setattr("src.ai_gateway.gemini_usage.settings.GEMINI_AUDIO_INPUT_COST_PER_1M", 1.00)
    monkeypatch.setattr("src.ai_gateway.gemini_usage.settings.GEMINI_OUTPUT_COST_PER_1M", 1.00)

    tracker.record_usage(
        model="gemini-2.5-flash-lite",
        usage_metadata={"promptTokenCount": 200_000, "candidatesTokenCount": 0},
        is_audio=True,
    )

    report = tracker.get_monthly_report()
    assert report["within_budget"] is False
    assert report["estimated_remaining_usd"] == 0.0
    assert tracker.is_within_budget() is False


@pytest.mark.asyncio
async def test_gemini_transcribe_audio_base64_records_usage(tmp_path, monkeypatch):
    storage = tmp_path / "gemini_usage.json"
    tracker = GeminiUsageTracker(path=str(storage))
    monkeypatch.setattr("src.ai_gateway.gemini_usage.gemini_usage_tracker", tracker)

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "candidates": [
            {"content": {"parts": [{"text": "Reunião amanhã às 10h sobre o lote 4"}]}}
        ],
        "usageMetadata": {
            "promptTokenCount": 500,
            "candidatesTokenCount": 12,
            "totalTokenCount": 512,
        },
    }

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_response
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False

    provider = GeminiProvider(api_key="test-key-123456", model_name="gemini-2.5-flash-lite")
    with patch("src.ai_gateway.providers.gemini.httpx.AsyncClient", return_value=mock_client):
        text = await provider.transcribe_audio_base64(
            data_base64="T2dnUw==",
            mime_type="audio/ogg",
            vocabulary_hint="C.Vale, Agrocenter",
        )

    assert "Reunião amanhã" in text
    report = tracker.get_monthly_report()
    assert report["audios_transcribed"] == 1
    assert report["total_tokens"] == 512


def test_audit_gemini_quota_route_registered():
    from src.main import app

    assert "/api/v1/audit/gemini-quota" in app.openapi()["paths"]


def test_rank_audio_transcription_models_prefers_transcribe_and_lite():
    from src.ai_gateway.model_registry import ModelRegistry

    available = [
        "models/gemini-4-helium",
        "models/gemini-4-hydrogen",
        "models/gemini-3.8-flash",
        "models/gemini-3.8-flash-tts",
        "models/gemini-3.5-flash-lite",
        "models/gemini-3.1-flash-lite",
        "models/gemini-2.5-flash-lite",
        "models/gemini-3.5-transcribe",
        "models/gemini-transcribe-1",
        "models/gemini-flash-lite-latest",
        "models/gemini-flash-latest",
        "models/gemini-3.1-flash-image",
        "models/lyria-4",
    ]

    ranked = ModelRegistry.rank_audio_transcription_models(available)
    assert ranked == [
        "gemini-3.5-transcribe",
        "gemini-transcribe-1",
        "gemini-flash-lite-latest",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-2.5-flash-lite",
        "gemini-flash-latest",
    ]


@pytest.mark.asyncio
async def test_gemini_transcribe_auto_mode_uses_fallback_on_failure():
    from src.ai_gateway.model_registry import model_registry

    provider = GeminiProvider(api_key="test-key-123456", model_name="auto")
    called_models = []

    async def fake_inline(**kwargs):
        called_models.append(kwargs["model_name"])
        if kwargs["model_name"] == "gemini-3.5-transcribe":
            raise RuntimeError("503 overloaded")
        return "Transcrição via fallback"

    with patch.object(
        model_registry,
        "resolve_audio_transcription_candidates",
        new=AsyncMock(return_value=["gemini-3.5-transcribe", "gemini-transcribe-1", "gemini-flash-lite-latest"]),
    ), patch.object(provider, "generate_from_inline_data", side_effect=fake_inline):
        text = await provider.transcribe_audio_base64(data_base64="T2dnUw==", mime_type="audio/ogg")

    assert text == "Transcrição via fallback"
    assert called_models == ["gemini-3.5-transcribe", "gemini-transcribe-1"]
    assert provider.last_transcribed_model == "gemini-transcribe-1"


def test_whatsapp_extract_audio_seconds():
    from src.whatsapp.service import whatsapp_service

    payload = {
        "event": "messages.upsert",
        "data": {
            "key": {
                "id": "KEY123",
                "remoteJid": "184679315570719@lid",
                "remoteJidAlt": "5544999214934@s.whatsapp.net",
                "fromMe": False,
            },
            "pushName": "Débora Patel Conter",
            "messageType": "audioMessage",
            "message": {"audioMessage": {"seconds": 12, "mimetype": "audio/ogg; codecs=opus"}},
        },
    }
    info = whatsapp_service.extract_message_info(payload)
    assert info["has_audio"] is True
    assert info["audio_seconds"] == 12
    assert info["remote_jid"] == "5544999214934@s.whatsapp.net"
    assert info["phone_number"] == "5544999214934"


@pytest.mark.asyncio
async def test_whatsapp_skips_short_audio_before_download(monkeypatch):
    from src.whatsapp.service import whatsapp_service

    download_mock = AsyncMock(return_value="should_not_be_called")
    monkeypatch.setattr(whatsapp_service, "get_media_base64", download_mock)
    monkeypatch.setattr(whatsapp_service, "is_key_duplicate_or_processing", lambda *a, **kw: False)

    payload = {
        "event": "messages.upsert",
        "data": {
            "key": {"id": "SHORT_AUDIO_1", "remoteJid": "554499999999@s.whatsapp.net", "fromMe": False},
            "pushName": "Contato Familia",
            "messageType": "audioMessage",
            "message": {"audioMessage": {"seconds": 4}},
        },
    }

    fake_contact = MagicMock()
    fake_contact.transcribe_audio = True
    fake_contact.is_favorite = True
    fake_contact.is_family = True
    fake_db = MagicMock()
    fake_db.query.return_value.filter.return_value.first.return_value = None

    with patch("src.whatsapp.service.contact_service.ensure_contact_exists", return_value=fake_contact), patch(
        "src.web.audio_settings.get_audio_settings",
        return_value={"min_seconds": 5, "max_seconds": 600, "min_bytes": 8192, "free_tier_only": True, "max_rpd": 100, "reply_on_whatsapp": True},
    ):
        result = await whatsapp_service.process_webhook_event(payload, db=fake_db)

    assert result["status"] == "ignored"
    assert result["reason"] == "audio_too_short"
    download_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_whatsapp_skips_unlisted_contact_audio(monkeypatch):
    from src.whatsapp.service import whatsapp_service

    download_mock = AsyncMock(return_value="should_not_be_called")
    monkeypatch.setattr(whatsapp_service, "get_media_base64", download_mock)
    monkeypatch.setattr(whatsapp_service, "is_key_duplicate_or_processing", lambda *a, **kw: False)

    payload = {
        "event": "messages.upsert",
        "data": {
            "key": {"id": "UNLISTED_AUDIO_1", "remoteJid": "554488888888@s.whatsapp.net", "fromMe": False},
            "pushName": "Desconhecido",
            "messageType": "audioMessage",
            "message": {"audioMessage": {"seconds": 30}},
        },
    }

    fake_contact = MagicMock()
    fake_contact.transcribe_audio = False
    fake_db = MagicMock()
    fake_db.query.return_value.filter.return_value.first.return_value = None

    with patch("src.whatsapp.service.contact_service.ensure_contact_exists", return_value=fake_contact):
        result = await whatsapp_service.process_webhook_event(payload, db=fake_db)

    assert result["status"] == "ignored"
    assert result["reason"] == "contact_audio_disabled"
    download_mock.assert_not_awaited()


def test_is_trivial_transcription_resilient():
    from src.web.audio_settings import is_trivial_transcription

    assert is_trivial_transcription("bom dia") is True
    assert is_trivial_transcription("Oi Bruno!") is True
    assert is_trivial_transcription("Bom dia, Bruno, tudo bem?") is True
    assert is_trivial_transcription("ok, obrigado") is True
    assert is_trivial_transcription("Amanhã às 10h preciso conferir o lote 4") is False


@pytest.mark.asyncio
async def test_send_transcription_reply_allowlist_and_header():
    from src.whatsapp.service import whatsapp_service

    # Bloqueia se não estiver na allowlist
    blocked = await whatsapp_service.send_transcription_reply(
        remote_jid="554499999999@s.whatsapp.net",
        text="Mensagem importante",
        contact_allowed=False,
    )
    assert blocked is False

    # Envia com cabeçalho exato se estiver autorizado
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"key": {"id": "BOT_KEY_1"}}
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False

    with patch("src.whatsapp.service.httpx.AsyncClient", return_value=mock_client):
        sent = await whatsapp_service.send_transcription_reply(
            remote_jid="554499999999@s.whatsapp.net",
            text="Reunião confirmada às 15h.",
            contact_allowed=True,
        )

    assert sent is True
    sent_payload = mock_client.post.call_args.kwargs["json"]
    assert sent_payload["number"] == "554499999999"
    assert sent_payload["text"] == "🤖 _Transcrição_\n\nReunião confirmada às 15h."


def test_new_admin_and_contact_routes_registered():
    from src.main import app

    paths = app.openapi()["paths"]
    assert "/api/v1/audit/audio-settings" in paths
    assert "/api/v1/contacts/{contact_id}/toggle-transcribe" in paths
