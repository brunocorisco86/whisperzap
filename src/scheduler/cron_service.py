"""Serviço de Agendamento Enxuto (Zero-Token).

Mantém exclusivamente:
1. Pruning diário às 03:30 BRT (Evolution API: imagens > 24h e histórico > 30 dias; Calíope: últimas 30 transcrições; webhook_keys > 30 dias).
2. Watchdog do Socket WhatsApp (Evolution API) a cada 5 minutos.
"""

import asyncio
import logging
from datetime import timedelta

from src.config import settings
from src.memory.timezone_utils import get_now_brt

logger = logging.getLogger(__name__)

_scheduler_task: asyncio.Task | None = None
_last_executed_hour: dict[str, str] = {}


def try_acquire_cron_lock(lock_key: str) -> bool:
    """Tenta adquirir trava atômica no PostgreSQL para evitar duplicidade."""
    from sqlalchemy.exc import IntegrityError
    from src.memory.database import SessionLocal
    from src.memory.models import CronLockRecord

    with SessionLocal() as db:
        try:
            lock = CronLockRecord(task_key=lock_key)
            db.add(lock)
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            return False
        except Exception as e:
            db.rollback()
            logger.warning(f"Erro ao tentar adquirir cron lock '{lock_key}': {e}")
            return True


async def _background_scheduler_loop():
    """Loop assíncrono leve (zero-token): pruning diário às 03:30 BRT e watchdog WhatsApp a cada 5 min."""
    logger.info("🕒 Hermes Scheduler Enxuto iniciado (Pruning 03:30 BRT + Watchdog Evolution 5m | 0 tokens).")

    while True:
        try:
            now = get_now_brt()
            today_str = now.strftime("%Y-%m-%d")
            hour = now.hour
            minute = now.minute

            # 1. Pruning Diário às 03:30 BRT (Evolution 30d + imagens 24h + Calíope 30 áudios + webhook_keys 30d)
            if hour == 3 and 30 <= minute < 35:
                key_prune = f"daily_prune_{today_str}"
                if _last_executed_hour.get("daily_prune") != key_prune and try_acquire_cron_lock(key_prune):
                    _last_executed_hour["daily_prune"] = key_prune
                    logger.info("🧹 [Cron 03:30] Iniciando pruning diário (Evolution 30d + imagens 24h + Calíope 30 áudios)...")
                    try:
                        from src.whatsapp.evolution_pruner import evolution_history_pruner
                        days = int(getattr(settings, "EVOLUTION_PRUNE_DAYS", 30) or 30)
                        img_h = int(getattr(settings, "EVOLUTION_IMAGE_PRUNE_HOURS", 24) or 24)
                        res = evolution_history_pruner.prune_history(days_to_keep=days, image_hours=img_h)
                        logger.info(f"✅ [Cron 03:30] Evolution Pruner: {res}")
                    except Exception as e:
                        logger.error(f"❌ [Cron 03:30] Erro no Evolution Pruner: {e}")

                    try:
                        from src.memory.database import SessionLocal
                        from src.memory.models import MessageRecord, WebhookKeyRecord

                        max_audios = int(getattr(settings, "CALIOPE_MAX_AUDIO_MESSAGES", 30) or 30)
                        cutoff_keys = now - timedelta(days=30)
                        with SessionLocal() as db:
                            # Remove mensagens triviais (curtas/saudações) antes de aplicar o limite de retenção
                            from src.web.audio_settings import is_trivial_transcription
                            all_msgs = db.query(MessageRecord.id, MessageRecord.revised_text, MessageRecord.raw_text).all()
                            trivial_ids = [
                                m_id for m_id, rev, raw in all_msgs
                                if is_trivial_transcription((rev or raw or "").strip())
                            ]
                            if trivial_ids:
                                db.query(MessageRecord).filter(MessageRecord.id.in_(trivial_ids)).delete(synchronize_session=False)

                            keep_ids = [
                                r[0]
                                for r in (
                                    db.query(MessageRecord.id)
                                    .filter(MessageRecord.audio_filename.isnot(None))
                                    .order_by(MessageRecord.created_at.desc())
                                    .limit(max_audios)
                                    .all()
                                )
                            ]
                            if keep_ids:
                                db.query(MessageRecord).filter(~MessageRecord.id.in_(keep_ids)).delete(synchronize_session=False)
                            db.query(WebhookKeyRecord).filter(WebhookKeyRecord.created_at < cutoff_keys).delete(synchronize_session=False)
                            db.commit()
                        logger.info(
                            f"✅ [Cron 03:30] Calíope podada ({len(trivial_ids)} triviais removidas; "
                            f"limite {max_audios} áudios mais recentes)."
                        )
                    except Exception as e:
                        logger.error(f"❌ [Cron 03:30] Erro ao podar Calíope/webhook_keys: {e}")

            # 2. Watchdog do Socket WhatsApp + Staleness/Fila Evolution API a cada 5 minutos
            if minute % 5 == 0:
                key = f"wa_watchdog_{today_str}_{hour}_{minute}"
                if _last_executed_hour.get("wa_watchdog") != key:
                    _last_executed_hour["wa_watchdog"] = key
                    try:
                        from src.whatsapp.service import whatsapp_service
                        health = await whatsapp_service.check_socket_health()
                        if not health.get("healthy") and not health.get("auto_healed"):
                            from src.notifications import ntfy_service
                            await ntfy_service.notify_system_event(
                                title="WhatsApp Watchdog: atenção",
                                details=f"Socket da Evolution API instável: {health}",
                                level="WARNING",
                            )

                        # Checa atraso da fila (última mensagem recebida na Evolution API)
                        import time as _time
                        from sqlalchemy import create_engine, text as _sql_text
                        from src.whatsapp.evolution_pruner import evolution_history_pruner

                        eng = create_engine(evolution_history_pruner.get_evolution_db_url())
                        try:
                            with eng.connect() as conn:
                                latest_ts = conn.execute(
                                    _sql_text('SELECT max("messageTimestamp") FROM evolution_api."Message"')
                                ).scalar()
                        finally:
                            eng.dispose()

                        if latest_ts:
                            age_s = int(max(0, _time.time() - float(latest_ts)))
                            logger.info(f"🩺 [Watchdog Evolution] state={health.get('state')} | última msg há {age_s}s.")
                            if age_s > 7200:
                                alert_bucket = f"stale_{today_str}_{hour // 2}"
                                if _last_executed_hour.get("wa_stale_alert") != alert_bucket:
                                    _last_executed_hour["wa_stale_alert"] = alert_bucket
                                    logger.warning(f"⚠️ [Watchdog Evolution] Fila/sessão sem mensagens novas há {age_s // 60} min.")
                                    from src.notifications import ntfy_service
                                    await ntfy_service.notify_system_event(
                                        title="WhatsApp Watchdog: sessão sem sincronia",
                                        details=(
                                            f"Última mensagem na Evolution API há {age_s // 60} min. "
                                            "Se o problema persistir, use 'Desconectar e Gerar Novo QR Code' em /mnemosine/whatsapp-qr."
                                        ),
                                        level="WARNING",
                                    )
                    except Exception as e:
                        logger.debug(f"Aviso no watchdog do WhatsApp Evolution API: {e}")

        except Exception as exc:
            logger.error(f"Aviso no loop do Background Scheduler: {exc}")

        await asyncio.sleep(30)


def start_scheduler():
    """Inicia a task do scheduler enxuto em background se habilitado."""
    global _scheduler_task
    if not getattr(settings, "SCHEDULER_ENABLED", True):
        logger.info("⏸️ Background Scheduler desabilitado via SCHEDULER_ENABLED=false.")
        return
    if _scheduler_task is None or _scheduler_task.done():
        _scheduler_task = asyncio.create_task(_background_scheduler_loop())


def stop_scheduler():
    """Para a task do scheduler."""
    global _scheduler_task
    if _scheduler_task and not _scheduler_task.done():
        _scheduler_task.cancel()
        _scheduler_task = None
