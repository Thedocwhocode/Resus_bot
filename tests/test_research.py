"""Pesquisa de ponta a ponta: serviço, Agno, cache e banco de verdade; só a rede é simulada."""

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from resusbot.db.models import Article, CacheEntry
from resusbot.db.session import get_session_context
from resusbot.security.sanitize import escape_markdown_v2
from resusbot.services import credits_service
from resusbot.services.research_service import ResearchService
from resusbot.workflows import research_workflow
from resusbot.workflows.research_workflow import NOT_FOUND, UNAVAILABLE, run_research

PAPER = {
    "title": "Early norepinephrine in septic shock",
    "url": "https://doi.org/10.1164/censer",
    "content": "## Results\n\n**Shock control** at 6 h was [higher](http://x) in the early group.",
    "evidence_tier": "tier_3",
    "study_type": "rct",
    "doi": "10.1164/censer",
    "pmid": "30704260",
    "year": 2019,
    "journal": "AJRCCM",
    "authors": "Permpikul C et al.",
    "citation_count": 400,
    "oa_pdf_url": "https://example.org/censer.pdf",
}
BLOG = {"title": "CENSER", "url": "https://first10em.com/censer/", "evidence_tier": "tier_4"}


def gateway(*results, warnings=()):
    return httpx.Response(200, json={"results": list(results), "warnings": list(warnings)})


def plan(*queries, intent="general"):
    return json.dumps({"queries": queries, "intent": intent})


@pytest.fixture
def redis(fake_redis, monkeypatch):
    async def get_redis():
        return fake_redis

    monkeypatch.setattr("resusbot.cache.redis_client.get_redis", get_redis)
    return fake_redis


# ── Workflow ─────────────────────────────────────────────────────────────────


async def test_llm_adds_queries_but_never_replaces_the_question(http, llm_http):
    llm_http.answers = [plan("early norepinephrine septic shock", intent="trial_appraisal")]
    http.routes["/search"] = gateway(PAPER)
    await run_research("noradrenalina precoce no choque")
    body = json.loads(http.requests[0].content)
    assert body["query"] == "noradrenalina precoce no choque"
    assert body["queries"] == ["early norepinephrine septic shock"]
    assert body["intent"] == "trial_appraisal"


@pytest.mark.parametrize("answers", [[], ["não sou json"], ['{"intent": "inexistente"}']])
async def test_search_works_without_llm(http, llm_http, answers):
    llm_http.answers = answers
    http.routes["/search"] = gateway(PAPER)
    result = await run_research("choque séptico")
    assert json.loads(http.requests[0].content)["query"] == "choque séptico"
    assert len(result.articles) == 1


async def test_answer_shows_source_fields_as_received(http, llm_http):
    http.routes["/search"] = gateway(PAPER, BLOG)
    text = (await run_research("x y")).text
    for expected in (
        "[1] 📄 Early norepinephrine in septic shock",
        "https://doi.org/10.1164/censer",
        "📥 PDF: https://example.org/censer.pdf",
        "Citações: 400",
        "Results Shock control at 6 h was higher in the early group.",
        "[2] 📄 CENSER",
        "https://first10em.com/censer/",
    ):
        assert expected in text


async def test_retracted_and_partial_are_visible(http, llm_http):
    http.routes["/search"] = gateway({**PAPER, "is_retracted": True}, warnings=["ncbi falhou"])
    result = await run_research("x y")
    assert "RETRATADO" in result.text
    assert "ressalvas" in result.text
    assert result.partial


async def test_long_answer_drops_whole_sources_to_fit_telegram(http, llm_http):
    long = [
        {**PAPER, "title": "T. " * 80, "content": "a-b. " * 200, "doi": f"10.1/{i}"}
        for i in range(10)
    ]
    http.routes["/search"] = gateway(*long)
    result = await run_research("x y")
    assert len(escape_markdown_v2(result.text)) <= 3700
    assert 0 < len(result.articles) < 10
    assert result.text.count("📄") == len(result.articles)


async def test_doi_goes_to_registries_not_to_gateway(http, llm_http):
    http.routes["crossref"] = httpx.Response(200, json={"message": {"title": ["Título oficial"]}})
    result = await run_research("https://doi.org/10.1164/rccm.1")
    assert "Título oficial" in result.text
    assert not any("/search" in str(r.url) for r in http.requests)
    assert llm_http.prompts == []


async def test_doi_is_partial_only_when_a_source_failed(http, llm_http):
    http.routes["crossref"] = httpx.Response(200, json={"message": {"title": ["T"]}})
    unknown = await run_research("10.1164/rccm.1")  # 404 no OpenAlex e no Unpaywall é resposta
    assert not unknown.partial
    http.routes["unpaywall"] = httpx.ReadTimeout("lento")
    down = await run_research("10.1164/rccm.1")
    assert down.partial
    assert "ressalvas" in down.text  # a falta do link de PDF pode ser só a queda da fonte


async def test_oversized_first_source_still_fits_and_hidden_pdf_is_not_charged(
    http, llm_http, redis
):
    huge = {
        **PAPER,
        "doi": "10.1/enorme",
        "journal": "J. " * 2000,
        "oa_pdf_url": "https://example.org/" + "a" * 4000 + ".pdf",
    }
    http.routes["/search"] = gateway(huge)
    payload = await ResearchService().handle("fonte enorme", telegram_id=9006)
    assert len(escape_markdown_v2(payload["response"])) <= 3700
    assert "PDF:" not in payload["response"]
    assert "https://doi.org/10.1/enorme" in payload["response"]
    assert not credits_service.is_billable(payload)


async def test_failure_and_empty_are_different_messages(http, llm_http):
    http.routes["/search"] = httpx.Response(503)
    down = await run_research("x y")
    assert (down.text, down.failed) == (UNAVAILABLE, True)
    http.routes["/search"] = gateway()
    empty = await run_research("x y")
    assert (empty.text, empty.failed) == (NOT_FOUND, False)


# ── Serviço: cache, catálogo e cobrança ──────────────────────────────────────


async def test_handle_persists_caches_and_charges(http, llm_http, redis):
    http.routes["/search"] = gateway(PAPER, BLOG)
    service = ResearchService()
    first = await service.handle("censer trial handle", telegram_id=9001)
    assert first["cache_hit"] is False
    assert first["articles_count"] == 1  # o blog não tem DOI: aparece, mas não entra no catálogo
    assert credits_service.is_billable(first)

    async with get_session_context() as session:
        article = (
            await session.execute(select(Article).where(Article.doi == PAPER["doi"]))
        ).scalar_one()
    assert (article.year, article.journal, article.citations) == (2019, "AJRCCM", 400)
    assert article.pdf_url == PAPER["oa_pdf_url"]

    calls = len(http.requests)
    second = await service.handle("Censer  Trial HANDLE", telegram_id=9001)
    assert second["cache_hit"] is True
    assert second["response"] == first["response"]
    assert len(http.requests) == calls


async def test_no_open_pdf_is_not_charged(http, llm_http, redis):
    # O PDF aberto do item sem DOI não torna a busca cobrável
    http.routes["/search"] = gateway(
        {**PAPER, "doi": "10.1/fechado", "oa_pdf_url": None}, {**BLOG, "oa_pdf_url": "http://pdf"}
    )
    payload = await ResearchService().handle("artigo fechado", telegram_id=9002)
    assert payload["articles_count"] == 1
    assert not credits_service.is_billable(payload)


async def test_outage_is_not_cached_nor_charged(http, llm_http, redis):
    http.routes["/search"] = httpx.ConnectError("fora do ar")
    service = ResearchService()
    down = await service.handle("busca com queda", telegram_id=9003)
    assert down["response"] == UNAVAILABLE
    assert not credits_service.is_billable(down)
    http.routes["/search"] = gateway(PAPER)
    back = await service.handle("busca com queda", telegram_id=9003)
    assert back["cache_hit"] is False
    assert "Early norepinephrine" in back["response"]


async def test_partial_answer_expires_soon_and_skips_sqlite(http, llm_http, redis):
    http.routes["/search"] = gateway(PAPER, warnings=["openalex falhou"])
    service = ResearchService()
    await service.handle("busca parcial", telegram_id=9004)
    (key,) = await redis.keys("cache:query:*")
    # -1 seria uma chave sem validade
    assert 0 < await redis.ttl(key) <= research_workflow.settings.cache_partial_ttl_seconds
    await redis.flushall()
    assert (await service.handle("busca parcial", telegram_id=9004))["cache_hit"] is False


async def test_sqlite_cache_expires_and_is_renewed(http, llm_http, redis):
    http.routes["/search"] = gateway(PAPER)
    service = ResearchService()
    await service.handle("cache antigo", telegram_id=9005)
    await redis.flushall()
    assert (await service.handle("cache antigo", telegram_id=9005))["cache_hit"] is True

    async with get_session_context() as session:
        entry = (
            await session.execute(
                select(CacheEntry).where(CacheEntry.query_normalized == "cache antigo")
            )
        ).scalar_one()
        entry.created_at -= timedelta(days=8)
        await session.commit()

    http.routes["/search"] = gateway({**PAPER, "title": "Versão nova"})
    fresh = await service.handle("cache antigo", telegram_id=9005)
    assert fresh["cache_hit"] is False
    await redis.flushall()
    renewed = await service.handle("cache antigo", telegram_id=9005)
    assert renewed["cache_hit"] is True
    assert "Versão nova" in renewed["response"]
