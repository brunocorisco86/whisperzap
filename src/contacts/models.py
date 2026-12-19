"""Modelo de Banco de Dados para Contatos e Papéis."""

from datetime import datetime, timezone
from sqlalchemy import JSON, Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text
from src.memory.models import Base


def utc_now():
    return datetime.now(timezone.utc)


class ContactRecord(Base):
    """Tabela de contatos, papéis hierárquicos e vínculos organizacionais."""

    __tablename__ = "contacts"

    id = Column(String(36), primary_key=True)
    phone_number = Column(String(50), nullable=True, index=True)
    name = Column(String(150), nullable=False, index=True)
    nickname = Column(String(100), nullable=True)
    role = Column(String(50), default="UNKNOWN", index=True)
    company = Column(String(150), nullable=True, index=True)
    projects_json = Column(JSON, default=list)  # Lista de strings com projetos vinculados
    avatar_url = Column(String(500), nullable=True)  # URL da foto de perfil do WhatsApp
    custom_weight = Column(Float, nullable=True)
    is_favorite = Column(Boolean, default=False, nullable=False, index=True)
    can_generate_tasks = Column(Boolean, default=False, nullable=False, index=True)
    transcribe_audio = Column(Boolean, default=False, nullable=False, index=True)  # Allowlist estrita de transcrição STT
    notes = Column(Text, nullable=True)
    last_interaction_at = Column(DateTime, nullable=True, index=True)  # Data/hora da última mensagem/interação
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)


class ContactAttachmentRecord(Base):
    """Banco de anexos/documentos por persona (PDFs, planilhas, documentos) para resgate posterior."""

    __tablename__ = "contact_attachments"

    id = Column(String(36), primary_key=True)
    contact_id = Column(String(36), ForeignKey("contacts.id", ondelete="CASCADE"), nullable=False, index=True)
    phone_number = Column(String(50), nullable=True, index=True)
    filename = Column(String(255), nullable=False)
    mime_type = Column(String(120), nullable=True)
    file_size = Column(Integer, default=0, nullable=False)
    storage_path = Column(String(500), nullable=False)
    extracted_preview = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utc_now, index=True)
