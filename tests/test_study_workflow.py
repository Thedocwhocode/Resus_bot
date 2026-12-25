"""
Tests for the Study Pipeline.

Uses mocks for heavy dependencies (LlamaIndex, Agno, DeepSeek)
so the test suite runs without GPU or API keys.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from resusbot.rag.enrichment import ClinicalEnricher
from resusbot.rag.retrieval import RetrievalResult, SourceNode
from resusbot.study.models import (
    Citation,
    ClinicalFramework,
    PedagogicalResponse,
    StudyMode,
)
from resusbot.study.prompts import SYSTEM_PROMPTS
from resusbot.telegram.study_formatters import format_pedagogical_response

# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture()
def sample_pedagogical_response() -> PedagogicalResponse:
    return PedagogicalResponse(
        topic="Sepsis",
        mode_used=StudyMode.STUDY_20_80,
        study_focus_20_80=[
            "Early recognition via qSOFA ≥2",
            "1-hour bundle: cultures + antibiotics + lactate + fluids",
            "Vasopressor target: MAP ≥65 mmHg",
        ],
        why_it_matters="Sepsis kills 1 in 5 patients. One-hour delays worsen mortality.",
        feynman_explanation=(
            "Think of sepsis as the body overreacting to infection. "
            "The immune system goes haywire, vessels dilate, organs lose perfusion. "
            "Your job: find the infection, kill it fast, and support the failing circulation."
        ),
        clinical_framework=ClinicalFramework(
            recognition="Suspected infection + qSOFA ≥2 or SOFA change ≥2",
            pathophysiology=(
                "Pathogen triggers systemic immune activation → vasodilation → "
                "distributive shock → mitochondrial dysfunction → multi-organ failure."
            ),
            initial_management="Cultures → antibiotics (within 1h) → 30 mL/kg crystalloid → vasopressors if MAP <65",
            decision_points=[
                "Fluid responsive? → continue resuscitation",
                "MAP still <65 after 2L? → start norepinephrine",
                "Source identified? → source control within 6-12h",
            ],
        ),
        first_hour_actions=[
            "Blood cultures ×2 before antibiotics",
            "Broad-spectrum antibiotics ASAP",
            "Lactate measurement",
            "30 mL/kg IV crystalloid if hypoperfusion",
            "Vasopressors if MAP <65 despite fluids",
        ],
        common_errors=[
            "Delaying antibiotics to wait for cultures",
            "Over-resuscitating with fluids after initial bolus",
            "Missing occult sepsis in elderly or immunocompromised",
        ],
        socratic_questions=[
            "A 70yo with pneumonia, BP 85/50, RR 24, confused. What do you do in the first 10 minutes?",
            "Why is norepinephrine preferred over dopamine in septic shock?",
            "When should you stop fluid resuscitation?",
        ],
        high_yield_takeaways=[
            "qSOFA ≥2 = red flag for sepsis outside ICU",
            "Antibiotics within 1h reduces mortality",
            "Norepinephrine is first-line vasopressor",
            "Source control is as important as antibiotics",
        ],
        citations=[
            Citation(
                source="Rosen's Emergency Medicine",
                section="Chapter 130: Sepsis",
                page="1680-1695",
                snippet="Early recognition and the 1-hour bundle are the cornerstones of sepsis management.",
            )
        ],
        external_update_notes=[],
        uncertainties="Optimal fluid resuscitation volume remains debated (SMART trial, FEAST).",
        next_study_step="Septic shock vasopressors and steroid use",
    )


@pytest.fixture()
def sample_retrieval_result() -> RetrievalResult:
    return RetrievalResult(
        answer="Sepsis is defined by life-threatening organ dysfunction caused by dysregulated host response to infection.",
        source_nodes=[
            SourceNode(
                source="Rosen's Emergency Medicine",
                section="Chapter 130",
                page="1680",
                snippet="Sepsis is characterized by organ dysfunction...",
                score=0.92,
            ),
            SourceNode(
                source="Surviving Sepsis Campaign 2021",
                section="Definitions",
                page="3",
                snippet="Septic shock is a subset of sepsis...",
                score=0.87,
            ),
        ],
    )


# ── ClinicalEnricher tests ────────────────────────────────────────────────────


class TestClinicalEnricher:
    def test_keyword_fallback_sepsis(self) -> None:
        enricher = ClinicalEnricher()
        result = enricher._enrich_keywords(
            "Patient with suspected sepsis, bacteremia, give antibiotics immediately"
        )
        assert "sepsis" in result["clinical_categories"]
        assert result["source"] == "keyword_fallback"

    def test_keyword_fallback_airway(self) -> None:
        enricher = ClinicalEnricher()
        result = enricher._enrich_keywords(
            "RSI with videolaryngoscopy for rapid sequence intubation"
        )
        assert "airway" in result["clinical_categories"]

    def test_keyword_fallback_multiple_categories(self) -> None:
        enricher = ClinicalEnricher()
        result = enricher._enrich_keywords(
            "septic shock requiring vasopressor and urgent airway management"
        )
        cats = result["clinical_categories"]
        assert "sepsis" in cats
        assert "shock" in cats
        assert "airway" in cats

    def test_format_for_prompt_empty(self) -> None:
        enricher = ClinicalEnricher()
        result = enricher.format_for_prompt(
            {"clinical_categories": [], "diseases": [], "drugs": [], "procedures": []}
        )
        assert "No specific entities" in result

    def test_format_for_prompt_with_categories(self) -> None:
        enricher = ClinicalEnricher()
        result = enricher.format_for_prompt(
            {
                "clinical_categories": ["sepsis", "shock"],
                "diseases": [],
                "drugs": [],
                "procedures": [],
            }
        )
        assert "sepsis" in result
        assert "shock" in result


# ── RetrievalResult tests ─────────────────────────────────────────────────────


class TestRetrievalResult:
    def test_citations_as_text(self, sample_retrieval_result: RetrievalResult) -> None:
        text = sample_retrieval_result.citations_as_text()
        assert "[1]" in text
        assert "Rosen" in text
        assert "score=0.92" in text

    def test_full_context_for_prompt(self, sample_retrieval_result: RetrievalResult) -> None:
        ctx = sample_retrieval_result.full_context_for_prompt()
        assert "CITATIONS:" in ctx
        assert "Surviving Sepsis" in ctx

    def test_empty_citations(self) -> None:
        result = RetrievalResult(answer="test", source_nodes=[])
        assert "No citations available" in result.citations_as_text()


# ── PedagogicalResponse schema tests ─────────────────────────────────────────


class TestPedagogicalResponseSchema:
    def test_valid_response(self, sample_pedagogical_response: PedagogicalResponse) -> None:
        assert sample_pedagogical_response.topic == "Sepsis"
        assert sample_pedagogical_response.mode_used == StudyMode.STUDY_20_80
        assert len(sample_pedagogical_response.study_focus_20_80) == 3
        assert len(sample_pedagogical_response.citations) == 1

    def test_external_update_notes_default_empty(
        self, sample_pedagogical_response: PedagogicalResponse
    ) -> None:
        assert sample_pedagogical_response.external_update_notes == []

    def test_uncertainties_default_empty(self) -> None:
        resp = PedagogicalResponse(
            topic="Test",
            mode_used=StudyMode.DEEP_DIVE,
            study_focus_20_80=["point 1"],
            why_it_matters="important",
            feynman_explanation="simple",
            clinical_framework=ClinicalFramework(
                recognition="X",
                pathophysiology="Y",
                initial_management="Z",
                decision_points=[],
            ),
            first_hour_actions=[],
            common_errors=[],
            socratic_questions=["Q?"],
            high_yield_takeaways=[],
            citations=[],
            next_study_step="next",
        )
        assert resp.uncertainties == ""
        assert resp.external_update_notes == []

    def test_study_mode_enum_values(self) -> None:
        assert StudyMode.STUDY_20_80.value == "20_80"
        assert StudyMode.DEEP_DIVE.value == "deep_dive"
        assert StudyMode.CLINICAL_CASE.value == "clinical_case"


# ── Prompts tests ─────────────────────────────────────────────────────────────


class TestPrompts:
    def test_all_modes_have_system_prompts(self) -> None:
        assert "20_80" in SYSTEM_PROMPTS
        assert "deep_dive" in SYSTEM_PROMPTS
        assert "clinical_case" in SYSTEM_PROMPTS

    def test_system_prompts_contain_core_principles(self) -> None:
        for mode, prompt in SYSTEM_PROMPTS.items():
            assert "20/80" in prompt, f"Mode {mode} missing 20/80"
            assert "Feynman" in prompt, f"Mode {mode} missing Feynman"


# ── Telegram formatters tests ─────────────────────────────────────────────────


class TestStudyFormatters:
    def test_format_returns_list_of_pages(
        self, sample_pedagogical_response: PedagogicalResponse
    ) -> None:
        pages = format_pedagogical_response(sample_pedagogical_response)
        assert isinstance(pages, list)
        assert len(pages) >= 3

    def test_pages_within_telegram_limit(
        self, sample_pedagogical_response: PedagogicalResponse
    ) -> None:
        pages = format_pedagogical_response(sample_pedagogical_response)
        for page in pages:
            assert len(page) <= 4000, f"Page too long: {len(page)}"

    def test_topic_appears_in_first_page(
        self, sample_pedagogical_response: PedagogicalResponse
    ) -> None:
        pages = format_pedagogical_response(sample_pedagogical_response)
        assert "Sepsis" in pages[0]

    def test_disclaimer_on_every_page(
        self, sample_pedagogical_response: PedagogicalResponse
    ) -> None:
        pages = format_pedagogical_response(sample_pedagogical_response)
        for page in pages:
            assert "julgamento clínico" in page

    def test_extra_page_for_updates(self, sample_pedagogical_response: PedagogicalResponse) -> None:
        resp = sample_pedagogical_response.model_copy(
            update={"external_update_notes": ["SSC 2024: bundle updated"]}
        )
        pages = format_pedagogical_response(resp)
        assert len(pages) == 4
        assert "Atualizações Externas" in pages[3]

    def test_no_extra_page_without_updates(self) -> None:
        resp = PedagogicalResponse(
            topic="Test",
            mode_used=StudyMode.STUDY_20_80,
            study_focus_20_80=["A"],
            why_it_matters="B",
            feynman_explanation="C",
            clinical_framework=ClinicalFramework(
                recognition="D", pathophysiology="E", initial_management="F", decision_points=[]
            ),
            first_hour_actions=[],
            common_errors=[],
            socratic_questions=["G?"],
            high_yield_takeaways=[],
            citations=[],
            next_study_step="",
            uncertainties="",
            external_update_notes=[],
        )
        pages = format_pedagogical_response(resp)
        assert len(pages) == 3


# ── StudyService graceful degradation ─────────────────────────────────────────


class TestStudyServiceDegradation:
    @pytest.mark.asyncio
    async def test_missing_deepseek_key(self) -> None:
        from resusbot.study.service import StudyService

        svc = StudyService()
        with patch("resusbot.study.service.settings") as mock_settings:
            mock_settings.deepseek_api_key = ""
            result = await svc.handle(query="sepsis", telegram_id=12345)
        assert result["error"] == "missing_config"

    async def test_broken_corpus_falls_back_to_gateway(self, monkeypatch) -> None:
        from resusbot.study import service

        monkeypatch.setattr(service.settings, "rag_corpus_dir", "/nao/existe")
        monkeypatch.setattr(service.settings, "rag_persist_dir", "/nao/existe")
        svc = service.StudyService()
        with patch.object(svc, "_load_corpus", side_effect=ImportError("llama_index")) as load:
            assert await svc._get_retriever() is None
            assert await svc._get_retriever() is None
        load.assert_called_once()


# ── Pipeline completo: Agno de verdade, rede simulada ─────────────────────────

SOURCE = {"title": "SSC 2021", "url": "https://sccm.org/ssc", "content": "MAP 65 mmHg"}


def _lesson(sample: PedagogicalResponse, *urls: str) -> str:
    citations = [Citation(source="SSC 2021", url=u) for u in urls]
    return sample.model_copy(update={"citations": citations}).model_dump_json()


class TestStudyPipeline:
    async def _handle(self, mode: str = "20_80") -> dict:
        from resusbot.study.service import StudyService

        return await StudyService().handle("choque séptico", telegram_id=1, mode_override=mode)

    async def test_lesson_from_gateway_without_local_corpus(
        self, http, llm_http, sample_pedagogical_response
    ) -> None:
        http.routes["/search"] = httpx.Response(200, json={"results": [SOURCE]})
        llm_http.answers = [
            '{"mode": "20_80", "topic": "choque séptico", "queries": ["septic shock management"]}',
            _lesson(sample_pedagogical_response, SOURCE["url"], "https://inventado.org"),
        ]
        result = await self._handle(mode="clinical_case")

        assert result["error"] is None
        assert result["mode"] == "clinical_case"  # o comando do usuário vence o modo sugerido
        assert [c.url for c in result["response"].citations] == [SOURCE["url"], ""]
        body = json.loads(http.requests[0].content)
        # No caso clínico, o texto do usuário (dados do paciente) não sai para a busca
        assert [body["query"], *body["queries"]] == ["septic shock management"]
        system, user = llm_http.prompts[-1]
        assert "Clinical Case Learning" in system["content"]
        assert "MAP 65 mmHg" in user["content"]

    async def test_deep_mode_adds_last_year(
        self, http, llm_http, sample_pedagogical_response
    ) -> None:
        http.routes["/search"] = httpx.Response(200, json={"results": [SOURCE]})
        llm_http.answers = ["{}", _lesson(sample_pedagogical_response)]
        await self._handle(mode="deep_dive")
        ranges = [json.loads(r.content).get("time_range") for r in http.requests]
        assert {json.loads(r.content)["query"] for r in http.requests} == {"choque séptico"}
        assert sorted(ranges, key=str) == [None, "year"]
        assert "EXTERNAL SEARCH" in llm_http.prompts[-1][1]["content"]

    @pytest.mark.parametrize(
        "plan",
        ['{"topic": "choque cardiogênico"}', '{"topic": "choque cardiogênico", "queries": [" "]}'],
    )
    async def test_vignette_stays_out_when_plan_has_no_queries(
        self, http, llm_http, sample_pedagogical_response, plan
    ) -> None:
        http.routes["/search"] = httpx.Response(200, json={"results": [SOURCE]})
        llm_http.answers = [plan, _lesson(sample_pedagogical_response)]
        await self._handle(mode="clinical_case")
        body = json.loads(http.requests[0].content)
        assert [body["query"], *body["queries"]] == ["choque cardiogênico"]

    @pytest.mark.parametrize("plan", ["{}", '{"topic": " ", "queries": [""]}', "não entendi"])
    async def test_case_without_identified_topic_is_refused(self, http, llm_http, plan) -> None:
        llm_http.answers = [plan]
        result = await self._handle(mode="clinical_case")
        assert result["error"] == "unidentified_case"
        assert "/study" in result["response"]
        assert http.requests == []  # nada do paciente saiu para a busca
        assert len(llm_http.prompts) == 1  # a síntese nem foi chamada

    async def test_vignette_stays_out_of_corpus_search(
        self, http, llm_http, sample_pedagogical_response, sample_retrieval_result
    ) -> None:
        from resusbot.study.workflow import run_study

        http.routes["/search"] = httpx.Response(200, json={"results": [SOURCE]})
        llm_http.answers = ['{"queries": ["septic shock"]}', _lesson(sample_pedagogical_response)]
        retriever = MagicMock()
        retriever.retrieve.return_value = sample_retrieval_result
        await run_study("João, 45 anos, PA 80/50", "clinical_case", retriever)
        assert "João" not in str(retriever.retrieve.call_args)

    async def test_study_still_searches_the_typed_topic_when_planner_fails(
        self, http, llm_http, sample_pedagogical_response
    ) -> None:
        http.routes["/search"] = httpx.Response(200, json={"results": [SOURCE]})
        llm_http.answers = ["não entendi", _lesson(sample_pedagogical_response)]
        assert (await self._handle())["error"] is None
        assert json.loads(http.requests[0].content)["query"] == "choque séptico"

    async def test_deep_mode_teaches_from_recent_sources_alone(
        self, http, llm_http, sample_pedagogical_response, monkeypatch
    ) -> None:
        from resusbot.tools import med_search

        async def only_recent(queries, *, time_range=None, **_):
            if time_range is None:
                raise med_search.MedSearchError("fora do ar")
            return med_search.MedSearchResponse.model_validate({"results": [SOURCE]})

        monkeypatch.setattr(med_search, "search", only_recent)
        llm_http.answers = ["{}", _lesson(sample_pedagogical_response)]
        assert (await self._handle(mode="deep_dive"))["error"] is None
        prompt = llm_http.prompts[-1][1]["content"]
        assert "MAP 65 mmHg" in prompt
        assert "ONLY SOURCES FROM THE LAST 12 MONTHS" in prompt

    async def test_no_sources_means_no_lesson(self, http, llm_http) -> None:
        http.routes["/search"] = httpx.Response(503)
        llm_http.answers = ["{}"]
        result = await self._handle()
        assert result["error"] == "no_context"
        assert len(llm_http.prompts) == 1  # a síntese nem foi chamada

    async def test_local_corpus_sustains_lesson_when_gateway_is_down(
        self, http, llm_http, sample_pedagogical_response, sample_retrieval_result
    ) -> None:
        from resusbot.study.workflow import run_study

        http.routes["/search"] = httpx.Response(503)
        llm_http.answers = ["{}", _lesson(sample_pedagogical_response)]
        retriever = MagicMock()
        retriever.retrieve.return_value = sample_retrieval_result
        await run_study("sepse", retriever=retriever)
        assert "Rosen" in llm_http.prompts[-1][1]["content"]

    async def test_synthesis_failure_is_an_error_not_a_lesson(self, http, llm_http) -> None:
        http.routes["/search"] = httpx.Response(200, json={"results": [SOURCE]})
        llm_http.answers = ["{}", "desculpe, não consegui"]
        assert (await self._handle())["error"] == "workflow_error"


class TestTelegramStudyHandler:
    async def test_pages_are_sent_and_stored(self, sample_pedagogical_response) -> None:
        from resusbot.telegram import study_handlers

        update, context, typing = MagicMock(), MagicMock(), MagicMock()
        typing.edit_text = AsyncMock()
        update.message.chat.send_action = AsyncMock()
        update.message.reply_text = AsyncMock(return_value=typing)
        update.effective_user.id = 7
        context.args = ["choque", "(séptico)."]
        context.user_data = {}
        service = MagicMock()
        service.handle = AsyncMock(
            return_value={"response": sample_pedagogical_response, "error": None, "mode": "20_80"}
        )
        with patch.object(study_handlers, "get_study_service", return_value=service):
            await study_handlers.study_handler(update, context)

        assert "\\(séptico\\)\\." in update.message.reply_text.call_args[0][0]
        assert "Sepsis" in typing.edit_text.call_args[0][0]

    async def test_buttons_of_an_old_lesson_keep_their_own_pages(self) -> None:
        from resusbot.telegram import study_handlers as sh

        user_data: dict = {}
        old, new = (
            MagicMock(message_id=10, **{"chat.id": 1}),
            MagicMock(message_id=11, **{"chat.id": 1}),
        )
        sh._store_pages(user_data, old, ["sepse 1", "sepse 2"])
        sh._store_pages(user_data, new, ["AVC 1", "AVC 2"])

        update, context = MagicMock(), MagicMock()
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = edit = AsyncMock()
        update.callback_query.data = "study_page:1"
        update.callback_query.message = old
        context.user_data = user_data
        await sh.study_page_callback(update, context)
        assert edit.call_args[0][0] == "sepse 2"

        for i in range(20, 20 + sh._MAX_STORED_LESSONS):
            sh._store_pages(user_data, MagicMock(message_id=i, **{"chat.id": 1}), ["a", "b"])
        await sh.study_page_callback(update, context)
        assert "expirada" in edit.call_args[0][0]

    def test_citation_is_valid_markdown_v2(self, sample_pedagogical_response) -> None:
        cited = sample_pedagogical_response.model_copy(
            update={
                "citations": [
                    Citation(source="SSC", section="Vasopressores", url="https://a.b/c-d")
                ]
            }
        )
        page = format_pedagogical_response(cited)[2]
        assert (
            "\\[1\\] SSC \\| Vasopressores\n" in page
        )  # "|" solto faz o Telegram recusar a mensagem
        assert "https://a\\.b/c\\-d" in page
        assert "p\\." not in page.split("Fontes")[1].split("https")[0]
