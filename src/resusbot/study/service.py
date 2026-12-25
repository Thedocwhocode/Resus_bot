"""
Fachada do pipeline de estudo para os canais (Telegram e WhatsApp).

O Med-Search Gateway é a fonte principal. Os PDFs próprios (RAG) são um complemento opcional: se não
estiverem configurados ou falharem ao carregar, o estudo segue só com o gateway.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import structlog

from resusbot.config import settings

if TYPE_CHECKING:
    from resusbot.rag.retrieval import MedicalRAGRetriever

log: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)


class StudyService:
    """High-level facade for the Study Pipeline used by the chat handlers."""

    def __init__(self) -> None:
        self._retriever: MedicalRAGRetriever | None = None
        self._rag_tried = False
        self._rag_lock = asyncio.Lock()

    async def _get_retriever(self) -> MedicalRAGRetriever | None:
        """PDFs próprios, carregados uma vez só; None quando não há ou quando falharam."""
        if not settings.rag_corpus_dir or not settings.rag_persist_dir:
            return None
        async with self._rag_lock:
            if not self._rag_tried:
                self._rag_tried = True
                try:
                    # CPU-bound (carrega modelo, pode indexar PDFs)
                    self._retriever = await asyncio.to_thread(self._load_corpus)
                except Exception:
                    log.exception("study_rag_init_error", fallback="med_search_only")
        return self._retriever

    def _load_corpus(self) -> MedicalRAGRetriever | None:
        from resusbot.rag.indexing import MedicalIndexer
        from resusbot.rag.retrieval import MedicalRAGRetriever

        indexer = MedicalIndexer(persist_dir=settings.rag_persist_dir)
        if indexer.collection_count == 0:
            from resusbot.rag.ingestion import MedicalCorpusIngester

            log.info("study_rag_first_run_ingesting", corpus_dir=settings.rag_corpus_dir)
            docs = MedicalCorpusIngester(corpus_dir=settings.rag_corpus_dir).ingest_corpus()
            if not docs:
                log.warning("study_rag_empty_corpus", corpus_dir=settings.rag_corpus_dir)
                return None
            indexer.build_index(docs)

        retriever = MedicalRAGRetriever(index=indexer.load_index())
        log.info("study_rag_ready", chunks=indexer.collection_count)
        return retriever

    async def handle(
        self,
        query: str,
        telegram_id: int,
        mode_override: str | None = None,
    ) -> dict[str, Any]:
        """
        Process a study request and return a dict with:
          - response: str or PedagogicalResponse
          - error: str | None
          - mode: str
        """
        if not settings.deepseek_api_key:
            return {
                "response": "DEEPSEEK_API_KEY não configurada. Configure e reinicie.",
                "error": "missing_config",
                "mode": "unknown",
            }

        from resusbot.study.workflow import NoContextError, UnidentifiedCaseError, run_study

        log.info("study_request", telegram_id=telegram_id, query_len=len(query))
        try:
            lesson = await run_study(query, mode_override, await self._get_retriever())
        except UnidentifiedCaseError:
            return {
                "response": (
                    "Não consegui identificar o tema do caso e, para proteger o paciente, não envio o "
                    "texto dele à busca. Tente de novo em alguns minutos ou use /study com o tema, "
                    "por exemplo: /study choque séptico."
                ),
                "error": "unidentified_case",
                "mode": mode_override or "unknown",
            }
        except NoContextError:
            return {
                "response": (
                    "Não consegui recuperar fontes sobre esse tema agora, e sem fonte não monto a aula. "
                    "Tente de novo em alguns minutos ou reformule o tema."
                ),
                "error": "no_context",
                "mode": mode_override or "unknown",
            }
        except Exception:
            log.exception("study_workflow_error", telegram_id=telegram_id)
            return {
                "response": "Erro ao processar sua pergunta. Tente novamente.",
                "error": "workflow_error",
                "mode": mode_override or "20_80",
            }
        return {"response": lesson, "error": None, "mode": lesson.mode_used.value}


study_service = StudyService()
