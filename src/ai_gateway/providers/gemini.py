"""Provedor Google Gemini para o AI Gateway."""

import logging
from typing import Any
import httpx
from src.ai_gateway.providers.base import BaseLLMProvider

logger = logging.getLogger(__name__)


class GeminiProvider(BaseLLMProvider):
    """Provedor de LLM utilizando a API do Google Gemini."""

    BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

    def __init__(self, api_key: str, model_name: str = "gemini-3.1-flash-lite"):
        self.api_key = api_key
        self.model_name = model_name
        self.base_url = "https://generativelanguage.googleapis.com/v1beta/models"

    @property
    def provider_name(self) -> str:
        return "gemini"

    def _get_api_model_name(self, name: str) -> str:
        """Mapeia nomes de modelo para as tags ativas suportadas na API pública do Gemini."""
        n = (name or "").lower().strip()
        if not n:
            return "gemini-3.5-flash-lite"
        # Se for modelo legado ou descontinuado conhecido, mapeia para geração ativa suportada
        if "3.1-flash-lite" in n or "1.5-flash" in n or "1.5-pro" in n or "1.5" in n:
            return "gemini-3.5-flash-lite"
        if "2.5-flash" in n:
            return "gemini-2.5-flash"
        if "2.5-pro" in n:
            return "gemini-2.5-pro"
        # Se for um nome direto da API (ex: gemini-3.5-flash-lite, gemini-3.7-flash), usa direto
        return name.strip()

    async def generate_text(
        self,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float = 0.0,
        max_output_tokens: int | None = None,
    ) -> str:
        """Chama a API do Gemini para gerar resposta, com cascata automática de fallback."""
        if not self.api_key or self.api_key.startswith("sua_chave"):
            raise ValueError("GEMINI_API_KEY não configurada ou inválida.")

        from src.ai_gateway.model_registry import model_registry

        target_model = self._get_api_model_name(self.model_name)

        # 1. Fast-Path Circuit Breaker: se o modelo atual está em OPEN (degradado), pula imediatamente
        if not model_registry.circuit_breaker.is_available(target_model):
            viable_chain = model_registry.get_viable_fallback_chain(target_model)
            if viable_chain:
                logger.info(
                    f"⚡ [CircuitBreaker Fast-Path] Modelo '{target_model}' está em OPEN. "
                    f"Desviando requisição diretamente para '{viable_chain[0]}'."
                )
                target_model = viable_chain[0]

        url = f"{self.BASE_URL}/{target_model}:generateContent?key={self.api_key}"

        gen_config: dict[str, Any] = {
            "temperature": temperature,
        }
        if max_output_tokens:
            gen_config["maxOutputTokens"] = max_output_tokens

        payload = {
            "contents": [
                {
                    "parts": [{"text": prompt}]
                }
            ],
            "generationConfig": gen_config,
        }

        if system_instruction:
            payload["systemInstruction"] = {
                "parts": [{"text": system_instruction}]
            }

        async with httpx.AsyncClient(timeout=25.0) as client:
            try:
                response = await client.post(url, json=payload)
            except Exception as req_exc:
                logger.warning(f"Erro de rede ao chamar {target_model}: {req_exc}. Iniciando fallback...")
                response = None

            # Se teve sucesso imediato, avisa o Circuit Breaker
            if response is not None and response.status_code == 200:
                model_registry.circuit_breaker.report_success(target_model)
            else:
                # Se falhou com 503, 429, 404 ou erro de rede: aciona Circuit Breaker e auto-remedia
                status_code = response.status_code if response is not None else 504
                resp_snippet = response.text[:120] if response is not None else "Erro de rede"
                logger.warning(
                    f"⚠️ Modelo {target_model} falhou com status {status_code} ({resp_snippet}). "
                    "Notificando Circuit Breaker e acionando auto-remediação dinâmica..."
                )
                remediated_model = await model_registry.handle_runtime_failure(
                    failed_model=target_model,
                    task="revise",
                    status_code=status_code,
                )

                # Busca candidatos dinâmicos do pool descoberto
                fallback_candidates = [remediated_model] + [
                    m for m in model_registry.get_viable_fallback_chain(target_model)
                    if m != remediated_model
                ]

                for alt_model in fallback_candidates:
                    fallback_url = f"{self.BASE_URL}/{alt_model}:generateContent?key={self.api_key}"
                    try:
                        logger.info(f"🔄 Testando fallback no modelo dinâmico {alt_model}...")
                        fb_resp = await client.post(fallback_url, json=payload, timeout=25.0)
                        if fb_resp.status_code == 200:
                            logger.info(f"✅ Fallback bem-sucedido com o modelo {alt_model}!")
                            model_registry.circuit_breaker.report_success(alt_model)
                            response = fb_resp
                            break
                        else:
                            logger.warning(f"Fallback {alt_model} retornou status {fb_resp.status_code}: {fb_resp.text[:100]}")
                            model_registry.circuit_breaker.report_failure(alt_model, fb_resp.status_code)
                    except Exception as fb_exc:
                        logger.warning(f"Exceção no fallback {alt_model}: {fb_exc}")

            if response is None or response.status_code != 200:
                err_msg = f"Erro na API do Gemini: {response.status_code} - {response.text}" if response is not None else "Todas as tentativas de fallback dinâmico falharam"
                logger.error(err_msg)
                if response is not None:
                    response.raise_for_status()
                raise RuntimeError(err_msg)

            data = response.json()
            try:
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                return text
            except (KeyError, IndexError) as exc:
                logger.error(f"Formato inesperado na resposta do Gemini: {data}")
                raise ValueError("Resposta vazia ou inválida retornada pelo Gemini.") from exc

    async def generate_from_inline_data(
        self,
        data_base64: str,
        mime_type: str,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float = 0.0,
        max_output_tokens: int | None = None,
        model_name: str | None = None,
        timeout: float = 60.0,
    ) -> str:
        """Envia dados binários codificados em base64 com prompt e system_instruction para o Gemini."""
        if not self.api_key or self.api_key.startswith("sua_chave"):
            raise ValueError("GEMINI_API_KEY não configurada ou inválida.")

        target_model = self._get_api_model_name(model_name or self.model_name)
        url = f"{self.BASE_URL}/{target_model}:generateContent?key={self.api_key}"

        gen_config: dict[str, Any] = {
            "temperature": temperature,
        }
        if max_output_tokens:
            gen_config["maxOutputTokens"] = max_output_tokens

        payload: dict[str, Any] = {
            "contents": [
                {
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": mime_type,
                                "data": data_base64,
                            }
                        },
                        {"text": prompt},
                    ]
                }
            ],
            "generationConfig": gen_config,
        }

        if system_instruction:
            payload["systemInstruction"] = {
                "parts": [{"text": system_instruction}]
            }

        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, json=payload)
            if response.status_code != 200:
                logger.warning(f"Erro na API Gemini ({target_model}): {response.status_code} - {response.text[:200]}")
                response.raise_for_status()

            data = response.json()
            usage_meta = data.get("usageMetadata") or {}
            try:
                from src.ai_gateway.gemini_usage import gemini_usage_tracker
                gemini_usage_tracker.record_usage(
                    model=target_model,
                    usage_metadata=usage_meta,
                    is_audio=mime_type.startswith("audio/"),
                )
            except Exception as track_exc:
                logger.debug(f"Aviso ao registrar telemetria Gemini: {track_exc}")
            try:
                return data["candidates"][0]["content"]["parts"][0]["text"].strip()
            except (KeyError, IndexError) as exc:
                logger.error(f"Formato inesperado na resposta do Gemini: {data}")
                raise ValueError("Resposta vazia ou inválida retornada pelo Gemini.") from exc

    async def transcribe_audio_base64(
        self,
        data_base64: str,
        mime_type: str = "audio/ogg",
        vocabulary_hint: str | None = None,
        model_name: str | None = None,
    ) -> str:
        """Transcreve áudio em base64 via Google AI Studio com seleção dinâmica e baixa pegada de tokens."""
        from src.ai_gateway.model_registry import model_registry

        prompt = "Transcreva fielmente em pt-BR. Retorne apenas o texto falado."
        if vocabulary_hint and vocabulary_hint.strip():
            prompt += f" Termos: {vocabulary_hint.strip()[:300]}."
        system_instruction = "Transcritor pt-BR. Saída: somente a transcrição exata."

        requested = (model_name or self.model_name or "auto").strip()
        if requested.lower() == "auto":
            candidates = await model_registry.resolve_audio_transcription_candidates(api_key=self.api_key)
        else:
            candidates = [requested] + [
                m for m in model_registry._DEFAULT_AUDIO_FALLBACK_CHAIN if m != requested
            ]

        last_err: Exception | None = None
        for candidate in candidates[:4]:
            # Modelos dedicados *transcribe* não aceitam systemInstruction (HTTP 400)
            use_sys = None if "transcribe" in candidate.lower() else system_instruction
            try:
                text = await self.generate_from_inline_data(
                    data_base64=data_base64,
                    mime_type=mime_type,
                    prompt=prompt,
                    system_instruction=use_sys,
                    temperature=0.0,
                    model_name=candidate,
                    timeout=60.0,
                )
                self.last_transcribed_model = candidate
                model_registry.circuit_breaker.report_success(candidate)
                return text
            except Exception as exc:
                last_err = exc
                status_code = getattr(getattr(exc, "response", None), "status_code", 500)
                model_registry.circuit_breaker.report_failure(candidate, status_code=status_code)
                logger.warning(f"⚠️ [Gemini STT] Modelo '{candidate}' falhou ({status_code}); tentando próximo fallback...")

        if last_err:
            raise last_err
        raise RuntimeError("Nenhum modelo Gemini disponível para transcrição de áudio.")

    async def generate_embedding(self, text: str) -> list[float]:
        """Gera embedding vetorial usando a API do Gemini (gemini-embedding-001 ou fallback)."""
        if not self.api_key or self.api_key.startswith("sua_chave"):
            return await super().generate_embedding(text)

        for model_cand in ["gemini-embedding-001", "gemini-embedding-2", "text-embedding-004"]:
            url = f"{self.BASE_URL}/{model_cand}:embedContent?key={self.api_key}"
            payload = {
                "model": f"models/{model_cand}",
                "content": {
                    "parts": [{"text": text}]
                },
                "outputDimensionality": 768,
            }

            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.post(url, json=payload)
                    if response.status_code == 200:
                        data = response.json()
                        values = data["embedding"]["values"]
                        if len(values) == 768:
                            return values
                        if len(values) > 768:
                            return values[:768]
                        # Se vier menor que 768 por algum motivo, completa com 0.0
                        return values + [0.0] * (768 - len(values))
                    logger.warning(f"Embedding model {model_cand} retornou status {response.status_code}: {response.text[:120]}")
            except Exception as e:
                logger.error(f"Exceção ao chamar embedding Gemini ({model_cand}): {e}")

        # Fallback determinístico
        fb = await super().generate_embedding(text)
        if len(fb) == 768:
            return fb
        if len(fb) > 768:
            return fb[:768]
        return fb + [0.0] * (768 - len(fb))

