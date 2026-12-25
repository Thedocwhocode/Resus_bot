"""Modelos de linguagem do bot, num lugar só: trocar de modelo é mudar uma variável de ambiente."""

from typing import Any

import structlog
from agno.agent import Agent
from agno.models.base import Model
from agno.models.deepseek import DeepSeek
from agno.models.groq import Groq
from agno.run.base import RunStatus
from pydantic import BaseModel

from resusbot.config import settings

log: structlog.stdlib.BoundLogger = structlog.get_logger(__name__)


class LLMError(Exception):
    """O modelo falhou ou respondeu fora do formato pedido."""


def fast_model() -> Model:
    """Groq: rápido e barato, para interpretar a pergunta."""
    return Groq(
        id=settings.groq_model_id, api_key=settings.groq_api_key, temperature=0.0, timeout=20
    )


def synthesis_model() -> Model:
    """DeepSeek: escreve a aula do pipeline de estudo."""
    return DeepSeek(id=settings.deepseek_model_id, api_key=settings.deepseek_api_key, timeout=180.0)


async def ask[T: BaseModel](
    model: Model, instructions: str, prompt: str, schema: type[T], name: str
) -> T:
    """
    Uma pergunta, uma resposta no formato de `schema`.

    O agente nasce e morre na chamada: guardar um só para todos misturaria as instruções de usuários
    simultâneos.
    """
    agent = Agent(
        name=name,
        model=model,
        instructions=instructions,
        output_schema=schema,
        use_json_mode=True,
        resolve_in_context=False,  # chaves no texto recuperado não são variáveis
        telemetry=False,
    )
    try:
        run: Any = await agent.arun(prompt)
    except Exception as exc:
        log.warning("llm_failed", agent=name, error=f"{type(exc).__name__}: {exc}"[:300])
        raise LLMError(name) from exc
    # O Agno 2 não levanta exceção quando o provedor falha: devolve o erro como se fosse o conteúdo.
    if run.status == RunStatus.error or not isinstance(run.content, schema):
        log.warning(
            "llm_bad_output", agent=name, status=str(run.status), content=str(run.content)[:300]
        )
        raise LLMError(name)
    return run.content
