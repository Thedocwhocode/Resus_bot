"""
Resolve um DOI em metadados e PDF aberto, sem LLM.

O Med-Search Gateway busca por assunto e não resolve identificadores. Para um DOI exato, a resposta
certa está nos registros oficiais: Crossref (metadados), OpenAlex (citações) e Unpaywall (PDF legal).
"""

import asyncio
import re
from typing import Any
from urllib.parse import quote

import httpx
import structlog

from resusbot.config import settings
from resusbot.tools.base import get_http_client
from resusbot.tools.med_search import MedSearchResult

log: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)

_DOI_QUERY = re.compile(
    r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?(10\.\d{4,9}/\S+)$", re.IGNORECASE
)


class DoiLookupError(Exception):
    """O Crossref não respondeu: não dá para afirmar se o DOI existe."""


def parse_doi(query: str) -> str | None:
    """O DOI, se a consulta inteira for um DOI (puro, com `doi:` ou como link doi.org)."""
    match = _DOI_QUERY.match(query.strip())
    return match.group(1) if match else None


async def _get_json(source: str, url: str, params: dict[str, str]) -> dict[str, Any] | None:
    """
    JSON da fonte complementar: vazio se ela não conhece o DOI, None se ela falhou.
    Citações e PDF enriquecem a resposta, mas não são essenciais.
    """
    try:
        resp = await get_http_client().get(url, params=params)
        if resp.status_code == 404:
            return {}
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("doi_source_failed", source=source, error=type(exc).__name__)
        return None


async def _crossref(doi: str) -> dict[str, Any] | None:
    try:
        resp = await get_http_client().get(f"https://api.crossref.org/works/{quote(doi)}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        work: dict[str, Any] = resp.json()["message"]
        return work
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.error("crossref_failed", error=type(exc).__name__)
        raise DoiLookupError from exc


async def lookup_doi(doi: str) -> tuple[MedSearchResult, bool] | None:
    """
    O artigo e se todas as fontes responderam; None se o DOI não existir no Crossref.
    """
    work, openalex, unpaywall = await asyncio.gather(
        _crossref(doi),
        _get_json(
            "openalex",
            f"https://api.openalex.org/works/doi:{quote(doi)}",
            {"mailto": settings.openalex_email},
        ),
        _get_json(
            "unpaywall",
            f"https://api.unpaywall.org/v2/{quote(doi)}",
            {"email": settings.unpaywall_email},
        ),
    )
    if work is None:
        return None

    complete = openalex is not None and unpaywall is not None
    names = [
        f"{a.get('given', '')} {a.get('family', '')}".strip() for a in work.get("author") or []
    ]
    authors = ", ".join(n for n in names[:3] if n) + (" et al." if len(names) > 3 else "")
    date_parts = (work.get("published") or {}).get("date-parts") or [[None]]
    openalex = openalex or {}
    location = (unpaywall or {}).get("best_oa_location") or {}
    article = MedSearchResult(
        title=(work.get("title") or ["Sem título"])[0],
        url=f"https://doi.org/{doi}",
        evidence_tier="tier_3",
        doi=doi,
        year=date_parts[0][0] if date_parts[0] else None,
        journal=(work.get("container-title") or [None])[0],
        authors=authors or None,
        citation_count=openalex.get("cited_by_count"),
        oa_pdf_url=location.get("url_for_pdf") or location.get("url"),
        is_retracted=openalex.get("is_retracted"),
    )
    return article, complete
