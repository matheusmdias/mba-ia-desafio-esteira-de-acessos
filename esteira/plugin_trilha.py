"""Plugin do ADK que leva para a trilha o que o framework vê passar.

Ele registra as perguntas ao RH e os pedidos de aprovação (RequestInput), as
respostas recebidas pela API, as falhas de nó (cada uma vira uma nova tentativa da RetryConfig), as
saídas dos nós e cada chamada ao modelo.

Limitação contornada: a saída do agente não chega ao plugin como saída de nó
(o Runner limpa `event.output` dos eventos com `message_as_output` antes de
chamar `on_event_callback`). Por isso o pedido estruturado entra na trilha
pelo nó `conferir_pedido`, que recebe essa saída como entrada, e aqui só fica
o texto bruto que o modelo devolveu.
"""

import time
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

from esteira.trilha import Trilha

PEDIDO_DE_ENTRADA = "adk_request_input"


def _nome_do_no(event: Event) -> str:
    caminho = event.node_info.path or ""
    return caminho.rsplit("/", 1)[-1].split("@", 1)[0]


def _argumentos_da_pendencia(eventos: list[Event], pendencia_id: str) -> dict[str, Any]:
    for evento in eventos:
        for chamada in evento.get_function_calls():
            if chamada.name == PEDIDO_DE_ENTRADA and chamada.id == pendencia_id:
                return dict(chamada.args or {})
    return {}


class PluginTrilha(BasePlugin):
    def __init__(self, trilha: Trilha) -> None:
        super().__init__(name="trilha_de_auditoria")
        self._trilha = trilha
        self._inicio_modelo: dict[str, float] = {}

    async def on_user_message_callback(
        self, *, invocation_context: InvocationContext, user_message: types.Content
    ) -> types.Content | None:
        pedido_id = invocation_context.session.id
        for parte in user_message.parts or []:
            resposta = parte.function_response
            if resposta is None or resposta.name != PEDIDO_DE_ENTRADA:
                continue
            argumentos = _argumentos_da_pendencia(invocation_context.session.events, resposta.id)
            tipo = (argumentos.get("payload") or {}).get("tipo")
            etapa = "resposta_do_gestor" if tipo == "aprovacao" else "resposta_do_rh"
            self._trilha.registrar(
                pedido_id,
                etapa,
                {"pendencia_id": resposta.id, "pergunta": argumentos.get("message"), "resposta": resposta.response},
            )
        return None

    async def on_event_callback(self, *, invocation_context: InvocationContext, event: Event) -> Event | None:
        pedido_id = invocation_context.session.id
        for chamada in event.get_function_calls():
            if chamada.name == PEDIDO_DE_ENTRADA:
                argumentos = dict(chamada.args or {})
                tipo = (argumentos.get("payload") or {}).get("tipo")
                self._trilha.registrar(
                    pedido_id,
                    "aprovacao_solicitada" if tipo == "aprovacao" else "pergunta_ao_rh",
                    {
                        "pendencia_id": chamada.id,
                        "no": _nome_do_no(event),
                        "mensagem": argumentos.get("message"),
                        **(argumentos.get("payload") or {}),
                    },
                )
        if event.error_code:
            self._trilha.registrar(
                pedido_id,
                "falha_de_no",
                {"no": _nome_do_no(event), "erro": event.error_code, "mensagem": event.error_message},
            )
        if event.output is not None and not _nome_do_no(event).startswith("juncao"):
            self._trilha.registrar(pedido_id, "no_concluido", {"no": _nome_do_no(event), "saida": event.output})
        return None

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        self._inicio_modelo[callback_context.session.id] = time.monotonic()
        return None

    async def after_model_callback(
        self, *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> LlmResponse | None:
        if llm_response.partial:
            return None
        pedido_id = callback_context.session.id
        inicio = self._inicio_modelo.pop(pedido_id, None)
        partes = llm_response.content.parts if llm_response.content and llm_response.content.parts else []
        uso = llm_response.usage_metadata
        self._trilha.registrar(
            pedido_id,
            "chamada_ao_modelo",
            {
                "agente": callback_context.agent_name,
                "modelo": llm_response.model_version,
                "duracao_ms": round((time.monotonic() - inicio) * 1000) if inicio else None,
                "tokens": uso.total_token_count if uso else None,
                "texto": "".join(p.text for p in partes if p.text and not p.thought),
            },
        )
        return None

    async def on_model_error_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest, error: Exception
    ) -> LlmResponse | None:
        self._trilha.registrar(
            callback_context.session.id,
            "erro_do_modelo",
            {"agente": callback_context.agent_name, "modelo": llm_request.model, "erro": f"{type(error).__name__}: {error}"[:500]},
        )
        return None
