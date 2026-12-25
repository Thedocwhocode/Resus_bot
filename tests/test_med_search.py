import json

import httpx
import pytest

from resusbot.tools import med_search
from resusbot.tools.doi_lookup import DoiLookupError, lookup_doi, parse_doi
from resusbot.tools.med_search import MedSearchError, MedSearchResponse, MedSearchResult


async def test_search_sends_gateway_contract(http, monkeypatch):
    monkeypatch.setattr(med_search.settings, "med_search_api_key", "segredo")
    monkeypatch.setattr(med_search.settings, "med_search_base_url", "http://gw:8000/")
    http.routes["/search"] = httpx.Response(200, json={"results": [{"title": "A", "url": "u"}]})

    found = await med_search.search(
        ["choque séptico", "Choque  Séptico", "septic shock"], intent="guideline", time_range="year"
    )

    request = http.requests[0]
    body = json.loads(request.content)
    assert str(request.url) == "http://gw:8000/search"
    assert request.headers["Authorization"] == "Bearer segredo"
    assert body["query"] == "choque séptico"
    assert body["queries"] == ["septic shock"]  # repetida só na caixa não gasta uma vaga
    assert (body["intent"], body["time_range"]) == ("guideline", "year")
    assert found.results[0].title == "A"


async def test_search_without_key_sends_no_header(http, monkeypatch):
    monkeypatch.setattr(med_search.settings, "med_search_api_key", "")
    http.routes["/search"] = httpx.Response(200, json={"results": []})
    await med_search.search(["x"])
    assert "Authorization" not in http.requests[0].headers


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401),
        httpx.Response(503),
        httpx.ConnectError("fora do ar"),
        httpx.ReadTimeout("lento"),
        httpx.Response(200, text="<html>proxy</html>"),
        httpx.Response(200, json={"results": "formato errado"}),
    ],
)
async def test_every_failure_becomes_med_search_error(http, answer):
    http.routes["/search"] = answer
    with pytest.raises(MedSearchError):
        await med_search.search(["x"])


async def test_ping(http):
    http.routes["/health"] = httpx.Response(200, json={"status": "ok"})
    assert await med_search.ping() is True
    http.routes["/health"] = httpx.ConnectError("fora do ar")
    assert await med_search.ping() is False


def test_render_for_prompt_keeps_alerts_and_warnings():
    text = med_search.render_for_prompt(
        MedSearchResponse(
            results=[
                MedSearchResult(
                    title="T",
                    url="http://u",
                    content="trecho",
                    evidence_tier="tier_1",
                    is_retracted=True,
                )
            ],
            warnings=["Fontes que falharam: ncbi."],
        )
    )
    assert "[1] T" in text and "http://u" in text and "trecho" in text
    assert "Fonte oficial brasileira" in text
    assert "RETRATADO" in text
    assert "ncbi" in text


def test_render_for_prompt_empty_even_with_warnings():
    assert med_search.render_for_prompt(MedSearchResponse(warnings=["algo falhou"])) == ""


@pytest.mark.parametrize(
    ("query", "doi"),
    [
        ("10.1056/NEJMoa2001282", "10.1056/NEJMoa2001282"),
        (" https://doi.org/10.1056/NEJMoa2001282 ", "10.1056/NEJMoa2001282"),
        ("doi: 10.1056/NEJMoa2001282", "10.1056/NEJMoa2001282"),
        ("ROX index 10.1056/NEJMoa2001282", None),
        ("sepse", None),
    ],
)
def test_parse_doi(query, doi):
    assert parse_doi(query) == doi


_WORK = {
    "title": ["ROX index"],
    "author": [{"given": g, "family": "X"} for g in "ABCD"],
    "published": {"date-parts": [[2019, 6]]},
    "container-title": ["AJRCCM"],
}


async def test_lookup_doi_merges_sources(http):
    http.routes["crossref"] = httpx.Response(200, json={"message": _WORK})
    http.routes["openalex"] = httpx.Response(200, json={"cited_by_count": 7, "is_retracted": False})
    http.routes["unpaywall"] = httpx.Response(
        200, json={"best_oa_location": {"url_for_pdf": "http://pdf", "url": "http://page"}}
    )
    found = await lookup_doi("10.1/x")
    assert found is not None
    article, complete = found
    assert complete
    assert (article.title, article.year, article.journal) == ("ROX index", 2019, "AJRCCM")
    assert article.authors == "A X, B X, C X et al."
    assert (article.citation_count, article.oa_pdf_url) == (7, "http://pdf")


async def test_lookup_doi_survives_without_extras(http):
    http.routes["crossref"] = httpx.Response(200, json={"message": _WORK})
    http.routes["openalex"] = httpx.ReadTimeout("lento")
    http.routes["unpaywall"] = httpx.Response(200, json={"best_oa_location": None})
    found = await lookup_doi("10.1/x")
    assert found is not None
    article, complete = found
    assert not complete
    assert article.citation_count is None and article.oa_pdf_url is None


async def test_lookup_doi_distinguishes_missing_from_down(http):
    assert await lookup_doi("10.1/x") is None  # 404
    http.routes["crossref"] = httpx.ConnectError("fora do ar")
    with pytest.raises(DoiLookupError):
        await lookup_doi("10.1/x")
