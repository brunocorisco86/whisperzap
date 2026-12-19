"""Serviço Nativo de Integração e Webhooks do WhatsApp / Evolution API.

Permite que o Hermes Voice Memory processe diretamente eventos da Evolution API
(áudios, transcrições, revisões contextuais, comandos '?' do Hermes Agent,
captura inteligente de notas e tarefas pessoais e persistência no Grafo)
eliminando a necessidade de intermediários como o n8n no Monólito.
"""

import os
import re
import uuid
import time
import base64
import logging
import tempfile
import asyncio
from datetime import datetime, timezone, timedelta
from threading import Lock
from typing import Any, Dict, Optional, Tuple
import httpx
from sqlalchemy.orm import Session

from src.config import settings
from src.transcriber.service import whisper_service
from src.memory.models import MessageRecord
from src.memory.database import SessionLocal
from src.contacts.service import contact_service
from src.notifications import ntfy_service

MAX_ATTACHMENT_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB

logger = logging.getLogger(__name__)

# Padrões triviais / saudações para bypass de IA em textos curtos
TRIVIAL_GREETINGS = {
    "bom dia", "boa tarde", "boa noite", "oi", "ola", "olá",
    "ok", "beleza", "valeu", "obrigado", "obrigada", "sim", "não", "nao", "tchau", "opa", "blz"
}


def sanitize_phone_number(jid_or_number: str) -> str:
    """Extrai apenas os dígitos do número de telefone WhatsApp."""
    if not jid_or_number:
        return ""
    clean = jid_or_number.split("@")[0].split(":")[0]
    return re.sub(r"\D", "", clean)


def format_terpsicore_task_verbose(task: Any) -> str:
    """Gera representação detalhada e verbosa de uma tarefa com todos os atributos estratégicos de Terpsícore."""
    prio = (task.priority or "MEDIUM").upper()
    prio_map = {
        "URGENT": "🔴 *[URGENTE]*",
        "HIGH": "🟠 *[ALTA]*",
        "MEDIUM": "🔵 *[MÉDIA]*",
        "LOW": "⚪ *[BAIXA]*",
    }
    prio_label = prio_map.get(prio, f"📌 *[{prio}]*")

    lines = [f"• {prio_label} *{task.title}*"]

    # Marcadores estratégicos
    badges = []
    if getattr(task, "is_favorite", False):
        badges.append("⭐ *Favorito*")
    if getattr(task, "is_epic", False):
        badges.append("🏛️ *Objetivo Épico*")
    if getattr(task, "is_idea", False):
        badges.append("💡 *Ideia/Semente*")

    if badges:
        lines.append(f"  └ {' │ '.join(badges)}")

    # Segregação Baú (Vault) vs Fluxo Ativo Imediato
    details = []
    if getattr(task, "in_vault", False):
        vault_reason_str = f" ({task.vault_reason})" if getattr(task, "vault_reason", None) else ""
        details.append(f"🗝️ *No Baú (Vault)*{vault_reason_str}")
    else:
        details.append("⚡ *Fluxo Imediato*")

    if task.due_date:
        details.append(f"📅 Prazo: {task.due_date}")

    if task.assignee:
        details.append(f"👤 Resp: {task.assignee}")

    if getattr(task, "procrastination_factor", None):
        details.append(f"⏱️ Radar: {task.procrastination_factor}")

    if details:
        lines.append(f"  └ {' • '.join(details)}")

    return "\n".join(lines)


def format_viable_models_report(check_result: Dict[str, Any]) -> str:
    """Formata relatório de viabilidade de modelos de IA com visual intuitivo para WhatsApp."""
    brasilia_tz = timezone(timedelta(hours=-3))
    now_str = datetime.now(brasilia_tz).strftime("%d/%m/%Y às %H:%M:%S")

    lines = [
        "🤖 *Diagnóstico de Modelos de IA (Hermes)*",
        f"🕒 *Verificação:* {now_str} (Horário de Brasília)",
        "",
        "📊 *Status dos Modelos Verificados:*",
    ]

    checks = check_result.get("model_checks", [])
    for c in checks:
        m_name = c.get("model", "unknown")
        is_viable = c.get("viable", False)
        lat = c.get("latency_ms", 0)
        status_tag = c.get("status", "UNKNOWN")
        tier = c.get("tier", "")
        tier_badge = f" [{tier}]" if tier else ""

        if is_viable:
            icon = "🟢"
            desc = f"Viável ({lat}ms)"
        elif status_tag == "OVERLOADED":
            icon = "🟡"
            desc = f"Sobrecarga / 503 ({lat}ms)"
        elif status_tag == "TIMEOUT":
            icon = "⏱️"
            desc = "Timeout (>5s)"
        else:
            icon = "🔴"
            desc = f"Indisponível ({c.get('error', status_tag)})"

        lines.append(f"{icon} *{m_name}*{tier_badge}: {desc}")

    lines.append("")
    lines.append("⚙️ *Modelos Ativos no Sistema:*")
    actives = check_result.get("active_models", {})
    for task, mod in actives.items():
        lines.append(f"• *{task}:* `{mod}`")

    remediated = check_result.get("auto_remediated", False)
    if remediated:
        details = check_result.get("remediation_details", {})
        lines.append("")
        lines.append("⚡ *Auto-Recuperação Acionada:*")
        for t, change in details.items():
            lines.append(f"• {t}: {change}")
    else:
        lines.append("")
        lines.append("🛡️ *Resiliência:* Cascata de Fallback Automático Ativa")

    return "\n".join(lines)


class WhatsAppService:
    """Motor central de comunicação e processamento de eventos do WhatsApp via Evolution API."""

    def __init__(self):
        self.api_url = settings.EVOLUTION_API_URL.rstrip("/")
        self.api_key = settings.EVOLUTION_API_KEY
        self.instance = settings.EVOLUTION_INSTANCE
        self._processed_keys: Dict[str, float] = {}
        self._sent_bot_keys: Dict[str, float] = {}
        self._keys_lock = Lock()

    def format_viable_models_report(self, check_result: Dict[str, Any]) -> str:
        """Formata relatório de viabilidade de modelos de IA com visual intuitivo para WhatsApp."""
        return format_viable_models_report(check_result)

    def _clean_old_keys(self, ttl_seconds: float = 3600.0) -> None:
        """Remove identificadores de mensagens mais antigos que o TTL."""
        now = time.time()
        with self._keys_lock:
            expired = [k for k, ts in self._processed_keys.items() if now - ts > ttl_seconds]
            for k in expired:
                del self._processed_keys[k]
            expired_bot = [k for k, ts in self._sent_bot_keys.items() if now - ts > ttl_seconds]
            for k in expired_bot:
                del self._sent_bot_keys[k]

    def is_bot_echo(self, info: Dict[str, Any]) -> bool:
        """Determina de forma estrita se a mensagem é um eco gerado pelo próprio bot."""
        key_id = info.get("key_id")
        if key_id:
            with self._keys_lock:
                if key_id in self._sent_bot_keys:
                    return True

        if not info.get("from_me"):
            return False

        raw_text = str(info.get("text") or "").strip()
        if not raw_text:
            return False

        BOT_PREFIXES = ("🎙️", "📋", "🤖", "💡", "⚖️", "📝", "🌙", "📊", "✅", "Salve,")
        if any(raw_text.startswith(p) for p in BOT_PREFIXES):
            return True

        BOT_SIGNATURES = (
            "📋 *Tarefas Sinalizadas no Radar",
            "Tarefas Identificadas no Documento:",
            "📅 *RESUMO DIÁRIO",
            "📊 *RELATÓRIO SEMANAL",
            "📝 *Do que se trata:*",
            "Recebi sua pergunta:",
            "Pelo que consta no grafo de conhecimento",
            "Radar (Terpsícore)",
            "Hermes Agent",
            "Fluxo Imediato",
        )
        if any(sig in raw_text for sig in BOT_SIGNATURES):
            return True

        return False

    def is_key_duplicate_or_processing(self, key_id: str, db: Optional[Session] = None) -> bool:
        """Verifica de forma atômica se uma mensagem/áudio com o mesmo key_id já foi processado ou está em processamento."""
        if not key_id or key_id.startswith("msg_"):
            return False

        self._clean_old_keys()

        # 1. Checagem rápida no cache em memória do processo
        with self._keys_lock:
            if key_id in self._processed_keys:
                return True

        # 2. Persistência e lock atômico no banco de dados (distribuído entre workers/containers)
        if db is not None:
            try:
                from src.memory.models import WebhookKeyRecord, MessageRecord
                # Verifica se já existe em WebhookKeyRecord
                exists_key = db.query(WebhookKeyRecord.key_id).filter(WebhookKeyRecord.key_id == key_id).first()
                if exists_key:
                    with self._keys_lock:
                        self._processed_keys[key_id] = time.time()
                    return True

                # Tenta inserir atomicamente o lock
                lock_rec = WebhookKeyRecord(key_id=key_id, status="PROCESSING")
                db.add(lock_rec)
                db.commit()

                with self._keys_lock:
                    self._processed_keys[key_id] = time.time()
                return False
            except Exception as exc:
                db.rollback()
                logger.debug(f"Chave duplicada ou erro de concorrência detectado no banco ({key_id}): {exc}")
                with self._keys_lock:
                    self._processed_keys[key_id] = time.time()
                return True

        # Fallback apenas em memória caso não haja DB
        with self._keys_lock:
            self._processed_keys[key_id] = time.time()
        return False

    def _is_owner_number(self, phone: str) -> bool:
        """Verifica se o número de telefone pertence estritamente ao proprietário do sistema."""
        owner = sanitize_phone_number(settings.USER_PHONE_NUMBER)
        clean = sanitize_phone_number(phone)
        if not clean or not owner:
            return False
        return clean == owner or clean.endswith(owner[-8:]) or owner.endswith(clean[-8:])

    async def send_text_message(self, number: str, text: str) -> bool:
        """Envia mensagem de texto para o WhatsApp, com trava MANDATÓRIA E INEGOCIÁVEL de envio EXCLUSIVO ao proprietário."""
        if not text or not text.strip():
            return False

        owner_number = sanitize_phone_number(settings.USER_PHONE_NUMBER)
        target_number = sanitize_phone_number(number)

        # 🛡️ TRAVA ABSOLUTA DE PRIVACIDADE: Nunca enviar para contatos de terceiros
        if not self._is_owner_number(target_number):
            logger.error(
                f"🚨 [BLOQUEIO TOTAL DE SEGURANÇA] Tentativa de envio para terceiro ({target_number}) CANCELADA IMEDIATAMENTE. "
                f"Nenhuma mensagem foi disparada."
            )
            return False

        clean_number = owner_number
        if not clean_number:
            logger.error("Número do proprietário não configurado para envio de WhatsApp.")
            return False

        headers = {
            "apikey": self.api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "number": clean_number,
            "text": text.strip(),
        }

        target_url = f"{self.api_url}/message/sendText/{self.instance}"

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(target_url, json=payload, headers=headers)
                if resp.status_code in (200, 201):
                    logger.info(f"✅ Mensagem enviada com sucesso para o proprietário ({clean_number}).")
                    try:
                        resp_json = resp.json()
                        sent_key_id = resp_json.get("key", {}).get("id")
                        if sent_key_id:
                            with self._keys_lock:
                                self._sent_bot_keys[sent_key_id] = time.time()
                    except Exception:
                        pass
                    return True
                logger.error(f"Erro ao enviar mensagem WhatsApp ({resp.status_code}): {resp.text}")
                # Auto-reconexão reativa: se o socket fechou ou a instância caiu (400 Bad Request, 428, 5xx)
                if resp.status_code in (400, 428, 500, 502, 503):
                    logger.warning("⚠️ [Auto-Cura WhatsApp] Falha crítica de envio detectada. Disparando reinicialização da instância...")
                    asyncio.create_task(self.restart_instance())
        except Exception as exc:
            logger.error(f"Exceção ao enviar mensagem WhatsApp para {clean_number}: {exc}")
            logger.warning("⚠️ [Auto-Cura WhatsApp] Exceção de rede no envio. Disparando reinicialização da instância...")
            asyncio.create_task(self.restart_instance())

        return False

    async def send_transcription_reply(self, remote_jid: str, text: str, contact_allowed: bool = False) -> bool:
        """Responde com a transcrição na conversa do áudio SOMENTE se o contato estiver na allowlist."""
        if not contact_allowed:
            logger.error("🚨 [BLOQUEIO ALLOWLIST] Tentativa de resposta de transcrição para contato não autorizado cancelada.")
            return False
        if not text or not text.strip():
            return False

        target_number = sanitize_phone_number(remote_jid)
        if not target_number:
            return False

        formatted = f"🤖 _Transcrição_\n\n{text.strip()}"
        headers = {
            "apikey": self.api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "number": target_number,
            "text": formatted,
        }
        target_url = f"{self.api_url}/message/sendText/{self.instance}"

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(target_url, json=payload, headers=headers)
                if resp.status_code in (200, 201):
                    logger.info(f"✅ Transcrição enviada na conversa autorizada ({target_number}).")
                    try:
                        sent_key_id = resp.json().get("key", {}).get("id")
                        if sent_key_id:
                            with self._keys_lock:
                                self._sent_bot_keys[sent_key_id] = time.time()
                    except Exception:
                        pass
                    return True
                logger.error(f"Erro ao enviar transcrição via Evolution ({resp.status_code}): {resp.text[:200]}")
        except Exception as exc:
            logger.error(f"Exceção ao enviar transcrição via Evolution ({target_number}): {exc}")
        return False

    async def send_presence(self, number: str, presence: str = "composing", delay: int = 1200) -> bool:
        """Envia status de presença (ex: 'composing' para 'digitando...') para dar feedback imediato ao usuário."""
        clean_number = sanitize_phone_number(number) or sanitize_phone_number(settings.USER_PHONE_NUMBER)
        target_url = f"{self.api_url}/chat/sendPresence/{self.instance}"
        headers = {
            "apikey": self.api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "number": clean_number,
            "presence": presence,
            "delay": delay,
        }
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(target_url, json=payload, headers=headers)
                return resp.status_code in (200, 201)
        except Exception as exc:
            logger.debug(f"Aviso ao enviar status de presença '{presence}': {exc}")
        return False

    async def restart_instance(self) -> bool:
        """Reinicia a conexão do WhatsApp (Baileys socket) na Evolution API de forma autônoma."""
        target_url = f"{self.api_url}/instance/restart/{self.instance}"
        headers = {
            "apikey": self.api_key,
            "Content-Type": "application/json",
        }
        try:
            logger.info(f"🔄 [Watchdog WhatsApp] Reiniciando instância '{self.instance}' na Evolution API...")
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(target_url, headers=headers)
                if resp.status_code in (200, 201):
                    logger.info(f"✅ Instância '{self.instance}' reiniciada com sucesso.")
                    return True
                logger.error(f"❌ Falha ao reiniciar instância WhatsApp ({resp.status_code}): {resp.text}")
        except Exception as exc:
            logger.error(f"❌ Exceção ao reiniciar instância WhatsApp: {exc}")
        return False

    async def check_socket_health(self) -> dict:
        """Verifica a saúde real do socket WebSocket do WhatsApp e reinicia a instância se estiver instável/zumbi."""
        target_url = f"{self.api_url}/instance/connectionState/{self.instance}"
        headers = {"apikey": self.api_key}
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(target_url, headers=headers)
                if resp.status_code == 200:
                    state = resp.json().get("instance", {}).get("state")
                    if state != "open":
                        logger.warning(f"⚠️ [Watchdog WhatsApp] Instância em estado '{state}'. Disparando auto-reconexão...")
                        restarted = await self.restart_instance()
                        return {"healthy": False, "state": state, "auto_healed": restarted}

                    # Sondagem ativa real: mesmo com state == 'open', o socket Baileys pode estar zumbi (Connection Closed)
                    probe_url = f"{self.api_url}/chat/whatsappNumbers/{self.instance}"
                    probe_payload = {"numbers": [settings.USER_PHONE_NUMBER or "554497604925"]}
                    try:
                        probe_resp = await client.post(probe_url, json=probe_payload, headers=headers, timeout=5.0)
                        if probe_resp.status_code != 200:
                            logger.warning(f"⚠️ [Watchdog WhatsApp] Socket zumbi detectado (USync probe HTTP {probe_resp.status_code}). Disparando auto-reconexão...")
                            restarted = await self.restart_instance()
                            return {"healthy": False, "zombie_socket": True, "probe_status": probe_resp.status_code, "auto_healed": restarted}
                    except Exception as probe_exc:
                        logger.warning(f"⚠️ [Watchdog WhatsApp] Falha na sondagem ativa do socket ({probe_exc}). Disparando auto-reconexão...")
                        restarted = await self.restart_instance()
                        return {"healthy": False, "zombie_socket": True, "probe_error": str(probe_exc), "auto_healed": restarted}

                    return {"healthy": True, "state": "open"}
                else:
                    logger.warning(f"⚠️ [Watchdog WhatsApp] HTTP {resp.status_code} ao consultar connectionState. Tentando auto-reconexão...")
                    restarted = await self.restart_instance()
                    return {"healthy": False, "status_code": resp.status_code, "auto_healed": restarted}
        except Exception as exc:
            logger.warning(f"⚠️ [Watchdog WhatsApp] Falha ao contatar Evolution API ({exc}). Tentando reiniciar...")
            restarted = await self.restart_instance()
            return {"healthy": False, "error": str(exc), "auto_healed": restarted}

    async def get_media_base64(
        self,
        message_id: str,
        remote_jid: str,
        from_me: bool = False,
    ) -> Optional[str]:
        """Baixa o arquivo de mídia (áudio/documento) em base64 da Evolution API."""
        headers = {
            "apikey": self.api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "message": {
                "key": {
                    "id": message_id,
                    "fromMe": from_me,
                    "remoteJid": remote_jid,
                }
            },
            "convertToMp4": False,
        }

        target_url = f"{self.api_url}/chat/getBase64FromMediaMessage/{self.instance}"

        max_attempts = 4
        for attempt in range(1, max_attempts + 1):
            try:
                async with httpx.AsyncClient(timeout=60.0) as client:
                    resp = await client.post(target_url, json=payload, headers=headers)
                    if resp.status_code in (200, 201):
                        data = resp.json()
                        base64_val = data.get("base64") or (data.get("qrcode") or {}).get("base64") or ""
                        if base64_val:
                            return base64_val
                    logger.warning(
                        f"Falha ao obter mídia base64 ({resp.status_code}) "
                        f"[tentativa {attempt}/{max_attempts}]: {resp.text[:150]}"
                    )
            except Exception as exc:
                logger.error(
                    f"Exceção ao baixar mídia base64 ({message_id}) "
                    f"[tentativa {attempt}/{max_attempts}]: {exc!r}"
                )
            if attempt < max_attempts:
                await asyncio.sleep(2 ** attempt)  # backoff: 2s, 4s, 8s

        return None

    def extract_message_info(self, raw_payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Normaliza os formatos de payload de webhook da Evolution API v1/v2."""
        # Se vier encapsulado em { "body": { ... } }
        payload = raw_payload.get("body") if isinstance(raw_payload.get("body"), dict) else raw_payload

        # Ignora eventos que não representam nova mensagem (ex: updates de status, presence, etc.)
        event_name = str(raw_payload.get("event") or payload.get("event") or "").strip().lower()
        if event_name and not any(ev in event_name for ev in ["messages.upsert", "messages_upsert", "send.message", "send_message", "message"]):
            logger.debug(f"Evento WhatsApp ignorado ({event_name}).")
            return None

        # Se for evento messages.upsert / messages.update
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload

        key = data.get("key") or {}
        raw_remote_jid = str(key.get("remoteJid") or data.get("remoteJid") or "")
        remote_jid_alt = str(key.get("remoteJidAlt") or data.get("remoteJidAlt") or "")
        # WhatsApp Multi-Device envia @lid em remoteJid e o telefone real em remoteJidAlt
        if "@lid" in raw_remote_jid and "@s.whatsapp.net" in remote_jid_alt:
            remote_jid = remote_jid_alt
        else:
            remote_jid = raw_remote_jid
        key_id = key.get("id") or data.get("id") or f"msg_{uuid.uuid4().hex[:8]}"
        from_me = bool(key.get("fromMe", False))

        sender_raw = payload.get("sender")
        sender_push = sender_raw.get("pushName") if isinstance(sender_raw, dict) else None
        push_name = data.get("pushName") or sender_push or "Desconhecido"
        is_group = bool(data.get("isGroup") or key.get("participant") or "@g.us" in remote_jid or "@broadcast" in remote_jid)

        msg_obj = data.get("message") or {}
        # Desempacota invólucros comuns da Evolution API / WhatsApp (mensagens temporárias, visualização única, etc.)
        for wrap_key in ["ephemeralMessage", "viewOnceMessage", "viewOnceMessageV2", "documentWithCaptionMessage"]:
            if wrap_key in msg_obj and isinstance(msg_obj[wrap_key], dict):
                inner = msg_obj[wrap_key].get("message") or msg_obj[wrap_key]
                if isinstance(inner, dict):
                    msg_obj = {**msg_obj, **inner}

        msg_type = str(data.get("messageType") or payload.get("messageType") or "").lower()

        # Extrai áudio em base64 direto se fornecido pelo webhook da Evolution API
        direct_base64 = (
            msg_obj.get("base64")
            or (msg_obj.get("audioMessage") or {}).get("base64")
            or (msg_obj.get("documentMessage") or {}).get("base64")
            or data.get("base64")
            or (payload.get("base64") if isinstance(payload, dict) else None)
            or ""
        )

        # Extrai texto direto se houver
        text_content = (
            msg_obj.get("conversation")
            or (msg_obj.get("extendedTextMessage") or {}).get("text")
            or msg_obj.get("text")
            or data.get("text")
            or ""
        )

        # Inspeciona documento se houver no payload
        doc_obj = (
            msg_obj.get("documentMessage")
            or (msg_obj.get("documentWithCaptionMessage") or {}).get("message", {}).get("documentMessage")
            or data.get("documentMessage")
            or {}
        )
        doc_mimetype = str(doc_obj.get("mimetype") or "").lower()
        doc_filename = str(doc_obj.get("fileName") or doc_obj.get("title") or "").strip()
        doc_caption = str(doc_obj.get("caption") or "").strip()
        doc_filesize = doc_obj.get("fileLength")

        # Detecta se é áudio (inclusive áudio enviado como arquivo)
        has_audio = (
            "audio" in msg_type
            or bool(msg_obj.get("audioMessage"))
            or bool(direct_base64 and "audio" in str(msg_obj))
            or (
                "document" in msg_type
                and doc_mimetype.startswith("audio/")
            )
        )

        # Detecta se é documento (PDF, DOCX, XLSX, CSV, XML, etc., excluindo áudio/imagem)
        has_pdf = (
            not has_audio
            and (
                "application/pdf" in doc_mimetype
                or doc_filename.lower().endswith(".pdf")
                or ("document" in msg_type and (doc_filename.lower().endswith(".pdf") or "pdf" in doc_mimetype))
            )
        )
        has_document = (
            not has_audio
            and not doc_mimetype.startswith("image/")
            and (has_pdf or bool(doc_obj) or "document" in msg_type)
        )

        # Detecta se é imagem / foto (imageMessage ou documento com mimetype image/)
        has_image = (
            not has_audio
            and not has_pdf
            and (
                "image" in msg_type
                or bool(msg_obj.get("imageMessage"))
                or (
                    "document" in msg_type
                    and doc_mimetype.startswith("image/")
                )
            )
        )

        img_obj = msg_obj.get("imageMessage") or {}
        img_caption = str(img_obj.get("caption") or "").strip()

        # Se não houver texto principal mas houver legenda no documento ou na imagem, adota a legenda
        if not text_content and doc_caption:
            text_content = doc_caption
        elif not text_content and img_caption:
            text_content = img_caption

        # Detecta se é mídia ignorável (sticker, reação, localização)
        is_ignorable = any(ign in msg_type for ign in ["sticker", "reaction", "location", "contact"])

        # Extrai timestamp real da mensagem e converte para datetime UTC
        raw_ts = data.get("messageTimestamp") or payload.get("messageTimestamp") or 0
        msg_dt = None
        age_s = None
        try:
            msg_ts = float(raw_ts)
            if msg_ts > 1000000000000:
                msg_ts = msg_ts / 1000.0
            if msg_ts > 0:
                msg_dt = datetime.fromtimestamp(msg_ts, tz=timezone.utc)
                age_s = int(max(0, time.time() - msg_ts))

            # Somente mensagens recentes (janela de 5 min) — backlog antigo é descartado
            time_limit = 300.0
            is_historic = bool(msg_ts > 0 and (time.time() - msg_ts > time_limit))
        except Exception:
            is_historic = False

        # Resolução estrita de Self-Memo (conversa consigo mesmo)
        raw_number = sanitize_phone_number(remote_jid)
        owner_clean = sanitize_phone_number(settings.USER_PHONE_NUMBER)
        is_chat_with_self = bool(
            (from_me and not is_group) and (
                "@lid" in remote_jid
                or not raw_number
                or (raw_number and owner_clean and (
                    raw_number == owner_clean or raw_number.endswith(owner_clean[-8:]) or owner_clean.endswith(raw_number[-8:])
                ))
            )
        )
        is_self_memo = bool(is_chat_with_self)

        audio_obj = msg_obj.get("audioMessage") or {}
        try:
            audio_seconds = int(audio_obj.get("seconds") or 0)
        except (TypeError, ValueError):
            audio_seconds = 0

        return {
            "key_id": key_id,
            "remote_jid": remote_jid,
            "raw_remote_jid": raw_remote_jid,
            "lid_resolved": bool("@lid" in raw_remote_jid and "@s.whatsapp.net" in remote_jid_alt),
            "age_s": age_s,
            "phone_number": owner_clean if is_self_memo else raw_number,
            "from_me": from_me,
            "push_name": push_name,
            "is_group": is_group,
            "has_audio": has_audio,
            "audio_seconds": audio_seconds,
            "has_pdf": has_pdf,
            "has_document": has_document,
            "has_image": has_image,
            "pdf_filename": doc_filename or "documento.pdf",
            "doc_mimetype": doc_mimetype,
            "pdf_filesize": doc_filesize,
            "caption": img_caption or doc_caption,
            "is_ignorable": is_ignorable,
            "is_historic": is_historic,
            "is_self_memo": is_self_memo,
            "text": str(text_content).strip(),
            "direct_base64": direct_base64.strip() if direct_base64 else "",
            "created_at": msg_dt,
            "raw_data": data,
        }

    async def process_webhook_event_task(
        self,
        payload: Dict[str, Any],
        info: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Processa evento de webhook em background com sessão própria do banco de dados."""
        db = SessionLocal()
        try:
            await self.process_webhook_event(payload=payload, db=db, pre_extracted_info=info)
        except Exception as exc:
            logger.error(f"Erro no processamento assíncrono do webhook WhatsApp: {exc}", exc_info=True)
        finally:
            db.close()

    async def process_webhook_event(
        self,
        payload: Dict[str, Any],
        db: Optional[Session] = None,
        pre_extracted_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Orquestra o fluxo de ponta a ponta nativamente em Python:
        1. Filtra grupos e mídias vazias;
        2. Bloqueia mensagens históricas de disparar automações de saída;
        3. Se áudio de nota pessoal consigo mesmo: Transcreve -> Revisa -> Salva -> Responde no chat pessoal;
        4. Mensagens de terceiros ou chats normais: Apenas arquiva silenciosamente no Grafo sem NENHUM envio.
        """
        info = pre_extracted_info or self.extract_message_info(payload)
        if not info:
            return {"status": "ignored", "reason": "invalid_payload"}

        # 1. Filtro de Grupos e Broadcasts
        if info["is_group"]:
            logger.debug(f"Mensagem de grupo ou broadcast ignorada ({info['remote_jid']}).")
            return {"status": "ignored", "reason": "group_or_broadcast"}

        # 2. Filtro de Mídias sem Conteúdo Textual (Stickers, Reações)
        if info["is_ignorable"]:
            logger.debug(f"Mídia ignorada ({info['key_id']}).")
            return {"status": "ignored", "reason": "ignorable_media_type"}

        # 3. Prevenção estrita de loop de eco de respostas geradas pelo próprio bot
        raw_text = info.get("text", "")
        if self.is_bot_echo(info):
            logger.debug(f"Mensagem do bot descartada para evitar eco (key_id={info.get('key_id')}).")
            return {"status": "ignored", "reason": "bot_echo_response"}

        is_self_memo = info.get("is_self_memo", False)
        is_historic = info.get("is_historic", False)
        speaker_label = f"{info['push_name']} (Nota Pessoal)" if is_self_memo else info["push_name"]

        should_close = False
        if db is None:
            db = SessionLocal()
            should_close = True

        try:
            # Auto-Save em Clio: registra ou atualiza último contato de toda conversa individual
            auto_contact = None
            if info.get("phone_number"):
                if not is_self_memo:
                    auto_contact = contact_service.ensure_contact_exists(
                        phone=info["phone_number"],
                        push_name=info.get("push_name", ""),
                        db=db,
                    )
                else:
                    # Para self-memo, resolve o contato do proprietário sem duplicar registro
                    auto_contact = contact_service.get_contact_by_phone(info["phone_number"], db=db)

            # Garante idempotência no banco de dados para evitar reprocessamento concorrente entre workers
            key_id = info.get("key_id")
            if key_id and not key_id.startswith("msg_") and db is not None:
                try:
                    from src.memory.models import WebhookKeyRecord
                    exists_key = db.query(WebhookKeyRecord.key_id).filter(WebhookKeyRecord.key_id == key_id).first()
                    if exists_key:
                        logger.info(f"Webhook key_id={key_id} já registrado no banco de dados. Descartando execução repetida.")
                        return {"status": "ignored", "reason": "duplicate_key_id"}
                    lock_rec = WebhookKeyRecord(key_id=key_id, status="PROCESSING")
                    db.add(lock_rec)
                    db.commit()
                except Exception as e:
                    db.rollback()
                    logger.debug(f"Aviso de concorrência ao persistir WebhookKeyRecord ({key_id}): {e}")

            # ===================== FLUXO DE ÁUDIO =====================
            if info["has_audio"]:
                # Ignora backlog antigo: somente mensagens novas a partir de agora
                if is_historic:
                    logger.info(
                        f"⏭️ Áudio antigo/backlog ignorado (key_id={info.get('key_id')}, "
                        f"phone={info.get('phone_number')}, age={info.get('age_s')}s, push_name={info.get('push_name')})."
                    )
                    return {"status": "ignored", "reason": "historic_message"}

                logger.info(f"🎙️ Processando áudio WhatsApp de {info['push_name']} [Self-Memo: {is_self_memo}, Histórico: {is_historic}]...")

                from src.web.audio_settings import get_audio_settings, is_trivial_transcription
                dyn_audio_cfg = get_audio_settings(db=db)

                # 1. ALLOWLIST ESTRITA por contato: só transcreve quem foi explicitamente habilitado
                contact_allowed = bool(auto_contact is not None and getattr(auto_contact, "transcribe_audio", False))
                if not contact_allowed:
                    try:
                        from src.ai_gateway.gemini_usage import gemini_usage_tracker
                        gemini_usage_tracker.record_skipped_audio(reason="filter")
                    except Exception:
                        pass
                    logger.info(f"⏭️ Áudio ignorado: contato '{info['push_name']}' não está na allowlist (transcribe_audio=False).")
                    return {"status": "ignored", "reason": "contact_audio_disabled"}

                use_gemini = (
                    getattr(settings, "TRANSCRIBER_ENGINE", "gemini") == "gemini"
                    and bool(settings.GEMINI_API_KEY)
                    and not str(settings.GEMINI_API_KEY).startswith("sua_chave")
                )

                # 2. Filtro zero-CPU / zero-rede ANTES de baixar base64 (uniforme — sem diferença para família)
                audio_seconds = int(info.get("audio_seconds") or 0)
                min_s = int(dyn_audio_cfg.get("min_seconds", 5))
                max_s = int(dyn_audio_cfg.get("max_seconds", 600))

                if audio_seconds > 0 and min_s > 0 and audio_seconds < min_s:
                    try:
                        from src.ai_gateway.gemini_usage import gemini_usage_tracker
                        gemini_usage_tracker.record_skipped_audio(reason="filter")
                    except Exception:
                        pass
                    logger.info(f"⏭️ Áudio trivial ignorado antes do download ({audio_seconds}s < {min_s}s).")
                    return {"status": "ignored", "reason": "audio_too_short"}

                if audio_seconds > 0 and max_s > 0 and audio_seconds > max_s:
                    try:
                        from src.ai_gateway.gemini_usage import gemini_usage_tracker
                        gemini_usage_tracker.record_skipped_audio(reason="filter")
                    except Exception:
                        pass
                    logger.info(f"⏭️ Áudio muito longo ignorado antes do download ({audio_seconds}s > {max_s}s).")
                    return {"status": "ignored", "reason": "audio_too_long"}

                if use_gemini:
                    from src.ai_gateway.gemini_usage import gemini_usage_tracker
                    if not gemini_usage_tracker.is_within_budget():
                        gemini_usage_tracker.record_skipped_audio(reason="budget")
                        logger.warning("⚠️ [Gemini Free Tier Guard] Limite diário/mensal atingido; áudio não baixado nem enviado.")
                        return {"status": "ignored", "reason": "gemini_budget_exceeded"}

                base64_str = info.get("direct_base64") or await self.get_media_base64(
                    message_id=info["key_id"],
                    remote_jid=info["remote_jid"],
                    from_me=info["from_me"],
                )
                if not base64_str:
                    logger.warning(f"Não foi possível obter áudio base64 para {info['key_id']}.")
                    return {"status": "error", "reason": "base64_download_failed"}

                if "," in base64_str:
                    base64_str = base64_str.split(",", 1)[1]

                try:
                    audio_bytes = base64.b64decode(base64_str)
                except Exception as e:
                    logger.error(f"Erro ao decodificar base64 do áudio: {e}")
                    return {"status": "error", "reason": "base64_decode_error"}

                # Fallback de filtro caso o webhook não tenha informado `audioMessage.seconds`
                min_audio_bytes = int(dyn_audio_cfg.get("min_bytes", 8192))
                if audio_seconds == 0 and min_audio_bytes > 0 and len(audio_bytes) < min_audio_bytes:
                    try:
                        from src.ai_gateway.gemini_usage import gemini_usage_tracker
                        gemini_usage_tracker.record_skipped_audio(reason="filter")
                    except Exception:
                        pass
                    logger.info(f"⏭️ Áudio curto/irrelevante ignorado ({len(audio_bytes)} bytes < {min_audio_bytes}).")
                    return {"status": "ignored", "reason": "audio_too_short"}

                raw_text_audio = ""
                duration = float(audio_seconds)
                model_used = getattr(whisper_service, "model_name", settings.WHISPER_MODEL)

                if use_gemini:
                    from src.ai_gateway.providers.gemini import GeminiProvider

                    vocab_hint = None
                    try:
                        from src.dictionary.service import dictionary_service
                        vocab_hint = ", ".join(t.term for t in dictionary_service.list_terms()[:20] if t.term)
                    except Exception:
                        pass

                    gemini_model = getattr(settings, "GEMINI_AUDIO_MODEL", "auto")
                    provider = GeminiProvider(api_key=settings.GEMINI_API_KEY, model_name=gemini_model)
                    try:
                        raw_text_audio = await provider.transcribe_audio_base64(
                            data_base64=base64_str,
                            mime_type="audio/ogg",
                            vocabulary_hint=vocab_hint,
                            model_name=gemini_model,
                        )
                        model_used = getattr(provider, "last_transcribed_model", gemini_model)
                    except Exception as gem_err:
                        logger.error(f"Falha ao transcrever áudio via Gemini ({gemini_model}): {gem_err}")
                        return {"status": "error", "reason": "gemini_transcription_failed"}
                else:
                    logger.error("GEMINI_API_KEY não configurada e faster-whisper foi removido.")
                    return {"status": "error", "reason": "gemini_not_configured"}

                if not raw_text_audio or not raw_text_audio.strip():
                    logger.warning("Áudio sem fala identificável.")
                    return {"status": "processed", "type": "audio", "text": "", "reason": "empty_transcription"}

                # Filtro pós-transcrição resiliente: barra 'bom dia', 'oi bruno', etc.
                if is_trivial_transcription(raw_text_audio.strip()):
                    logger.info(f"⏭️ Transcrição trivial descartada sem persistir/responder: '{raw_text_audio.strip()[:40]}'")
                    return {"status": "ignored", "type": "audio", "reason": "trivial_transcription"}

                # 2. Correções léxicas com Polímnia (0 tokens) + Síntese estruturada para áudios compridos
                from src.dictionary.service import dictionary_service
                revised_text = dictionary_service.apply_lexical_corrections(raw_text_audio.strip())
                summary_text = None
                min_summary_chars = getattr(settings, "CALIOPE_SUMMARY_MIN_CHARS", 250)
                if len(revised_text) >= min_summary_chars:
                    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", revised_text) if len(s.strip()) > 15]
                    if len(sentences) >= 3:
                        highlights = sentences[:3]
                        summary_text = "📌 *Pontos principais:*\n" + "\n".join(f"• {h}" for h in highlights)

                # 3. Persiste apenas em Calíope (SQL leve, sem spaCy/NetworkX/tarefas) e mantém no máx. 30 áudios
                meta_dict = {
                    "source": "whatsapp",
                    "message_type": "audio",
                    "is_self_memo": is_self_memo,
                    "remoteJid": info["remote_jid"],
                    "pushName": info["push_name"],
                    "key_id": info["key_id"],
                }
                saved_msg = MessageRecord(
                    id=str(uuid.uuid4()),
                    speaker=speaker_label,
                    raw_text=raw_text_audio,
                    revised_text=revised_text,
                    summary=summary_text,
                    intent="NOTE" if is_self_memo else "INFO",
                    sentiment="NEUTRAL",
                    sentiment_score=0.0,
                    audio_filename=f"{info['key_id']}.ogg",
                    audio_duration_s=float(duration or 0.0),
                    meta_info=meta_dict,
                    created_at=info.get("created_at") or datetime.now(timezone.utc),
                )
                db.add(saved_msg)
                db.commit()
                db.refresh(saved_msg)

                # Auto-Pruning de Calíope: mantém apenas as N últimas mensagens de áudio (default 30)
                max_audios = int(getattr(settings, "CALIOPE_MAX_AUDIO_MESSAGES", 30) or 30)
                try:
                    keep_ids = [
                        row[0]
                        for row in (
                            db.query(MessageRecord.id)
                            .filter(MessageRecord.audio_filename.isnot(None))
                            .order_by(MessageRecord.created_at.desc())
                            .limit(max_audios)
                            .all()
                        )
                    ]
                    if keep_ids:
                        db.query(MessageRecord).filter(
                            ~MessageRecord.id.in_(keep_ids)
                        ).delete(synchronize_session=False)
                        db.commit()
                except Exception as prune_err:
                    db.rollback()
                    logger.warning(f"⚠️ [Calíope Prune] Aviso ao podar mensagens antigas: {prune_err}")

                # 4. Notificações imediatas via Telegram + ntfy
                if not is_historic:
                    contact_phone = sanitize_phone_number(info.get("remote_jid", ""))
                    contact_rec = auto_contact or (contact_service.get_contact_by_phone(contact_phone, db=db) if contact_phone else None)
                    is_family, is_wife, relationship = contact_service.resolve_family_status(
                        contact=contact_rec,
                        speaker=info.get("push_name"),
                        phone=contact_phone,
                        db=db,
                    )
                    notif_body = f"{summary_text}\n\n{revised_text}" if summary_text else revised_text
                    try:
                        if is_family and not is_self_memo:
                            await ntfy_service.notify_family_message(
                                speaker=info.get("push_name") or speaker_label,
                                text=notif_body,
                                message_type="audio",
                                is_wife=is_wife,
                                relationship=relationship,
                                contact_phone=contact_phone,
                                duration_s=float(duration or 0.0),
                                raw_text=raw_text_audio,
                                model_name=model_used,
                            )
                        else:
                            await ntfy_service.notify_audio_processed(
                                speaker=speaker_label,
                                revised_text=notif_body,
                                raw_text=raw_text_audio,
                                is_self_memo=is_self_memo,
                                contact_phone=contact_phone,
                                contact_role=getattr(contact_rec, "role", None),
                                duration_s=float(duration or 0.0),
                                intent=saved_msg.intent,
                                model_name=model_used,
                                message_id=saved_msg.id,
                            )
                    except Exception as ntfy_err:
                        logger.warning(f"⚠️ Erro ao despachar notificação de áudio via Telegram/ntfy: {ntfy_err}")

                    if dyn_audio_cfg.get("reply_on_whatsapp", True):
                        await self.send_transcription_reply(
                            remote_jid=info["remote_jid"],
                            text=revised_text,
                            contact_allowed=contact_allowed,
                        )
                else:
                    logger.info("🎧 Áudio histórico arquivado silenciosamente em Calíope.")

                return {
                    "status": "success",
                    "type": "audio",
                    "is_self_memo": is_self_memo,
                    "message_id": saved_msg.id,
                    "text": revised_text,
                    "speaker": speaker_label,
                }

            # ===================== FLUXO DE DOCUMENTOS / ANEXOS POR PERSONA =====================
            if info.get("has_document") or info.get("has_pdf"):
                doc_filename = info.get("pdf_filename") or "documento.bin"
                doc_mime = info.get("doc_mimetype") or ("application/pdf" if info.get("has_pdf") else "application/octet-stream")
                logger.info(f"📎 [Clio Anexos] Documento '{doc_filename}' recebido de {speaker_label}")

                base64_str = info.get("direct_base64") or await self.get_media_base64(
                    message_id=info["key_id"],
                    remote_jid=info["remote_jid"],
                    from_me=info["from_me"],
                )
                if not base64_str:
                    return {"status": "error", "reason": "base64_download_failed"}
                if "," in base64_str:
                    base64_str = base64_str.split(",", 1)[1]

                try:
                    doc_bytes = base64.b64decode(base64_str)
                except Exception as e:
                    logger.error(f"❌ [Anexos] Erro ao decodificar base64: {e}")
                    return {"status": "error", "reason": "base64_decode_error"}

                if len(doc_bytes) > MAX_ATTACHMENT_SIZE_BYTES:
                    return {"status": "error", "reason": "attachment_too_large"}

                # Prévia leve (0 tokens) para PDFs usando pymupdf apenas nas primeiras 2 páginas
                preview_text = None
                page_count = 1
                if info.get("has_pdf") or doc_filename.lower().endswith(".pdf"):
                    try:
                        import pymupdf
                        with pymupdf.open(stream=doc_bytes, filetype="pdf") as pdf_doc:
                            page_count = len(pdf_doc)
                            snippets = [pdf_doc[i].get_text("text").strip() for i in range(min(2, page_count))]
                            joined = " ".join(s for s in snippets if s)
                            preview_text = " ".join(joined.split())[:400] if joined else None
                    except Exception:
                        pass

                contact_phone = sanitize_phone_number(info.get("remote_jid", ""))
                target_contact = auto_contact or contact_service.ensure_contact_exists(
                    phone=contact_phone or settings.USER_PHONE_NUMBER,
                    push_name=info.get("push_name") or settings.USER_NAME,
                    db=db,
                )
                saved_att = None
                if target_contact:
                    saved_att = contact_service.save_attachment(
                        contact_id=target_contact.id,
                        phone_number=contact_phone,
                        filename=doc_filename,
                        file_bytes=doc_bytes,
                        mime_type=doc_mime,
                        extracted_preview=preview_text,
                        db=db,
                    )

                if not is_historic and getattr(settings, "NTFY_ENABLED", True):
                    try:
                        await ntfy_service.notify_pdf_processed(
                            filename=doc_filename,
                            speaker=speaker_label,
                            page_count=page_count,
                            size_bytes=len(doc_bytes),
                            tier_used="local_archive",
                            model_name="Clio Vault (0 tokens)",
                            summary=preview_text or f"Documento arquivado em Clio ({doc_filename})",
                            is_self_memo=is_self_memo,
                        )
                    except Exception as ntfy_err:
                        logger.warning(f"⚠️ Erro ao notificar anexo via Telegram/ntfy: {ntfy_err}")

                return {
                    "status": "success",
                    "type": "document",
                    "filename": doc_filename,
                    "attachment_id": saved_att.id if saved_att else None,
                    "contact_id": target_contact.id if target_contact else None,
                }

            # ===================== FLUXO DE IMAGEM / FOTO (DESCARTADO) =====================
            if info.get("has_image"):
                logger.debug(f"🧹 [Imagem] Foto ignorada conforme escopo enxuto (YOLO desativado).")
                return {"status": "ignored", "reason": "images_disabled_for_low_footprint"}

            # ===================== FLUXO DE TEXTO (APENAS AUTO-SAVE / NOTIFICAÇÃO FAMILIAR) =====================
            if not raw_text:
                return {"status": "ignored", "reason": "empty_text"}

            if not is_self_memo and not is_historic and getattr(settings, "NTFY_ENABLED", True):
                contact_phone = sanitize_phone_number(info.get("remote_jid", ""))
                contact_rec = auto_contact or (contact_service.get_contact_by_phone(contact_phone, db=db) if contact_phone else None)
                is_family, is_wife, relationship = contact_service.resolve_family_status(
                    contact=contact_rec,
                    speaker=info.get("push_name"),
                    phone=contact_phone,
                    db=db,
                )
                if is_family:
                    try:
                        await ntfy_service.notify_family_message(
                            speaker=info.get("push_name") or speaker_label,
                            text=raw_text,
                            message_type="text",
                            is_wife=is_wife,
                            relationship=relationship,
                            contact_phone=contact_phone,
                        )
                    except Exception as ntfy_err:
                        logger.warning(f"⚠️ Erro ao notificar texto familiar: {ntfy_err}")

            return {
                "status": "success",
                "type": "text_ack",
                "contact_id": auto_contact.id if auto_contact else None,
            }

        finally:
            if should_close:
                db.close()


whatsapp_service = WhatsAppService()
