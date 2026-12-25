"""
Pipeline de estudo para medicina de emergência.

  1. LLM rápido define modo, tema e consultas de busca
  2. Em paralelo: Med-Search Gateway, PDFs próprios (se configurados) e, no modo profundo,
     o que saiu no último ano
  3. LLM de síntese monta a aula (PedagogicalResponse) só com o que foi recuperado

Sem contexto recuperado não há aula: o modelo não ensina de memória.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import structlog

from resusbot import llm
from resusbot.rag.enrichment import ClinicalEnricher
from resusbot.study.models import PedagogicalResponse, StudyMode, StudyPlan
from resusbot.study.prompts import (
    EXTERNAL_SECTION_TEMPLATE,
    RECENT_ONLY_NOTE,
    STUDY_PLANNER_PROMPT,
    SYSTEM_PROMPTS,
    USER_PROMPT_TEMPLATE,
)
from resusbot.tools import med_search
from resusbot.tools.med_search import MedSearchError, MedSearchResponse

if TYPE_CHECKING:
    from resusbot.rag.retrieval import MedicalRAGRetriever

log: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

_enricher = ClinicalEnricher()


class NoContextError(Exception):
    """Nenhuma fonte respondeu: não há base para montar a aula."""


class UnidentifiedCaseError(Exception):
    """O LLM não disse que síndrome buscar, e o texto do caso não sai no lugar dela."""


async def run_study(
    query: str,
    mode_override: str | None = None,
    retriever: MedicalRAGRetriever | None = None,
) -> PedagogicalResponse:
    """
    Levanta UnidentifiedCaseError se o caso clínico não revelou um tema, NoContextError se nada foi
    recuperado e LLMError se a síntese falhar.
    """
    plan = await _plan(query)
    mode = StudyMode(mode_override) if mode_override else plan.mode
    topic, queries = plan.topic.strip() or query, [query, *plan.queries]
    if mode is StudyMode.CLINICAL_CASE:
        # A vinheta descreve um paciente: só a síndrome vai para a busca
        queries = med_search.unique_queries(*plan.queries) or med_search.unique_queries(plan.topic)
        if not queries:
            raise UnidentifiedCaseError
        topic = plan.topic.strip() or queries[0]

    main, corpus, recent = await asyncio.gather(
        _search(queries, max_results=8),
        _corpus_context(retriever, topic),
        _search(queries, max_results=5, recent=True) if mode is StudyMode.DEEP_DIVE else _nothing(),
    )
    context = "\n\n".join(filter(None, [med_search.render_for_prompt(main), corpus]))
    updates = med_search.render_for_prompt(recent)
    if not context and updates:  # só o último ano respondeu: ele vira a base da aula
        context, updates = f"{RECENT_ONLY_NOTE}\n\n{updates}", ""
    if not context:
        raise NoContextError

    prompt = USER_PROMPT_TEMPLATE.format(
        context=context,
        query=query,
        enrichment=_enricher.format_for_prompt(_enricher.enrich(context[:2000])),
        external_section=EXTERNAL_SECTION_TEMPLATE.format(external_results=updates)
        if updates
        else "",
    )
    lesson = await llm.ask(
        llm.synthesis_model(),
        SYSTEM_PROMPTS[mode.value],
        prompt,
        PedagogicalResponse,
        "PedagogicalSynthesizer",
    )
    lesson.mode_used = mode
    _drop_invented_links(lesson, {r.url for r in [*main.results, *recent.results]})
    log.info("study_done", mode=mode.value, citations=len(lesson.citations))
    return lesson


async def _plan(query: str) -> StudyPlan:
    """Plano vazio se o LLM falhar."""
    try:
        return await llm.ask(
            llm.fast_model(), STUDY_PLANNER_PROMPT, query, StudyPlan, "StudyPlanner"
        )
    except llm.LLMError:
        return StudyPlan()


async def _nothing() -> MedSearchResponse:
    return MedSearchResponse()


async def _search(
    queries: list[str], *, max_results: int, recent: bool = False
) -> MedSearchResponse:
    try:
        return await med_search.search(
            queries, max_results=max_results, time_range="year" if recent else None
        )
    except MedSearchError:
        return MedSearchResponse()  # os PDFs próprios ainda podem sustentar a aula


async def _corpus_context(retriever: MedicalRAGRetriever | None, topic: str) -> str:
    if retriever is None:
        return ""
    found = await asyncio.to_thread(retriever.retrieve, topic)
    if not found.source_nodes:
        return ""
    return f"LOCAL CORPUS:\n{found.full_context_for_prompt()}"


def _drop_invented_links(lesson: PedagogicalResponse, retrieved: set[str]) -> None:
    """Um link que não veio da busca não é fonte: some da citação."""
    for citation in lesson.citations:
        if citation.url and citation.url not in retrieved:
            log.warning("citation_url_not_retrieved", url=citation.url[:200])
            citation.url = ""
