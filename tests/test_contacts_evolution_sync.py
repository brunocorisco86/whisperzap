"""Testes unitários para conciliação de contatos com a Evolution API (findContacts + findChats)."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from src.contacts.models import ContactRecord
from src.contacts.service import ContactService


@pytest.mark.asyncio
async def test_sync_with_evolution_reconciles_chats_and_no_chat_contacts():
    svc = ContactService()

    # 1. Contato curado com 9º dígito diferente do Evolution (tem chat)
    c_chat = ContactRecord(
        id="c1",
        phone_number="5544999991111",
        name="João Curado",
        role="COLLEAGUE",
        is_favorite=False,
        can_generate_tasks=False,
        transcribe_audio=False,
    )
    # 2. Contato sem conversa, presente apenas em findContacts
    c_no_chat = ContactRecord(
        id="c2",
        phone_number="5544988882222",
        name="Desconhecido",
        role="UNKNOWN",
        is_favorite=False,
        can_generate_tasks=False,
        transcribe_audio=False,
    )
    # 3. Contato sem WhatsApp / fixo (nunca deve ser removido)
    c_fixo = ContactRecord(
        id="c3",
        phone_number="554433334444",
        name="Escritório Fixo",
        role="UNKNOWN",
        is_favorite=False,
        can_generate_tasks=False,
        transcribe_audio=False,
    )

    added_records = []
    fake_db = MagicMock()
    fake_db.query.return_value.all.return_value = [c_chat, c_no_chat, c_fixo]
    fake_db.add.side_effect = lambda obj: added_records.append(obj)

    evo_contacts = [
        {"remoteJid": "5544988882222@s.whatsapp.net", "pushName": "Maria Silva", "profilePicUrl": "https://img/maria.jpg", "isGroup": False},
        {"remoteJid": "120363000000@g.us", "pushName": "Grupo Ignorado", "isGroup": True},
        {"remoteJid": "5544977773333@s.whatsapp.net", "pushName": "Novo Contato", "profilePicUrl": None, "isGroup": False},
    ]
    evo_chats = [
        {
            "remoteJid": "554499991111@s.whatsapp.net",
            "pushName": "Joao WhatsApp",
            "profilePicUrl": "https://img/joao.jpg",
            "updatedAt": "2026-12-19T12:00:00Z",
        },
    ]

    async def fake_post(url, json=None, headers=None):
        resp = MagicMock()
        resp.status_code = 200
        if "findContacts" in url:
            resp.json.return_value = evo_contacts
        elif "findChats" in url:
            resp.json.return_value = evo_chats
        else:
            resp.json.return_value = []
        return resp

    mock_client = AsyncMock()
    mock_client.post.side_effect = fake_post
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False

    with patch("httpx.AsyncClient", return_value=mock_client), patch(
        "src.contacts.service.invalidate_contacts_cache"
    ):
        stats = await svc.sync_with_evolution(
            import_missing=True,
            check_whatsapp_numbers=False,
            db=fake_db,
        )

    assert stats["status"] == "success"
    assert stats["matched_chats"] == 1
    assert stats["matched_contacts"] == 1
    assert stats["imported"] == 1
    assert stats["without_conversation"] == 2  # c_no_chat + c_fixo

    # Nome curado preservado + avatar/timestamp atualizados
    assert c_chat.name == "João Curado"
    assert c_chat.avatar_url == "https://img/joao.jpg"
    assert c_chat.last_interaction_at == datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    assert c_chat.transcribe_audio is False

    # Contato sem conversa mas presente em findContacts atualizado
    assert c_no_chat.name == "Maria Silva"
    assert c_no_chat.avatar_url == "https://img/maria.jpg"
    assert c_no_chat.transcribe_audio is False

    # Contato fixo nunca removido
    fake_db.delete.assert_not_called()

    # Novo contato importado entra com transcribe_audio=False (allowlist estrita)
    assert len(added_records) == 1
    assert added_records[0].phone_number == "5544977773333"
    assert added_records[0].transcribe_audio is False


def test_sync_evolution_route_registered():
    from src.main import app

    assert "/api/v1/contacts/sync-evolution" in app.openapi()["paths"]
