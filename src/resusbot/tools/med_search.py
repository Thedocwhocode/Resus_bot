"""
Cliente do Med-Search Gateway, o motor de busca do bot.

O gateway procura em literatura, diretrizes, documentos do Ministério da Saúde e blogs de emergência,
lê o que achou e devolve trechos com fonte e nível de evidência. Ele não usa LLM: aqui só se transporta
o resultado, sem reescrever nada.
Contrato: https://github.com/Thedocwhocode/med-search-gateway (POST /search).
"""

from typing import Any, Literal

import httpx
import structlog
from pydantic import BaseModel, Field, ValidationError

from resusbot.config import settings
from resusbot.tools.base import get_http_client

log: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

Intent = Literal["general", "guideline", "trial_appraisal", "physiology"]
TimeRange = Literal["day", "week", "month", "year"]

MAX_QUERIES = 3
_TIMEOUT_S = 25.0  # o gateway encerra a busca em até ~18 s

TIER_LABELS = {
    "tier_1": "Fonte oficial brasileira",
    "tier_2": "Diretriz de sociedade ou bula",
    "tier_3": "Literatura científica",
    "tier_4": "FOAMed (didático)",
}


class MedSearchError(Exception):
    """O gateway não respondeu ou recusou o pedido."""


class MedSearchResult(BaseModel):
    title: str = "Sem título"
    url: str = ""
    content: str = ""
    evidence_tier: str | None = None
    source_group: str | None = None
    study_type: str | None = None
    doi: str | None = None
    pmid: str | None = None
    year: int | None = None
    journal: str | None = None
    authors: str | None = None
    citation_count: int | None = None
    oa_pdf_url: str | None = None
    is_retracted: bool | None = None
    is_preprint: bool | None = None


class MedSearchResponse(BaseModel):
    results: list[MedSearchResult] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def unique_queries(*queries: str) -> list[str]:
    """Formulações distintas (ignorando caixa e espaços), na ordem, até o limite do gateway."""
    seen: dict[str, str] = {}
    for query in queries:
        text = " ".join(query.split())
        if text:
            seen.setdefault(text.lower(), text)
    return list(seen.values())[:MAX_QUERIES]


async def search(
    queries: list[str],
    *,
    intent: Intent = "general",
    max_results: int = 5,
    chunks_per_source: int = 2,
    max_tokens: int = 6000,
    time_range: TimeRange | None = None,
) -> MedSearchResponse:
    """Busca de 1 a 3 formulações da MESMA pergunta. Levanta MedSearchError se o gateway falhar."""
    wanted = unique_queries(*queries)
    if not wanted:
        raise ValueError("informe ao menos uma consulta")

    payload: dict[str, Any] = {
        "query": wanted[0],
        "queries": wanted[1:],
        "intent": intent,
        "max_results": max_results,
        "chunks_per_source": chunks_per_source,
        "max_tokens": max_tokens,
    }
    if time_range:
        payload["time_range"] = time_range
    headers = (
        {"Authorization": f"Bearer {settings.med_search_api_key}"}
        if settings.med_search_api_key
        else {}
    )

    try:
        resp = await get_http_client().post(
            f"{settings.med_search_base_url.rstrip('/')}/search",
            json=payload,
            headers=headers,
            timeout=_TIMEOUT_S,
        )
        resp.raise_for_status()
        found = MedSearchResponse.model_validate(resp.json())
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        # 401/403 é configuração errada, não instabilidade: precisa aparecer no log como tal.
        log.error("med_search_http_error", status=status, check_api_key=status in (401, 403))
        raise MedSearchError(f"HTTP {status}") from exc
    except (httpx.HTTPError, ValidationError, ValueError) as exc:
        log.error("med_search_unavailable", error=f"{type(exc).__name__}: {exc}"[:300])
        raise MedSearchError(type(exc).__name__) from exc

    log.info("med_search_done", results=len(found.results), warnings=found.warnings)
    return found


async def ping() -> bool:
    try:
        url = f"{settings.med_search_base_url.rstrip('/')}/health"
        return (await get_http_client().get(url, timeout=2.0)).is_success
    except httpx.HTTPError:
        return False


def render_for_prompt(found: MedSearchResponse) -> str:
    """Um bloco por fonte, com o que o modelo precisa para julgar e citar."""
    blocks = []
    for idx, item in enumerate(found.results, 1):
        labels = [TIER_LABELS.get(item.evidence_tier or ""), item.study_type]
        origin = [item.authors, item.journal, str(item.year) if item.year else None]
        lines = [f"[{idx}] {item.title}", f"URL: {item.url}"]
        if any(labels):
            lines.append("Evidência: " + " | ".join(filter(None, labels)))
        if any(origin):
            lines.append("Origem: " + ", ".join(filter(None, origin)))
        if item.is_retracted:
            lines.append("ALERTA: ARTIGO RETRATADO. Não use como evidência.")
        if item.is_preprint:
            lines.append("ALERTA: preprint, sem revisão por pares.")
        lines.append(item.content.strip())
        blocks.append("\n".join(lines))
    if blocks and found.warnings:
        blocks.append("AVISOS DA BUSCA (pode estar incompleta): " + " ".join(found.warnings))
    return "\n\n".join(blocks)
