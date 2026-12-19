"""Rastreador leve de uso e orçamento mensal do Google AI Studio (Gemini).

A API REST pública da `GEMINI_API_KEY` não expõe saldo de créditos/faturamento em USD.
Este módulo captura o `usageMetadata` retornado em cada chamada `generateContent`,
estima o custo mensal em USD com base em tarifas configuráveis via `.env` e aplica
uma trava de orçamento (budget guard) para proteger os créditos mensais (ex.: $100).
"""

import json
import logging
import os
from datetime import datetime, timezone
from threading import Lock
from typing import Any, Dict

from src.config import settings

logger = logging.getLogger(__name__)

GOOGLE_AI_STUDIO_USAGE_URL = "https://aistudio.google.com/usage"
GOOGLE_CLOUD_BILLING_URL = "https://console.cloud.google.com/billing"


def _current_month_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _current_day_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _empty_month_bucket(month: str) -> Dict[str, Any]:
    return {
        "month": month,
        "requests": 0,
        "audios_transcribed": 0,
        "audios_skipped_filter": 0,
        "audios_blocked_budget": 0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "by_day_requests": {},
        "by_model": {},
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


class GeminiUsageTracker:
    """Persistência leve em JSON (thread-safe) para acompanhar consumo mensal do Gemini."""

    def __init__(self, path: str | None = None):
        self._path = path
        self._lock = Lock()

    @property
    def storage_path(self) -> str:
        return self._path or getattr(settings, "GEMINI_USAGE_PATH", "data/gemini_usage.json")

    def _load(self) -> Dict[str, Any]:
        path = self.storage_path
        if not os.path.exists(path):
            return {"months": {}}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("months"), dict):
                return data
        except Exception as exc:
            logger.warning(f"Aviso ao ler arquivo de uso Gemini ({path}): {exc}")
        return {"months": {}}

    def _save(self, data: Dict[str, Any]) -> None:
        path = self.storage_path
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)

    def _estimate_cost(self, prompt_tokens: int, output_tokens: int) -> float:
        in_rate = float(getattr(settings, "GEMINI_AUDIO_INPUT_COST_PER_1M", 0.30) or 0.0)
        out_rate = float(getattr(settings, "GEMINI_OUTPUT_COST_PER_1M", 0.40) or 0.0)
        return (prompt_tokens / 1_000_000.0) * in_rate + (output_tokens / 1_000_000.0) * out_rate

    def record_usage(
        self,
        model: str,
        usage_metadata: Dict[str, Any] | None = None,
        is_audio: bool = False,
    ) -> Dict[str, Any]:
        """Registra tokens e custo estimado a partir do `usageMetadata` do Gemini."""
        meta = usage_metadata or {}
        prompt_tokens = int(meta.get("promptTokenCount") or 0)
        output_tokens = int(meta.get("candidatesTokenCount") or 0)
        total_tokens = int(meta.get("totalTokenCount") or (prompt_tokens + output_tokens))
        cost_usd = self._estimate_cost(prompt_tokens, output_tokens)

        month = _current_month_key()
        day = _current_day_key()
        with self._lock:
            data = self._load()
            bucket = data["months"].setdefault(month, _empty_month_bucket(month))
            bucket["requests"] += 1
            by_day = bucket.setdefault("by_day_requests", {})
            by_day[day] = int(by_day.get(day, 0)) + 1
            if is_audio:
                bucket["audios_transcribed"] += 1
            bucket["prompt_tokens"] += prompt_tokens
            bucket["output_tokens"] += output_tokens
            bucket["total_tokens"] += total_tokens
            bucket["estimated_cost_usd"] = round(float(bucket["estimated_cost_usd"]) + cost_usd, 6)

            by_model = bucket.setdefault("by_model", {})
            m_entry = by_model.setdefault(
                model,
                {"requests": 0, "prompt_tokens": 0, "output_tokens": 0, "estimated_cost_usd": 0.0},
            )
            m_entry["requests"] += 1
            m_entry["prompt_tokens"] += prompt_tokens
            m_entry["output_tokens"] += output_tokens
            m_entry["estimated_cost_usd"] = round(float(m_entry["estimated_cost_usd"]) + cost_usd, 6)
            bucket["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._save(data)
            return dict(bucket)

    def record_skipped_audio(self, reason: str = "filter") -> None:
        """Contabiliza áudios ignorados pelo filtro de relevância ou bloqueados por orçamento."""
        month = _current_month_key()
        field = "audios_blocked_budget" if reason == "budget" else "audios_skipped_filter"
        with self._lock:
            data = self._load()
            bucket = data["months"].setdefault(month, _empty_month_bucket(month))
            bucket[field] = int(bucket.get(field, 0)) + 1
            bucket["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._save(data)

    def get_monthly_report(self, month: str | None = None) -> Dict[str, Any]:
        """Retorna relatório consolidado do mês atual vs. orçamento configurado."""
        target_month = month or _current_month_key()
        budget_usd = float(getattr(settings, "GEMINI_MONTHLY_BUDGET_USD", 100.0) or 0.0)

        with self._lock:
            data = self._load()
            bucket = dict(data["months"].get(target_month) or _empty_month_bucket(target_month))

        spent = float(bucket.get("estimated_cost_usd", 0.0))
        remaining = round(max(budget_usd - spent, 0.0), 4) if budget_usd > 0 else 0.0
        pct_used = round((spent / budget_usd) * 100.0, 2) if budget_usd > 0 else 0.0
        today_key = _current_day_key()
        today_requests = int((bucket.get("by_day_requests") or {}).get(today_key, 0))
        max_rpd = int(getattr(settings, "GEMINI_FREE_TIER_MAX_RPD", 100) or 0)
        free_tier_only = bool(getattr(settings, "GEMINI_FREE_TIER_ONLY", True))
        try:
            from src.web.audio_settings import get_audio_settings
            dyn = get_audio_settings()
            max_rpd = int(dyn.get("max_rpd", max_rpd))
            free_tier_only = bool(dyn.get("free_tier_only", free_tier_only))
        except Exception:
            pass

        return {
            **bucket,
            "free_tier_only": free_tier_only,
            "requests_today": today_requests,
            "max_rpd": max_rpd,
            "within_daily_quota": (not free_tier_only) or (max_rpd <= 0) or (today_requests < max_rpd),
            "budget_usd": round(budget_usd, 2),
            "estimated_cost_usd": round(spent, 4),
            "estimated_remaining_usd": remaining,
            "budget_used_percent": pct_used,
            "within_budget": (budget_usd <= 0) or (spent < budget_usd),
            "pricing_basis": {
                "audio_input_per_1m_tokens_usd": float(getattr(settings, "GEMINI_AUDIO_INPUT_COST_PER_1M", 0.30)),
                "output_per_1m_tokens_usd": float(getattr(settings, "GEMINI_OUTPUT_COST_PER_1M", 0.40)),
            },
            "note": (
                "Estimativa local baseada em usageMetadata retornado pela API. "
                "A GEMINI_API_KEY não expõe saldo oficial de créditos/billing; "
                "consulte o valor exato nos links abaixo."
            ),
            "official_dashboards": {
                "ai_studio_usage": GOOGLE_AI_STUDIO_USAGE_URL,
                "cloud_billing": GOOGLE_CLOUD_BILLING_URL,
            },
        }

    def is_within_budget(self) -> bool:
        """Retorna True se o consumo está dentro do teto diário (free tier) e do orçamento mensal."""
        report = self.get_monthly_report()
        if not report["within_daily_quota"]:
            return False
        budget_usd = float(getattr(settings, "GEMINI_MONTHLY_BUDGET_USD", 100.0) or 0.0)
        if budget_usd <= 0:
            return True
        return float(report["estimated_cost_usd"]) < budget_usd


gemini_usage_tracker = GeminiUsageTracker()
