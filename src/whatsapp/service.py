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
from src.ai_gateway.providers import get_ai_provider
from src.ai_gateway.prompts import REVISE_USER_TEMPLATE, REVISE_SYSTEM_PROMPT
from src.ai_gateway.bypass import is_owner_interaction
from src.memory.repository import memory_repository
from src.memory.models import MessageCreate, TaskRecord
from src.ai_gateway.agent import hermes_agent_service
from src.ai_gateway.pdf_extractor import pdf_extractor, MAX_PDF_SIZE_BYTES
from src.memory.database import SessionLocal
from src.contacts.service import contact_service
from src.notifications import ntfy_service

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


def format_terpsicore_task_verbose(task: TaskRecord) -> str:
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
        remote_jid = key.get("remoteJid") or data.get("remoteJid") or ""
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

        # Detecta se é PDF
        has_pdf = (
            not has_audio
            and (
                "application/pdf" in doc_mimetype
                or doc_filename.lower().endswith(".pdf")
                or ("document" in msg_type and (doc_filename.lower().endswith(".pdf") or "pdf" in doc_mimetype))
            )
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
        try:
            msg_ts = float(raw_ts)
            if msg_ts > 1000000000000:
                msg_ts = msg_ts / 1000.0
            if msg_ts > 0:
                msg_dt = datetime.fromtimestamp(msg_ts, tz=timezone.utc)

            # Para comandos interativos ('?'), PDFs e imagens encaminhadas, tolerância de até 24h
            is_cmd_hint = str(text_content or "").strip().startswith(("?", "/hermes", "hermes,"))
            time_limit = 86400.0 if (is_cmd_hint or has_pdf or has_image) else 120.0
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

        return {
            "key_id": key_id,
            "remote_jid": remote_jid,
            "phone_number": owner_clean if is_self_memo else raw_number,
            "from_me": from_me,
            "push_name": push_name,
            "is_group": is_group,
            "has_audio": has_audio,
            "has_pdf": has_pdf,
            "has_image": has_image,
            "pdf_filename": doc_filename or "documento.pdf",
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
                logger.info(f"🎙️ Processando áudio WhatsApp de {info['push_name']} [Self-Memo: {is_self_memo}, Histórico: {is_historic}]...")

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

                with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
                    tmp_path = tmp.name
                    tmp.write(audio_bytes)

                try:
                    # 1. Transcrição Whisper com priming e prosódia
                    raw_text_audio, lang, prob, duration, segments, prosody = await whisper_service.transcribe_audio(
                        audio_path_or_file=tmp_path,
                        language="pt",
                        speaker=speaker_label,
                    )
                finally:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except Exception:
                            pass

                if not raw_text_audio or not raw_text_audio.strip():
                    logger.warning("Áudio sem fala identificável.")
                    return {"status": "processed", "type": "audio", "text": "", "reason": "empty_transcription"}

                # 2. Orquestração e Julgamento JEV (Judge - Evaluator - Verifier)
                from src.ai_gateway.jev import jev_service, JEVAction
                jev_verdict = jev_service.judge(
                    text=raw_text_audio,
                    speaker=speaker_label,
                    is_self_memo=is_self_memo,
                    duration_s=float(duration or 0.0),
                    meta_info=info,
                )
                logger.info(f"⚖️ [JEV Judge] Ação: {jev_verdict.action} | Intenção: {jev_verdict.intent} | Confiança: {jev_verdict.confidence:.2f}")

                # 2.1 Revisão Contextual Inteligente (Zero-Token Routing & RPD Governance)
                from src.dictionary.service import dictionary_service
                audio_bypass_chars = getattr(settings, "AUDIO_REVISE_BYPASS_CHARS", 160)
                single_pass_enabled = getattr(settings, "AI_SINGLE_PASS_EXTRACTION", True)

                revised_text = raw_text_audio
                if jev_verdict.action == JEVAction.DIRECT_RESOLVE:
                    if jev_verdict.direct_task_title:
                        revised_text = jev_verdict.direct_task_title
                    else:
                        revised_text = dictionary_service.apply_lexical_corrections(raw_text_audio.strip())
                    logger.info(f"⚡ [JEV Zero-Token] Áudio resolvido localmente sem chamadas de API ({len(raw_text_audio)} chars).")
                elif len(raw_text_audio.strip()) < audio_bypass_chars:
                    # Economia de RPD & Tokens: Áudios diretos usam transcrição do Whisper calibrada com dicionário léxico local
                    revised_text = dictionary_service.apply_lexical_corrections(raw_text_audio.strip())
                    logger.info(f"⚡ [AI Revise Short-Circuit] Áudio ({len(raw_text_audio)} chars < {audio_bypass_chars}): Request de revisão dispensado (1 RPD poupado).")
                elif single_pass_enabled:
                    # Modo Single-Pass: Transfere a revisão para a chamada unificada de extração semântica, evitando 2 requests por áudio
                    revised_text = dictionary_service.apply_lexical_corrections(raw_text_audio.strip())
                    logger.info(f"⚡ [Single-Pass Fusion] Revisão isolada dispensada. Executará revisão + extração em request único à LLM (1 RPD poupado).")
                else:
                    try:
                        provider = get_ai_provider(task="revise")
                        prompt = REVISE_USER_TEMPLATE.format(
                            raw_text=raw_text_audio.strip(),
                            context_block=f"Contexto: Mensagem de voz de {speaker_label}.",
                        )
                        revised_text = await provider.generate_text(
                            prompt=prompt,
                            system_instruction=REVISE_SYSTEM_PROMPT,
                            temperature=0.1,
                        )
                    except Exception as e:
                        logger.warning(f"Fallback para texto bruto devido a erro no AI Gateway: {e}")

                # 3. Salva na Memória e Grafo (executa extração de tarefas e entidades)
                prosody_data = None
                if prosody:
                    prosody_data = prosody.model_dump() if hasattr(prosody, "model_dump") else (prosody.dict() if hasattr(prosody, "dict") else dict(prosody))

                meta_dict = {
                    "source": "whatsapp",
                    "message_type": "audio",
                    "is_self_memo": is_self_memo,
                    "remoteJid": info["remote_jid"],
                    "pushName": info["push_name"],
                    "key_id": info["key_id"],
                    "jev_verdict": jev_verdict.model_dump() if hasattr(jev_verdict, "model_dump") else dict(jev_verdict),
                }
                if prosody_data:
                    meta_dict["prosody"] = prosody_data

                msg_in = MessageCreate(
                    speaker=speaker_label,
                    raw_text=raw_text_audio,
                    revised_text=revised_text,
                    audio_filename=f"{info['key_id']}.ogg",
                    audio_duration_s=float(duration or 0.0),
                    prosody_metrics=prosody_data,
                    created_at=info.get("created_at"),
                    meta_info=meta_dict,
                )
                saved_msg = await memory_repository.save_message(data=msg_in, db=db)

                # 4. Notificações: ntfy (alta verbosidade) e WhatsApp (opcional)
                if not is_historic:
                    created_tasks = []
                    if saved_msg:
                        created_tasks = db.query(TaskRecord).filter(TaskRecord.message_id == saved_msg.id).all()

                    # 4.1 Notificação rica em Markdown via ntfy (se ativado)
                    if getattr(settings, "NTFY_ENABLED", True) and (getattr(settings, "NTFY_TOPIC", None) or getattr(settings, "NTFY_FAMILY_TOPIC", None)):
                        sentiment_dict = None
                        if saved_msg:
                            sentiment_dict = {
                                "polarity": getattr(saved_msg, "sentiment", "NEUTRAL"),
                                "sentiment_score": getattr(saved_msg, "sentiment_score", 0.0),
                            }
                        contact_phone = sanitize_phone_number(info.get("remote_jid", ""))
                        contact_rec = None
                        if contact_phone:
                            contact_rec = contact_service.get_contact_by_phone(contact_phone, db=db)
                        if not contact_rec and info.get("push_name"):
                            contact_rec = contact_service.get_contact_by_name(info.get("push_name"), db=db)

                        is_family, is_wife, relationship = contact_service.resolve_family_status(
                            contact=contact_rec,
                            speaker=info.get("push_name"),
                            phone=contact_phone,
                            db=db,
                        )

                        try:
                            if is_family and not is_self_memo:
                                # Roteamento dedicado para o tópico da família configurado via variável de ambiente
                                await ntfy_service.notify_family_message(
                                    speaker=info.get("push_name") or speaker_label,
                                    text=revised_text,
                                    message_type="audio",
                                    is_wife=is_wife,
                                    relationship=relationship,
                                    contact_phone=contact_phone,
                                    duration_s=float(duration or 0.0),
                                    prosody=prosody_data,
                                    sentiment=sentiment_dict,
                                    tasks=created_tasks,
                                    raw_text=raw_text_audio,
                                    model_name=getattr(whisper_service, "model_name", "Whisper"),
                                )
                            else:
                                # Roteamento para o tópico geral ntfy
                                await ntfy_service.notify_audio_processed(
                                    speaker=speaker_label,
                                    revised_text=revised_text,
                                    raw_text=raw_text_audio,
                                    is_self_memo=is_self_memo,
                                    contact_phone=contact_phone,
                                    contact_role=getattr(contact_rec, "role", None),
                                    duration_s=float(duration or 0.0),
                                    prosody=prosody_data,
                                    sentiment=sentiment_dict,
                                    intent=getattr(saved_msg, "intent", None),
                                    tasks=created_tasks,
                                    model_name=getattr(whisper_service, "model_name", "Whisper"),
                                    message_id=saved_msg.id if saved_msg else None,
                                )
                        except Exception as ntfy_err:
                            logger.warning(f"⚠️ Erro ao despachar notificação de áudio via ntfy: {ntfy_err}")

                    # 4.2 Envia transcrição no WhatsApp apenas se NOTIFY_VIA_WHATSAPP=True
                    if getattr(settings, "NOTIFY_VIA_WHATSAPP", False):
                        if is_self_memo:
                            reply_lines = [f"🎙️ *Nota Pessoal Gravada:*", f'"{revised_text.strip()}"']
                        else:
                            contact_name = info.get("push_name") or "Contato"
                            contact_phone = sanitize_phone_number(info.get("remote_jid", ""))
                            phone_badge = f" ({contact_phone})" if contact_phone and contact_phone != contact_name else ""
                            reply_lines = [f"🎙️ *Áudio Recebido de:* {contact_name}{phone_badge}", f'"{revised_text.strip()}"']

                        if created_tasks:
                            reply_lines.append("")
                            has_signaled = any(
                                getattr(t, "is_favorite", False)
                                or getattr(t, "is_epic", False)
                                or getattr(t, "is_idea", False)
                                or getattr(t, "in_vault", False)
                                or (str(t.priority or "").upper() in ["HIGH", "URGENT"])
                                for t in created_tasks
                            )
                            section_title = "📋 *Tarefas Sinalizadas (Terpsícore):*" if has_signaled else "📋 *Tarefas Capturadas (Terpsícore):*"
                            reply_lines.append(section_title)
                            for t in created_tasks:
                                reply_lines.append(format_terpsicore_task_verbose(t))
                        elif getattr(saved_msg, "intent", None) == "IDEA":
                            reply_lines.append("")
                            reply_lines.append("💡 *Classificação:* 🧠 Ideia / Insight Estratégico (salvo no Grafo)")
                        elif getattr(saved_msg, "intent", None) == "DECISION":
                            reply_lines.append("")
                            reply_lines.append("⚖️ *Classificação:* Decisão Registrada (salvo no Grafo)")
                        elif is_self_memo:
                            reply_lines.append("")
                            reply_lines.append("📝 *Classificação:* Nota Pessoal (Memória & Grafo)")

                        reply_text = "\n".join(reply_lines)
                        await self.send_text_message(number=settings.USER_PHONE_NUMBER, text=reply_text)
                    else:
                        logger.info("📱 [WhatsApp] Notificação suprimida no WhatsApp conforme NOTIFY_VIA_WHATSAPP=false (despachada via ntfy).")
                else:
                    logger.info(f"🎧 Áudio histórico arquivado silenciosamente na memória passiva (sem envio de mensagem).")

                return {
                    "status": "success",
                    "type": "audio",
                    "is_self_memo": is_self_memo,
                    "message_id": saved_msg.id if saved_msg else None,
                    "text": revised_text,
                    "speaker": speaker_label,
                }

            # ===================== FLUXO DE DOCUMENTO PDF =====================
            if info.get("has_pdf"):
                pdf_filename = info.get("pdf_filename") or "documento.pdf"
                logger.info(
                    f"📄 [PDF] Documento detectado: '{pdf_filename}' | Remetente: {info['push_name']} | "
                    f"Self-Memo: {is_self_memo} | Histórico: {is_historic} | KeyID: {info['key_id']}"
                )

                logger.info(f"📄 [PDF] Obtendo base64 do documento '{pdf_filename}'...")
                base64_str = info.get("direct_base64") or await self.get_media_base64(
                    message_id=info["key_id"],
                    remote_jid=info["remote_jid"],
                    from_me=info["from_me"],
                )
                if not base64_str:
                    logger.warning(f"❌ [PDF] Não foi possível obter base64 do PDF {pdf_filename} ({info['key_id']}).")
                    return {"status": "error", "reason": "base64_download_failed"}

                if "," in base64_str:
                    base64_str = base64_str.split(",", 1)[1]

                try:
                    pdf_bytes = base64.b64decode(base64_str)
                    logger.info(f"📄 [PDF] Base64 decodificado com sucesso: {len(pdf_bytes)} bytes ({len(pdf_bytes)/(1024*1024):.2f} MB).")
                except Exception as e:
                    logger.error(f"❌ [PDF] Erro ao decodificar base64 do PDF {pdf_filename}: {e}")
                    return {"status": "error", "reason": "base64_decode_error"}

                # Trava estrita de segurança para VPS: rejeita PDFs > 15 MB
                if len(pdf_bytes) > MAX_PDF_SIZE_BYTES:
                    size_mb = len(pdf_bytes) / (1024 * 1024)
                    logger.warning(f"🚨 [PDF] Arquivo {pdf_filename} rejeitado: {size_mb:.2f} MB excede limite de 15 MB.")
                    if not is_historic and (is_self_memo or self._is_owner_number(info.get("phone_number", ""))):
                        if getattr(settings, "NOTIFY_VIA_WHATSAPP", False):
                            await self.send_text_message(
                                number=settings.USER_PHONE_NUMBER,
                                text=f"⚠️ *Documento Não Processado*\nO arquivo *{pdf_filename}* possui {size_mb:.1f} MB e excede a trava de segurança de 15 MB para evitar estouro de memória no container.",
                            )
                        if getattr(settings, "NTFY_ENABLED", True) and getattr(settings, "NTFY_TOPIC", None):
                            await ntfy_service.notify_system_event(
                                title=f"⚠️ Documento Rejeitado: {pdf_filename}",
                                details=f"O arquivo `{pdf_filename}` possui **{size_mb:.1f} MB** e excede a trava de 15 MB de memória.",
                                level="WARNING",
                                tags=["page_facing_up", "warning"],
                            )
                    return {"status": "error", "reason": "pdf_too_large"}

                # Extração e conversão para Markdown GFM via PDFExtractor (Cascata Tier 1 -> Tier 2 -> Tier 3)
                logger.info(f"⚡ [PDF] Acionando PDFExtractor com cascata Tier 1 (Gemini 3.5) -> Tier 2 (Gemini 2.5) -> Tier 3 (PyMuPDF)...")
                try:
                    extraction = await pdf_extractor.extract(
                        pdf_input=pdf_bytes,
                        filename=pdf_filename,
                    )
                except Exception as e:
                    logger.error(f"❌ [PDF] Erro na extração de PDF {pdf_filename}: {e}", exc_info=True)
                    return {"status": "error", "reason": "pdf_extraction_failed", "error": str(e)}

                extracted_markdown = extraction.markdown
                if not extracted_markdown or not extracted_markdown.strip():
                    logger.warning(f"⚠️ [PDF] Documento {pdf_filename} não gerou conteúdo textual.")
                    return {"status": "processed", "type": "pdf", "text": "", "reason": "empty_pdf_content"}

                logger.info(
                    f"✅ [PDF] Extração bem-sucedida! Motor: '{extraction.tier_used}' ({extraction.model_name}) | "
                    f"Páginas: {extraction.page_count} | Markdown gerado: {len(extracted_markdown)} caracteres"
                )

                # Se houver legenda (caption) no PDF, anexa contextualmente
                pdf_caption = info.get("caption", "").strip()
                full_content = f"### [Documento: {pdf_filename}]\n"
                if pdf_caption:
                    full_content += f"**Legenda:** {pdf_caption}\n\n"
                full_content += extracted_markdown

                # Salva na Memória e Grafo (executa extração semântica de tarefas, entidades e intenções)
                logger.info(f"💾 [PDF] Salvando conteúdo textual no Grafo e Memória Cognitiva...")
                msg_in = MessageCreate(
                    speaker=speaker_label,
                    raw_text=full_content,
                    revised_text=full_content,
                    meta_info={
                        "source": "whatsapp",
                        "message_type": "document_pdf",
                        "filename": pdf_filename,
                        "extraction_tier": extraction.tier_used,
                        "extraction_model": extraction.model_name,
                        "page_count": extraction.page_count,
                        "size_bytes": extraction.size_bytes,
                        "caption": pdf_caption,
                        "is_self_memo": is_self_memo,
                        "remoteJid": info["remote_jid"],
                        "pushName": info["push_name"],
                        "key_id": info["key_id"],
                    },
                )
                saved_msg = await memory_repository.save_message(data=msg_in, db=db)

                # Feedback no WhatsApp EXCLUSIVAMENTE para o proprietário se for mensagem recente
                if not is_historic:
                    tier_badge = "⚡ Gemini 3.5 Flash Lite" if "tier1" in extraction.tier_used else (
                        f"🔄 Gemini Fallback ({extraction.model_name})" if "tier2" in extraction.tier_used else "📦 PyMuPDF (Local)"
                    )
                    created_tasks = []
                    if saved_msg:
                        created_tasks = db.query(TaskRecord).filter(TaskRecord.message_id == saved_msg.id).all()

                    contact_name = info.get("push_name") or "Contato"
                    contact_phone = sanitize_phone_number(info.get("remote_jid", ""))
                    phone_badge = f" ({contact_phone})" if contact_phone and contact_phone != contact_name else ""

                    header = "📄 *Documento Pessoal Processado:*" if is_self_memo else f"📄 *Documento Recebido de:* {contact_name}{phone_badge}"
                    reply_lines = [
                        header,
                        f"📁 *Arquivo:* `{pdf_filename}` ({extraction.page_count} pág{'s' if extraction.page_count > 1 else ''})",
                        f"⚙️ *Motor:* {tier_badge}",
                    ]
                    if pdf_caption:
                        reply_lines.append(f"💬 *Legenda:* \"{pdf_caption}\"")

                    # Síntese Executiva / Do que se trata (Sempre exibido com threshold de 250 a 400 caracteres)
                    doc_summary = (saved_msg.summary if saved_msg and saved_msg.summary else "").strip()
                    if not doc_summary:
                        # Fallback extrativo com primeiras sentenças textuais ricas
                        meaningful_lines = [
                            line.strip().lstrip("-*# ").strip()
                            for line in extracted_markdown.splitlines()
                            if line.strip() and not line.strip().startswith("|") and len(line.strip()) > 25
                        ]
                        doc_summary = " ".join(meaningful_lines[:3])

                    if doc_summary:
                        # Calibração do threshold ideal para celular (máximo ~380 caracteres com reticências limpas)
                        if len(doc_summary) > 400:
                            doc_summary = doc_summary[:397].rsplit(" ", 1)[0] + "..."
                        reply_lines.append("")
                        reply_lines.append("📝 *Do que se trata:*")
                        reply_lines.append(doc_summary)

                    if created_tasks:
                        reply_lines.append("")
                        reply_lines.append("📋 *Tarefas Identificadas no Documento:*")
                        for t in created_tasks:
                            due_str = f" (📅 {t.due_date})" if t.due_date else ""
                            prio_badge = f"[{t.priority}]" if t.priority else ""
                            reply_lines.append(f"• 📌 *{prio_badge}* {t.title}{due_str}")

                    # 4. Notificações: ntfy (alta verbosidade) e WhatsApp (opcional)
                    if getattr(settings, "NTFY_ENABLED", True) and (getattr(settings, "NTFY_TOPIC", None) or getattr(settings, "NTFY_FAMILY_TOPIC", None)):
                        contact_phone = sanitize_phone_number(info.get("remote_jid", ""))
                        contact_rec = None
                        if contact_phone:
                            contact_rec = contact_service.get_contact_by_phone(contact_phone, db=db)
                        if not contact_rec and info.get("push_name"):
                            contact_rec = contact_service.get_contact_by_name(info.get("push_name"), db=db)

                        is_family, is_wife, relationship = contact_service.resolve_family_status(
                            contact=contact_rec,
                            speaker=info.get("push_name"),
                            phone=contact_phone,
                            db=db,
                        )

                        try:
                            if is_family and not is_self_memo:
                                await ntfy_service.notify_family_message(
                                    speaker=info.get("push_name") or speaker_label,
                                    text=doc_summary or getattr(saved_msg, "summary", "") or pdf_filename,
                                    message_type="pdf",
                                    is_wife=is_wife,
                                    relationship=relationship,
                                    contact_phone=contact_phone,
                                    tasks=created_tasks,
                                    filename=pdf_filename,
                                    summary=doc_summary or getattr(saved_msg, "summary", None),
                                )
                            else:
                                await ntfy_service.notify_pdf_processed(
                                    filename=pdf_filename,
                                    speaker=speaker_label,
                                    page_count=getattr(extraction, "page_count", 1),
                                    size_bytes=len(pdf_bytes),
                                    tier_used=extraction.tier_used,
                                    model_name=extraction.model_name,
                                    summary=doc_summary or getattr(saved_msg, "summary", None),
                                    tasks=created_tasks,
                                    is_self_memo=is_self_memo,
                                )
                        except Exception as ntfy_err:
                            logger.warning(f"⚠️ Erro ao despachar notificação de PDF via ntfy: {ntfy_err}")

                    if getattr(settings, "NOTIFY_VIA_WHATSAPP", False):
                        reply_text = "\n".join(reply_lines)
                        logger.info(f"📤 [PDF] Enviando confirmação formatada via WhatsApp para o proprietário...")
                        await self.send_text_message(number=settings.USER_PHONE_NUMBER, text=reply_text)
                    else:
                        logger.info("📱 [WhatsApp] Notificação de PDF suprimida no WhatsApp conforme NOTIFY_VIA_WHATSAPP=false (despachada via ntfy).")
                else:
                    logger.info(f"📄 [PDF] Documento histórico '{pdf_filename}' arquivado silenciosamente na memória passiva (is_historic=True).")

                return {
                    "status": "success",
                    "type": "pdf",
                    "filename": pdf_filename,
                    "is_self_memo": is_self_memo,
                    "message_id": saved_msg.id if saved_msg else None,
                    "tier_used": extraction.tier_used,
                    "model_name": extraction.model_name,
                    "speaker": speaker_label,
                }

            # ===================== FLUXO DE IMAGEM / FOTO =====================
            if info.get("has_image"):
                logger.info(f"📷 [Imagem] Foto detectada de {speaker_label} | Self-Memo: {is_self_memo} | Histórico: {is_historic} | KeyID: {info['key_id']}")

                base64_str = info.get("direct_base64") or await self.get_media_base64(
                    message_id=info["key_id"],
                    remote_jid=info["remote_jid"],
                    from_me=info["from_me"],
                )
                if not base64_str:
                    logger.warning(f"❌ [Imagem] Não foi possível obter base64 da foto ({info['key_id']}).")
                    return {"status": "error", "reason": "base64_download_failed"}

                if "," in base64_str:
                    base64_str = base64_str.split(",", 1)[1]

                try:
                    img_bytes = base64.b64decode(base64_str)
                    logger.info(f"📷 [Imagem] Foto decodificada com sucesso: {len(img_bytes)} bytes.")
                except Exception as e:
                    logger.error(f"❌ [Imagem] Erro ao decodificar base64 da foto: {e}")
                    return {"status": "error", "reason": "base64_decode_error"}

                # Trava de segurança: rejeita imagens anômalas > 15 MB
                if len(img_bytes) > MAX_PDF_SIZE_BYTES:
                    logger.warning(f"🚨 [Imagem] Foto rejeitada: {len(img_bytes)/(1024*1024):.2f} MB excede limite.")
                    return {"status": "error", "reason": "image_too_large"}

                # Análise Visual Local 100% Zero-Token (YOLO11n ONNX + Detector de Documentos)
                from src.ai_gateway.vision_local import vision_local_engine
                caption = info.get("caption") or info.get("text", "")
                vision_res = vision_local_engine.classify_image(image_bytes=img_bytes, caption=caption)

                # Monta representação textual para a Memória MUSA e Grafo
                formatted_text = f"📷 [Foto de {speaker_label}] {vision_res.summary}"
                detected_labels = [o.label for o in vision_res.detected_objects]
                if vision_res.is_document and "Nota Fiscal / Documento" not in detected_labels:
                    detected_labels.append("Nota Fiscal / Documento")

                msg_in = MessageCreate(
                    speaker=speaker_label,
                    raw_text=formatted_text,
                    revised_text=formatted_text,
                    meta_info={
                        "source": "whatsapp",
                        "message_type": "image",
                        "is_self_memo": is_self_memo,
                        "is_document": vision_res.is_document,
                        "detected_objects": detected_labels,
                        "vision_model": vision_res.model_name,
                        "inference_time_ms": vision_res.inference_time_ms,
                        "caption": caption,
                        "remoteJid": info["remote_jid"],
                        "pushName": info["push_name"],
                        "key_id": info["key_id"],
                        "bypass_ai": True,  # Zero-Token: dispensa chamada ao Gemini Extractor
                    },
                )
                saved_msg = await memory_repository.save_message(data=msg_in, db=db)

                # Conecta objetos detectados no Grafo de Conhecimento
                if saved_msg:
                    from src.memory.graph import knowledge_graph
                    for obj_label in detected_labels:
                        cat = "DOCUMENT" if "documento" in obj_label.lower() or "nota" in obj_label.lower() else (
                            "EQUIPMENT" if any(w in obj_label.lower() for w in ["caminhão", "veículo", "carro", "computador", "monitor", "silo"]) else "OTHER"
                        )
                        knowledge_graph.add_node(name=obj_label, category=cat)
                        knowledge_graph.add_edge(source=speaker_label, target=obj_label, relation="TRANSMITTED_PHOTO")

                # Notificação Push via ntfy se recente
                if not is_historic and getattr(settings, "NTFY_ENABLED", True):
                    contact_phone = sanitize_phone_number(info.get("remote_jid", ""))
                    try:
                        await ntfy_service.notify_image_processed(
                            speaker=speaker_label,
                            summary=vision_res.summary,
                            is_document=vision_res.is_document,
                            detected_objects=vision_res.detected_objects,
                            caption=caption,
                            contact_phone=contact_phone,
                            is_self_memo=is_self_memo,
                        )
                    except Exception as ntfy_err:
                        logger.warning(f"⚠️ Erro ao despachar notificação de imagem via ntfy: {ntfy_err}")

                return {
                    "status": "success",
                    "type": "image",
                    "summary": vision_res.summary,
                    "is_document": vision_res.is_document,
                    "detected_objects": detected_labels,
                    "inference_time_ms": vision_res.inference_time_ms,
                    "speaker": speaker_label,
                }

            # ===================== FLUXO DE TEXTO =====================
            if not raw_text:
                return {"status": "ignored", "reason": "empty_text"}

            # 1. Detecção de Pergunta para o Hermes Agent ('?', '/hermes', 'hermes,') - Apenas em Self-Memo ou mensagem do proprietário
            hermes_match = re.match(r"^(\?|/hermes|hermes,)\s*(.*)", raw_text, flags=re.IGNORECASE)
            is_owner = bool(
                info.get("from_me")
                or is_self_memo
                or is_owner_interaction(speaker=speaker_label, meta_info=info.get("raw_data"))
            )
            stripped_text = raw_text.strip().lower()

            # Atalhos diretos sem prefixo '?' para comando de status dos modelos
            is_models_cmd = (
                stripped_text in ["/modelos", "/status-ia", "/ia-status", "modelos", "modelos?"]
                or (
                    hermes_match is not None
                    and any(w in hermes_match.group(2).strip().lower() for w in ["modelo", "modelos", "status ia", "ia status", "provedor", "diagnostico ia"])
                )
            )

            if is_models_cmd and (is_self_memo or is_owner) and not is_historic:
                logger.info(f"🤖 Comando de diagnóstico de modelos viáveis recebido do proprietário: '{raw_text}'")
                from src.ai_gateway.model_registry import model_registry
                check_result = await model_registry.check_viable_models(probe_each=True)
                reply_text = format_viable_models_report(check_result)
                await self.send_text_message(number=settings.USER_PHONE_NUMBER, text=reply_text)
                return {
                    "status": "success",
                    "type": "hermes_models_check",
                    "result": check_result,
                }

            if hermes_match and (is_self_memo or is_owner) and not is_historic:
                query_str = hermes_match.group(2).strip()
                if not query_str:
                    query_str = "Quais são as tarefas pendentes mais recentes?"

                logger.info(f"🧠 Consulta interativa ao Hermes Agent recebida do proprietário ({speaker_label}): '{query_str}'")

                # Feedback visual imediato anti-vácuo: 'digitando...'
                await self.send_presence(number=settings.USER_PHONE_NUMBER, presence="composing")

                try:
                    answer_resp = await memory_repository.query_hermes_rag(
                        query=query_str,
                        top_k=5,
                        min_similarity=0.35,
                        db=db,
                    )
                    answer_text = answer_resp.answer

                    # Se a consulta for sobre tarefas, anexa bloco enriquecido com tarefas sinalizadas do Terpsícore
                    if any(w in query_str.lower() for w in ["tarefa", "tarefas", "pendencia", "pendência", "pendencias", "pendências", "fazer"]):
                        signaled_tasks = (
                            db.query(TaskRecord)
                            .filter(
                                TaskRecord.status == "PENDING",
                                (
                                    (TaskRecord.is_favorite == True)
                                    | (TaskRecord.is_epic == True)
                                    | (TaskRecord.is_idea == True)
                                    | (TaskRecord.priority.in_(["HIGH", "URGENT"]))
                                )
                            )
                            .order_by(TaskRecord.created_at.desc())
                            .limit(5)
                            .all()
                        )
                        if signaled_tasks:
                            task_lines = ["\n\n📋 *Tarefas Sinalizadas no Radar (Terpsícore):*"]
                            for st in signaled_tasks:
                                task_lines.append(format_terpsicore_task_verbose(st))
                            answer_text += "\n".join(task_lines)

                    # Envia resposta interativa EXCLUSIVAMENTE para o proprietário
                    await self.send_text_message(number=settings.USER_PHONE_NUMBER, text=answer_text)

                    return {
                        "status": "success",
                        "type": "hermes_query",
                        "query": query_str,
                        "answer": answer_text,
                    }
                except Exception as query_exc:
                    logger.error(f"❌ Erro ao processar consulta interativa do Hermes: {query_exc}", exc_info=True)
                    error_feedback = (
                        f"⚠️ *Hermes em Auto-Cura*\n\n"
                        f"Recebi sua pergunta: *\"{query_str[:80]}\"*,\n"
                        f"mas ocorreu uma oscilação temporária ao consultar a memória ({str(query_exc)[:60]}).\n\n"
                        f"O canal já está sendo reestabelecido pelo watchdog autônomo."
                    )
                    await self.send_text_message(number=settings.USER_PHONE_NUMBER, text=error_feedback)
                    return {
                        "status": "error",
                        "type": "hermes_query_error",
                        "error": str(query_exc),
                    }

            # 2. Detecção de Saudação / Phatic Bypass
            clean_t = re.sub(r"[^\w\s]", "", raw_text.lower()).strip()
            bypass_ai = (
                len(raw_text) <= 15
                or clean_t in TRIVIAL_GREETINGS
                or len(clean_t.split()) <= 2
            )

            # 3. Salva Mensagem de Texto na Memória e Grafo (SILENCIOSO: NUNCA envia mensagens de WhatsApp para texto comum)
            msg_in = MessageCreate(
                speaker=speaker_label,
                raw_text=raw_text,
                revised_text=raw_text,
                created_at=info.get("created_at"),
                meta_info={
                    "source": "whatsapp",
                    "message_type": "text",
                    "is_self_memo": is_self_memo,
                    "bypass_ai": bypass_ai,
                    "remoteJid": info["remote_jid"],
                    "pushName": info["push_name"],
                    "key_id": info["key_id"],
                },
            )
            saved_msg = await memory_repository.save_message(data=msg_in, db=db)

            # 4. Notificação Familiar Imediata via ntfy (se o remetente for da Família/Esposa)
            if not is_self_memo and not is_historic and getattr(settings, "NTFY_ENABLED", True):
                contact_phone = sanitize_phone_number(info.get("remote_jid", ""))
                contact_rec = None
                if contact_phone:
                    contact_rec = contact_service.get_contact_by_phone(contact_phone, db=db)
                if not contact_rec and info.get("push_name"):
                    contact_rec = contact_service.get_contact_by_name(info.get("push_name"), db=db)

                is_family, is_wife, relationship = contact_service.resolve_family_status(
                    contact=contact_rec,
                    speaker=info.get("push_name"),
                    phone=contact_phone,
                    db=db,
                )

                if is_family:
                    try:
                        sentiment_dict = None
                        if saved_msg:
                            sentiment_dict = {
                                "polarity": getattr(saved_msg, "sentiment", "NEUTRAL"),
                                "sentiment_score": getattr(saved_msg, "sentiment_score", 0.0),
                            }
                        tasks = []
                        if saved_msg:
                            tasks = db.query(TaskRecord).filter(TaskRecord.message_id == saved_msg.id).all()

                        await ntfy_service.notify_family_message(
                            speaker=info.get("push_name") or speaker_label,
                            text=raw_text,
                            message_type="text",
                            is_wife=is_wife,
                            relationship=relationship,
                            contact_phone=contact_phone,
                            sentiment=sentiment_dict,
                            tasks=tasks,
                        )
                    except Exception as ntfy_err:
                        logger.warning(f"⚠️ Erro ao despachar notificação familiar de texto via ntfy: {ntfy_err}")

            return {
                "status": "success",
                "type": "text",
                "is_self_memo": is_self_memo,
                "message_id": saved_msg.id if saved_msg else None,
                "bypass_ai": bypass_ai,
            }

        finally:
            if should_close:
                db.close()


whatsapp_service = WhatsAppService()
