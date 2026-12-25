"""
Orquestra: verificação de cache → pesquisa no Med-Search → persistência no DB.
"""

import time
from typing import Any

import structlog

from resusbot.cache.query_cache import (
    get_cached_response,
    get_cached_response_fallback,
    normalize_query,
    set_cached_response,
)
from resusbot.config import settings
from resusbot.tools.med_search import MedSearchResult

log: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)


class ResearchService:
    async def handle(
        self, query: str, telegram_id: int, username: str | None = None
    ) -> dict[str, Any]:
        """
        Processa uma query de pesquisa.

        Fluxo:
        0. Gate de créditos — bloqueia se sem saldo
        1. Normaliza query e verifica cache (Redis → SQLite fallback)
        2. Cache hit: retorna resposta salva; consome crédito se billable
        3. Cache miss: pesquisa no Med-Search, persiste artigos, grava cache, consome crédito se billable
        """
        from resusbot.db.session import get_session_context
        from resusbot.services import credits_service

        start = time.monotonic()
        normalized = normalize_query(query)

        # Upsert user
        user_id = await self._upsert_user(telegram_id, username)

        # Gate de créditos
        if user_id:
            async with get_session_context() as session:
                if not await credits_service.has_credits(session, user_id):
                    return {
                        "error": "insufficient_credits",
                        "response": (
                            "💳 Você não tem créditos disponíveis.\n\n"
                            f"Sua cota gratuita ({settings.free_monthly_credits}/mês) "
                            "foi consumida e seu saldo está em zero.\n\n"
                            "Use /planos para adquirir mais créditos."
                        ),
                        "cache_hit": False,
                        "articles_count": 0,
                        "article_ids": [],
                    }

        # Cache check
        cached = await get_cached_response(query)
        if cached is None:
            cached = await get_cached_response_fallback(query)

        if cached is not None:
            latency = int((time.monotonic() - start) * 1000)
            payload = {**cached, "cache_hit": True, "latency_ms": latency}
            search_log_id = await self._log_search(
                user_id=user_id,
                query_raw=query,
                query_normalized=normalized,
                cache_hit=True,
                articles_returned=payload.get("articles_count", 0),
                latency_ms=latency,
                article_ids=payload.get("article_ids", []),
            )
            await self._maybe_consume_credit(user_id, payload, search_log_id)
            await self._maybe_warn_low_credits(telegram_id, user_id)
            return payload

        # Import tardio: carregar o Agno leva segundos e não é necessário para cache hits
        from resusbot.workflows.research_workflow import run_research

        result = await run_research(query)
        latency = int((time.monotonic() - start) * 1000)

        article_ids, has_pdf = await self._persist_articles(result.articles)

        payload = {
            "response": result.text,
            "cache_hit": False,
            "latency_ms": latency,
            "articles_count": len(article_ids),
            "article_ids": article_ids,
            "has_pdf": has_pdf,
        }

        # Falha não vai para o cache: senão uma queda de um minuto valeria por dias.
        if not result.failed:
            await set_cached_response(query, payload, partial=result.partial)
        search_log_id = await self._log_search(
            user_id=user_id,
            query_raw=query,
            query_normalized=normalized,
            cache_hit=False,
            articles_returned=len(article_ids),
            latency_ms=latency,
            article_ids=article_ids,
        )
        await self._maybe_consume_credit(user_id, payload, search_log_id)
        await self._maybe_warn_low_credits(telegram_id, user_id)
        return payload

    async def _maybe_warn_low_credits(self, telegram_id: int, user_id: int) -> None:
        """Avisa o usuário via Telegram quando restar ≤ 3 créditos pagos."""
        if not user_id:
            return
        try:
            from resusbot.db.session import get_session_context
            from resusbot.services import credits_service

            async with get_session_context() as session:
                info = await credits_service.check_balance(session, user_id)
            # Avisa só quando balance pago (não quota) estiver baixo
            if 0 < info.balance <= 3:
                from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
                from telegram.constants import ParseMode

                from resusbot.config import settings

                if not settings.telegram_bot_token:
                    return
                kb = InlineKeyboardMarkup(
                    [[InlineKeyboardButton("💳 Ver planos", callback_data="plan:list")]]
                )
                bot = Bot(token=settings.telegram_bot_token)
                await bot.send_message(
                    chat_id=telegram_id,
                    text=f"⚠️ Você tem apenas `{info.balance}` crédito\\(s\\) restante\\(s\\)\\!\n\nUse /planos para recarregar antes que acabem\\.",
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=kb,
                )
        except Exception as e:
            log.debug("low_credits_warn_error", error=str(e))

    async def _maybe_consume_credit(
        self, user_id: int, payload: dict[str, Any], search_log_id: int | None
    ) -> None:
        """Consome 1 crédito se o payload for billable (regra de cobrança 'no sucesso')."""
        if not user_id:
            return
        from resusbot.db.session import get_session_context
        from resusbot.services import credits_service

        if not credits_service.is_billable(payload):
            log.info("not_billable_skip", user_id=user_id, articles=payload.get("articles_count"))
            return

        try:
            async with get_session_context() as session:
                await credits_service.consume(session, user_id, search_log_id)
        except Exception as e:
            log.warning("consume_error", user_id=user_id, error=str(e))

    async def _persist_articles(self, articles: list[MedSearchResult]) -> tuple[list[int], bool]:
        """
        Persiste as fontes que têm DOI (chave do catálogo).
        Retorna (article_ids, has_pdf), com has_pdf verdadeiro só se um artigo salvo tem PDF aberto.
        """
        from resusbot.db.session import get_session_context
        from resusbot.services.category_classifier import classify_article
        from resusbot.services.dedup_service import upsert_article_safe

        article_ids: list[int] = []
        has_pdf = False
        for article in articles:
            if not article.doi:
                continue
            data: dict[str, Any] = {
                "doi": article.doi,
                "title": article.title,
                "authors_json": [article.authors] if article.authors else None,
                "journal": article.journal,
                "year": article.year,
                "citations": article.citation_count,
                "metadata_json": {
                    "pmid": article.pmid,
                    "evidence_tier": article.evidence_tier,
                    "study_type": article.study_type,
                },
            }
            if article.oa_pdf_url:
                data["pdf_url"] = article.oa_pdf_url
                data["oa_status"] = "open"
            data["category_id"] = classify_article(data)
            try:
                async with get_session_context() as session:
                    article_id = await upsert_article_safe(session, data)
            except Exception as e:
                log.warning("persist_article_error", error=str(e))
                continue
            if article_id and article_id not in article_ids:
                article_ids.append(article_id)
                has_pdf = has_pdf or bool(article.oa_pdf_url)
        return article_ids, has_pdf

    async def _upsert_user(self, telegram_id: int, username: str | None) -> int:
        try:
            from resusbot.db.repository import upsert_user
            from resusbot.db.session import get_session_context

            async with get_session_context() as session:
                user = await upsert_user(session, telegram_id, username)
                return user.id
        except Exception as e:
            log.warning("upsert_user_error", error=str(e))
            return 0

    async def _log_search(self, **kwargs: Any) -> int | None:
        try:
            from resusbot.db.repository import log_search
            from resusbot.db.session import get_session_context

            async with get_session_context() as session:
                entry = await log_search(session, **kwargs)
                return entry.id
        except Exception as e:
            log.warning("log_search_error", error=str(e))
            return None


research_service = ResearchService()
