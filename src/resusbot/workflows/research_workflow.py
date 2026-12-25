"""
Pesquisa de artigos: interpretar → buscar → apresentar.

  1. LLM (uma chamada) traduz a pergunta em consultas de busca, com inglês médico
  2. Med-Search Gateway encontra, lê e ranqueia as fontes
  3. A resposta é montada por código a partir dos campos do gateway

Nenhum LLM escreve título, DOI, link ou trecho: o que o usuário lê é o que a fonte devolveu.
"""

import re
from dataclasses import dataclass, field

import structlog
from pydantic import BaseModel, Field

from resusbot import llm
from resusbot.config import settings
from resusbot.security.sanitize import escape_markdown_v2
from resusbot.tools import med_search
from resusbot.tools.doi_lookup import DoiLookupError, lookup_doi, parse_doi
from resusbot.tools.med_search import (
    TIER_LABELS,
    Intent,
    MedSearchError,
    MedSearchResult,
    unique_queries,
)

log: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

# O Telegram aceita 4096 caracteres; a margem cobre o rodapé e as barras de escape.
_MAX_ESCAPED_CHARS = 3700
_EXCERPT_CHARS = 280
_MAX_LINK_CHARS = 400  # link cortado não abre: acima disto ele é omitido

UNAVAILABLE = (
    "O serviço de busca está fora do ar no momento. Tente novamente em alguns minutos. "
    "Nenhum crédito foi consumido."
)
NOT_FOUND = (
    "Não encontrei fontes relevantes para essa pesquisa. "
    "Tente outros termos, o título em inglês ou o DOI do artigo."
)
_PARTIAL = "⚠️ Busca com ressalvas: alguma fonte pode não ter respondido a tempo."

_PLANNER = """Você prepara buscas de literatura médica de emergência e terapia intensiva.
Devolva até 2 consultas curtas para a MESMA pergunta do usuário:
- a primeira em inglês médico, com os termos que um artigo usaria;
- a segunda, se ajudar, com sinônimos ou siglas por extenso.
Preserve títulos, nomes de estudos, autores e anos exatamente como foram escritos.
Não responda à pergunta e não acrescente população, dose ou desfecho que o usuário não citou.
intent: "guideline" para diretriz ou protocolo; "trial_appraisal" para ensaio clínico ou título de estudo;
"physiology" para mecanismo; "general" para o resto."""


class SearchPlan(BaseModel):
    queries: list[str] = Field(default_factory=list)
    intent: Intent = "general"


@dataclass
class ResearchResult:
    text: str
    articles: list[MedSearchResult] = field(default_factory=list)
    partial: bool = False  # incompleto ou vazio: vale por pouco tempo no cache
    failed: bool = False  # a busca não aconteceu: nunca vai para o cache


async def run_research(query: str) -> ResearchResult:
    if doi := parse_doi(query):
        return await _research_doi(doi)

    plan = await _plan(query)
    try:
        # A pergunta original vem sempre primeiro: o LLM acrescenta formulações, nunca a substitui.
        found = await med_search.search(
            unique_queries(query, *plan.queries),
            intent=plan.intent,
            max_results=settings.med_search_max_results,
            chunks_per_source=1,
            max_tokens=3000,
        )
    except MedSearchError:
        return ResearchResult(UNAVAILABLE, failed=True)

    if not found.results:
        return ResearchResult(NOT_FOUND, partial=True)  # lista vazia costuma ser falha passageira
    text, shown = _render(found.results, partial=bool(found.warnings))
    return ResearchResult(text, articles=shown, partial=bool(found.warnings))


async def _plan(query: str) -> SearchPlan:
    try:
        return await llm.ask(llm.fast_model(), _PLANNER, query, SearchPlan, "SearchPlanner")
    except llm.LLMError:
        return SearchPlan()  # sem LLM, o glossário do gateway ainda traduz a pergunta


async def _research_doi(doi: str) -> ResearchResult:
    try:
        found = await lookup_doi(doi)
    except DoiLookupError:
        return ResearchResult(UNAVAILABLE, failed=True)
    if found is None:
        text = f"O DOI {doi} não existe no Crossref. Confira se foi copiado inteiro."
        return ResearchResult(text, partial=True)  # DOI recém-publicado pode demorar a aparecer
    article, complete = found
    text, shown = _render([article], partial=not complete)
    return ResearchResult(text, articles=shown, partial=not complete)


# ── Apresentação ─────────────────────────────────────────────────────────────


def _render(results: list[MedSearchResult], *, partial: bool) -> tuple[str, list[MedSearchResult]]:
    """Texto da resposta e as fontes que couberam nela: só o que foi mostrado conta para cobrança."""
    text = _PARTIAL if partial else ""
    shown: list[MedSearchResult] = []
    for item in results:
        if len(item.oa_pdf_url or "") > _MAX_LINK_CHARS:
            item = item.model_copy(update={"oa_pdf_url": None})  # não aparece, então não é cobrado
        candidate = "\n\n".join(filter(None, [text, _render_item(len(shown) + 1, item)]))
        if shown and len(escape_markdown_v2(candidate)) > _MAX_ESCAPED_CHARS:
            break
        text = candidate
        shown.append(item)
    return text, shown


def _render_item(number: int, item: MedSearchResult) -> str:
    link = f"https://doi.org/{item.doi}" if item.doi else item.url
    evidence = [
        TIER_LABELS.get(item.evidence_tier or ""),
        (item.study_type or "").replace("_", " "),
    ]
    origin = [str(item.year) if item.year else None, item.journal]
    lines = [f"[{number}] 📄 {_clip(item.title, 250)}"]
    if item.is_retracted:
        lines.append("🚫 ARTIGO RETRATADO: não use como evidência")
    if item.is_preprint:
        lines.append("⚠️ Preprint, ainda sem revisão por pares")
    if any(evidence):
        lines.append("🏅 " + " | ".join(filter(None, evidence)))
    if item.authors:
        lines.append(f"👥 {_clip(item.authors, 160)}")
    if any(origin):
        lines.append("📅 " + _clip(" | ".join(filter(None, origin)), 120))
    if len(link) <= _MAX_LINK_CHARS:
        lines.append(f"🔗 {link}")
    if item.oa_pdf_url:
        lines.append(f"📥 PDF: {item.oa_pdf_url}")
    if item.citation_count is not None:
        lines.append(f"📊 Citações: {item.citation_count}")
    if excerpt := _excerpt(item.content):
        lines.append(f"💬 {excerpt}")
    return "\n".join(lines)


def _excerpt(content: str) -> str:
    """Começo do melhor trecho, sem a marcação da página de origem."""
    plain = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", content)  # links e imagens viram o texto
    plain = re.sub(r"(?m)^\s*(?:#+|[-*>])\s+|[*`\\]", "", plain)
    return _clip(plain, _EXCERPT_CHARS)


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:.") + "…"
