"""Roteador Enxuto da Memória (Calíope — Últimas 30 Transcrições de Áudio & Saúde do Banco)."""

from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.config import settings
from src.memory.database import get_db

router = APIRouter(prefix="/api/v1/memory", tags=["Memória & Calíope (Áudios)"])


@router.get(
    "/health",
    summary="Verificação de integridade do banco PostgreSQL",
    tags=["memory", "health"],
)
async def memory_health_check(db: Session = Depends(get_db)):
    """Verifica a conectividade com o PostgreSQL e contagem enxuta de mensagens."""
    from src.memory.models import MessageRecord

    try:
        db.execute(text("SELECT 1"))
        total_msgs = db.query(MessageRecord).count()
        return {
            "status": "healthy",
            "database": "connected",
            "total_messages": total_msgs,
        }
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Erro no PostgreSQL: {exc}")


@router.get("/messages")
async def list_recent_messages(
    limit: int = Query(default=30, le=50),
    speaker: Optional[str] = Query(default=None, description="Filtrar por remetente"),
    search: Optional[str] = Query(default=None, description="Busca textual livre"),
    db: Session = Depends(get_db),
):
    """Lista as últimas transcrições de áudio de Calíope (padrão: últimas 30)."""
    from src.memory.models import MessageRecord

    max_limit = min(limit, int(getattr(settings, "CALIOPE_MAX_AUDIO_MESSAGES", 30) or 30))
    query = db.query(MessageRecord).filter(
        MessageRecord.audio_filename.isnot(None),
        (MessageRecord.revised_text != "") | (MessageRecord.raw_text != ""),
    )
    if speaker:
        query = query.filter(MessageRecord.speaker.ilike(f"%{speaker.strip()}%"))
    if search:
        search_term = f"%{search.strip()}%"
        query = query.filter(
            (MessageRecord.revised_text.ilike(search_term))
            | (MessageRecord.raw_text.ilike(search_term))
            | (MessageRecord.summary.ilike(search_term))
            | (MessageRecord.speaker.ilike(search_term))
        )

    records = query.order_by(MessageRecord.created_at.desc()).limit(max_limit).all()
    return [
        {
            "id": r.id,
            "speaker": r.speaker,
            "intent": r.intent or "NOTE",
            "summary": r.summary,
            "revised_text": r.revised_text,
            "raw_text": r.raw_text or r.revised_text,
            "audio_duration_s": r.audio_duration_s,
            "audio_filename": r.audio_filename,
            "meta_info": r.meta_info if isinstance(r.meta_info, dict) else {},
            "created_at": r.created_at.strftime("%d/%m/%Y %H:%M") if r.created_at else None,
            "created_at_iso": r.created_at.isoformat() if r.created_at else None,
        }
        for r in records
    ]


@router.delete("/messages/{message_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_message(message_id: str, db: Session = Depends(get_db)):
    """Exclui uma transcrição de áudio de Calíope."""
    from src.memory.models import MessageRecord

    msg = db.query(MessageRecord).filter(MessageRecord.id == message_id).first()
    if not msg:
        raise HTTPException(status_code=404, detail="Mensagem não encontrada")

    db.delete(msg)
    db.commit()
    return None


@router.get("/stats")
async def get_memory_stats(db: Session = Depends(get_db)):
    """Retorna estatísticas enxutas para Clio, Calíope e Polímnia (0 tokens, sem grafo)."""
    from src.contacts.models import ContactAttachmentRecord, ContactRecord
    from src.dictionary.service import dictionary_service
    from src.memory.models import MessageRecord

    total_audios = db.query(MessageRecord).filter(MessageRecord.audio_filename.isnot(None)).count()
    total_contacts = db.query(ContactRecord).count()
    total_attachments = db.query(ContactAttachmentRecord).count()
    total_terms = len(dictionary_service.list_terms())

    return {
        "total_messages": total_audios,
        "total_contacts": total_contacts,
        "total_attachments": total_attachments,
        "total_terms": total_terms,
        "tokens_saved": 0,
    }
