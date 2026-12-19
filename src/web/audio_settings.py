"""Configurações administrativas dinâmicas de transcrição e quota Gemini (Free Tier).

Persiste na tabela `admin_settings` do PostgreSQL para permitir ajuste em tempo real
via painel `/mnemosine/` sem reiniciar o container nem editar `.env`.
"""

import logging
import re
from typing import Any, Dict, Optional
from sqlalchemy.orm import Session

from src.config import settings
from src.memory.models import AdminSettingRecord

logger = logging.getLogger(__name__)

_KEYS = {
    "min_seconds": "gemini_audio_min_seconds",
    "max_seconds": "gemini_audio_max_seconds",
    "min_bytes": "gemini_audio_min_bytes",
    "free_tier_only": "gemini_free_tier_only",
    "max_rpd": "gemini_free_tier_max_rpd",
    "reply_on_whatsapp": "gemini_reply_on_whatsapp",
}


def _to_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "sim", "on")


def get_audio_settings(db: Optional[Session] = None) -> Dict[str, Any]:
    """Lê configurações dinâmicas do PostgreSQL com fallback seguro para `settings`."""
    defaults: Dict[str, Any] = {
        "min_seconds": int(getattr(settings, "GEMINI_AUDIO_MIN_SECONDS", 5) or 5),
        "max_seconds": int(getattr(settings, "GEMINI_AUDIO_MAX_SECONDS", 600) or 600),
        "min_bytes": int(getattr(settings, "GEMINI_AUDIO_MIN_BYTES", 8192) or 8192),
        "free_tier_only": bool(getattr(settings, "GEMINI_FREE_TIER_ONLY", True)),
        "max_rpd": int(getattr(settings, "GEMINI_FREE_TIER_MAX_RPD", 100) or 100),
        "reply_on_whatsapp": True,
    }

    owns_db = False
    try:
        if db is None:
            from src.memory.database import SessionLocal
            db = SessionLocal()
            owns_db = True

        rows = (
            db.query(AdminSettingRecord)
            .filter(AdminSettingRecord.key.in_(list(_KEYS.values())))
            .all()
        )
        raw = {r.key: r.value for r in rows}

        if _KEYS["min_seconds"] in raw:
            defaults["min_seconds"] = max(0, min(120, int(raw[_KEYS["min_seconds"]])))
        if _KEYS["max_seconds"] in raw:
            defaults["max_seconds"] = max(30, min(3600, int(raw[_KEYS["max_seconds"]])))
        if _KEYS["min_bytes"] in raw:
            defaults["min_bytes"] = max(0, int(raw[_KEYS["min_bytes"]]))
        if _KEYS["free_tier_only"] in raw:
            defaults["free_tier_only"] = _to_bool(raw[_KEYS["free_tier_only"]], defaults["free_tier_only"])
        if _KEYS["max_rpd"] in raw:
            defaults["max_rpd"] = max(1, min(1000, int(raw[_KEYS["max_rpd"]])))
        if _KEYS["reply_on_whatsapp"] in raw:
            defaults["reply_on_whatsapp"] = _to_bool(raw[_KEYS["reply_on_whatsapp"]], defaults["reply_on_whatsapp"])
    except Exception as exc:
        logger.debug(f"Usando defaults de audio_settings (DB indisponível ou erro): {exc}")
    finally:
        if owns_db and db is not None:
            db.close()

    return defaults


def save_audio_settings(updates: Dict[str, Any], db: Session) -> Dict[str, Any]:
    """Atualiza e persiste configurações dinâmicas na tabela `admin_settings`."""
    for field, db_key in _KEYS.items():
        if field not in updates or updates[field] is None:
            continue
        val = updates[field]
        if isinstance(val, bool):
            val_str = "true" if val else "false"
        else:
            val_str = str(val)

        rec = db.query(AdminSettingRecord).filter(AdminSettingRecord.key == db_key).first()
        if not rec:
            rec = AdminSettingRecord(key=db_key, value=val_str)
            db.add(rec)
        else:
            rec.value = val_str
    db.commit()
    return get_audio_settings(db=db)


def is_trivial_transcription(text: str) -> bool:
    """Filtro resiliente anti-trivialidade pós-STT (zero tokens).

    Ignora saudações e respostas curtas como 'bom dia', 'oi bruno', 'tudo bem?',
    'ok obrigado', mesmo com pontuação, emojis ou nome do proprietário.
    """
    from src.ai_gateway.bypass import normalize_text, should_bypass_ai

    raw = (text or "").strip()
    if not raw:
        return True
    bypass_flag, _ = should_bypass_ai(raw)
    if bypass_flag:
        return True

    norm = normalize_text(raw)
    # Remove pontuação e espaços extras
    norm = re.sub(r"[^\w\s]", " ", norm)
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm:
        return True

    # Remove vocativo do proprietário e fórmulas de saudação/cortesia puras
    owner_name = normalize_text(getattr(settings, "USER_NAME", "bruno") or "bruno")
    cleaned = norm
    if owner_name:
        cleaned = re.sub(rf"\b{re.escape(owner_name)}\b", " ", cleaned)
    greeting_patterns = (
        r"\bbom dia\b", r"\bboa tarde\b", r"\bboa noite\b",
        r"\btudo bem\b", r"\btudo bom\b", r"\btudo certo\b",
        r"\bcomo vai\b", r"\bcomo voce esta\b", r"\bcomo ta\b",
        r"\boi\b", r"\bola\b", r"\bopa\b", r"\bfala\b",
        r"\bok\b", r"\bbeleza\b", r"\bblz\b", r"\bvaleu\b",
        r"\bobrigado\b", r"\bobrigada\b", r"\bta bom\b",
        r"\bcerto\b", r"\bcombinado\b", r"\bjoia\b", r"\bshow\b",
    )
    for pat in greeting_patterns:
        cleaned = re.sub(pat, " ", cleaned)
    norm_no_owner = re.sub(r"\s+", " ", cleaned).strip()

    if not norm_no_owner or len(norm_no_owner) < 12 or len(norm_no_owner.split()) <= 2:
        # Só descarta se não tiver números/horários/valores que indiquem compromisso
        if not re.search(r"\d", norm):
            return True

    bypass_no_owner, _ = should_bypass_ai(norm_no_owner)
    if bypass_no_owner:
        return True

    return False
