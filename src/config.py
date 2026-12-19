"""Módulo de Configuração com Pydantic Settings."""

from typing import Literal, Optional
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configurações da aplicação Hermes Voice Memory."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Configurações Gerais
    ENVIRONMENT: str = "development"
    LOG_LEVEL: str = "INFO"
    API_TITLE: str = "Hermes Voice Memory API"
    API_VERSION: str = "0.2.0"

    # AI Gateway (Otimizado para Menor Pegada de Tokens com Gemini 3.5 Flash-Lite)
    AI_PROVIDER: Literal["gemini", "openrouter", "mock"] = "gemini"
    AI_DEFAULT_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_API_KEY: str = ""
    OPENROUTER_API_KEY: str = ""

    # Model Router
    MODEL_REVISE: str = "gemini-3.5-flash-lite"
    MODEL_EXTRACT: str = "gemini-3.5-flash-lite"
    MODEL_SUMMARIZE: str = "gemini-3.5-flash-lite"
    MODEL_WEEKLY: str = "gemini-3.5-flash-lite"

    AI_LOG_PROMPTS: bool = False
    AI_LOG_RESPONSES: bool = False

    # Speech-to-Text (Google AI Studio / Gemini como padrão leve; Whisper local opcional)
    TRANSCRIBER_ENGINE: Literal["gemini", "whisper"] = "gemini"
    GEMINI_AUDIO_MODEL: str = "auto"  # 'auto' descobre *transcribe* -> flash-lite-latest dinamicamente
    GEMINI_AUDIO_MIN_BYTES: int = 8192  # Fallback caso webhook não informe duração
    GEMINI_AUDIO_MIN_SECONDS: int = 5  # Descarta áudios curtos/triviais antes de baixar ou chamar API
    GEMINI_AUDIO_MAX_SECONDS: int = 600  # Proteção contra áudios gigantes (>10 min)
    GEMINI_FREE_TIER_ONLY: bool = True  # Trava local para respeitar limites gratuitos
    GEMINI_FREE_TIER_MAX_RPD: int = 100  # Teto diário conservador de requisições STT
    GEMINI_MONTHLY_BUDGET_USD: float = 100.0  # Crédito mensal configurado (ex.: conta Pro)
    GEMINI_AUDIO_INPUT_COST_PER_1M: float = 0.30  # USD / 1M tokens de entrada (estimativa)
    GEMINI_OUTPUT_COST_PER_1M: float = 0.40  # USD / 1M tokens de saída (estimativa)
    GEMINI_USAGE_PATH: str = "data/gemini_usage.json"

    WHISPER_MODEL: str = "base"
    WHISPER_DEVICE: str = "cpu"
    WHISPER_COMPUTE_TYPE: str = "int8"
    WHISPER_MAX_CONCURRENCY: int = 1
    WHISPER_CPU_THREADS: int = 1
    WHISPER_BEAM_SIZE: int = 1
    WHISPER_IDLE_UNLOAD_SECONDS: int = 30  # Descarrega rapidamente para liberar RAM na VPS

    # Banco de dados e Persistência
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = "hermes_voice_memory"
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = "postgres_dev_password"
    DATABASE_URL: str = ""

    # Embeddings & Busca Vetorial
    EMBEDDING_PROVIDER: Literal["local", "onnx", "gemini", "openrouter", "mock"] = "local"
    EMBEDDING_MODEL: str = "bge-micro-v2"
    LOCAL_EMBEDDING_MODEL_PATH: str = "models/bge-micro-v2.onnx"
    LOCAL_EMBEDDING_DIMENSION: int = 768

    # Grafo de Conhecimento e Dicionário Léxico
    DATA_DIR: str = "data"
    GRAPH_PERSISTENCE_PATH: str = "data/hermes_graph.json"
    DICTIONARY_PERSISTENCE_PATH: str = "data/lexical_dictionary.json"

    # WhatsApp / Evolution API & n8n
    N8N_WEBHOOK_URL: str = "http://localhost:5678/webhook/voice-received"
    WHATSAPP_API_TOKEN: str = "8c114ae397eb273edfe82e05728be8b4e17cc25649d7e26df40c438c67c368b0"
    EVOLUTION_API_URL: str = "http://hermes-evolution-api:8080"
    EVOLUTION_API_KEY: str = "8c114ae397eb273edfe82e05728be8b4e17cc25649d7e26df40c438c67c368b0"
    EVOLUTION_INSTANCE: str = "hermes"
    EVOLUTION_PROXY_URL: Optional[str] = None

    # Usuário Proprietário / Identificação
    USER_PHONE_NUMBER: str = "554497604925"
    USER_NAME: str = "Bruno"
    USER_ALIASES: str = "Bruno,user,eu,me,admin,554497604925,5544979604925"

    # Regras de Bypass de IA & Grupos
    IGNORE_GROUP_MESSAGES: bool = True
    AI_BYPASS_CHAR_THRESHOLD: int = 15
    AI_BYPASS_WORD_THRESHOLD: int = 3
    AI_BYPASS_PHRASES: str = "bom dia,boa tarde,boa noite,oi,olá,ola,ok,beleza,valeu,obrigado,obrigada,meu nome,sim,não,nao,tchau,ate mais,até mais,opa,oi bruno,ola bruno,olá bruno,bom dia bruno,boa tarde bruno,boa noite bruno,tudo bem,tudo certo,tudo bom,fala bruno,beleza bruno,valeu obrigado,ok obrigado,ok valeu,ta bom,tá bom,certo,combinado,blz"

    # Threshold de Resumo Executivo em Calíope (Voz & Transcrições)
    CALIOPE_SUMMARY_MIN_CHARS: int = 250
    CALIOPE_MAX_AUDIO_MESSAGES: int = 30

    # Retenção & Pruning Diário (Evolution API + Anexos por Persona)
    SCHEDULER_ENABLED: bool = True
    EVOLUTION_PRUNE_DAYS: int = 30
    EVOLUTION_IMAGE_PRUNE_HOURS: int = 24
    ATTACHMENTS_DIR: str = "data/attachments"

    # Terpsícore: visibilidade de tarefas novas e envelhecimento automático do backlog (0 tokens)
    TASK_RECENT_WINDOW_HOURS: int = 48
    TASK_AUTO_VAULT_DAYS: int = 21

    # Governança de RPD (Requests Per Day) & Revisão de Voz
    AUDIO_REVISE_BYPASS_CHARS: int = 160
    AI_SINGLE_PASS_EXTRACTION: bool = True

    # Threshold de Peso / Influência para Análise de Sentimento (Default 0.70: Executivos, Família, Cooperados, Favoritos)
    SENTIMENT_WEIGHT_THRESHOLD: float = 0.70

    # Autenticação do Dashboard Web
    DASHBOARD_PASSWORD: str = "blurbang"
    DASHBOARD_AUTH_ENABLED: bool = True
    DASHBOARD_SESSION_SECRET: str = "whisperzap_secret_session_key_2026"

    # Notificações Push via ntfy (Substitui spam de WhatsApp para verbosidade alta)
    NTFY_ENABLED: bool = True
    NTFY_URL: str = "https://ntfy.sh"
    NTFY_TOPIC: str = "bruno-casa-dallas"
    NTFY_FAMILY_TOPIC: str = "EEpT9fCTfBkjC4bg"
    NTFY_INCLUDE_RAW_STT: bool = False
    NOTIFY_VIA_WHATSAPP: bool = False
    TELEGRAM_ENABLED: bool = False
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""

    # Orquestração JEV (Judge - Evaluator - Verifier)
    JEV_ENABLED: bool = True
    JEV_ENGINE: str = "hybrid"
    JEV_CONFIDENCE_THRESHOLD: float = 0.75

    @property
    def ntfy_general_topic(self) -> str:
        """Retorna o slug limpo do tópico geral de notificações (ex: 'bruno-casa-dallas')."""
        raw = (self.NTFY_TOPIC or "bruno-casa-dallas").strip()
        return raw.rstrip("/").split("/")[-1]

    @property
    def ntfy_family_topic(self) -> str:
        """Retorna o slug limpo do tópico de notificações da família (ex: 'EEpT9fCTfBkjC4bg')."""
        raw = (self.NTFY_FAMILY_TOPIC or "EEpT9fCTfBkjC4bg").strip()
        return raw.rstrip("/").split("/")[-1]


settings = Settings()


def mask_token(token: str) -> str:
    """Retorna o token mascarado para auditoria e logs seguros (ex: 'AIza...4xQ')."""
    if not token or not isinstance(token, str):
        return "NOT_CONFIGURED"
    clean = token.strip()
    if len(clean) <= 8 or clean.startswith("sua_chave"):
        return "NOT_CONFIGURED"
    return f"{clean[:4]}...{clean[-4:]}"

