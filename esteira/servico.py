"""Execução dos pedidos: abre, retoma e consulta, sempre pelo Runner do ADK.

Cada pedido é uma sessão do ADK, persistida em SQLite (`SqliteSessionService`).
A pausa para o humano é um `RequestInput`: vira um evento com a chamada de
função `adk_request_input` e o Runner devolve o controle. Responder é enviar
ao Runner uma mensagem com a `FunctionResponse` de mesmo id; o Runner acha a
invocação pausada pelo id, reconstrói o estado do grafo a partir dos eventos
gravados (nós concluídos não rodam de novo) e segue do nó que esperava. Como
tudo está no banco, isso funciona também depois de reiniciar a API.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from google.adk.events import Event
from google.adk.runners import Runner
from google.adk.sessions.base_session_service import BaseSessionService
from google.genai import types
from pydantic import ValidationError

from esteira.conferencia import CAMPOS
from esteira.modelos import DecisaoGestor, RespostaRH
from esteira.trilha import Trilha
from esteira.workflow import acessos_do_estado

USUARIO = "rh"
PEDIDO_DE_ENTRADA = "adk_request_input"


class PedidoNaoEncontrado(Exception):
    pass


class PendenciaInexistente(Exception):
    pass


class RespostaInvalida(Exception):
    pass


def pendencia_aberta(eventos: Iterable[Event]) -> dict[str, Any] | None:
    """A última chamada `adk_request_input` sem `FunctionResponse` correspondente."""
    abertas: dict[str, dict[str, Any]] = {}
    respondidas: set[str] = set()
    for evento in eventos:
        for chamada in evento.get_function_calls():
            if chamada.name == PEDIDO_DE_ENTRADA and chamada.id:
                abertas[chamada.id] = dict(chamada.args or {})
        for resposta in evento.get_function_responses():
            if resposta.id:
                respondidas.add(resposta.id)
    pendentes = [(pid, argumentos) for pid, argumentos in abertas.items() if pid not in respondidas]
    if not pendentes:
        return None
    pid, argumentos = pendentes[-1]
    payload = argumentos.get("payload") or {}
    pendencia = {"id": pid, "tipo": payload.get("tipo"), "mensagem": argumentos.get("message")}
    if payload.get("tipo") == "aprovacao":
        pendencia["gestor"] = payload.get("gestor")
        pendencia["acessos_sensiveis"] = payload.get("acessos_sensiveis")
    return pendencia


class ServicoPedidos:
    def __init__(self, runner: Runner, sessoes: BaseSessionService, trilha: Trilha) -> None:
        self._runner = runner
        self._sessoes = sessoes
        self._trilha = trilha
        self._travas: dict[str, asyncio.Lock] = {}

    def _trava(self, pedido_id: str) -> asyncio.Lock:
        return self._travas.setdefault(pedido_id, asyncio.Lock())

    async def _sessao(self, pedido_id: str):
        sessao = await self._sessoes.get_session(app_name=self._runner.app_name, user_id=USUARIO, session_id=pedido_id)
        if sessao is None:
            raise PedidoNaoEncontrado(pedido_id)
        return sessao

    async def _exclusivo(self, pedido_id: str, operacao: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        """Roda a operação com a trava do pedido, numa tarefa protegida de cancelamento.

        Se o cliente HTTP desistir no meio, o workflow termina mesmo assim e a
        trava só é liberada no fim, então nenhuma outra chamada pega o pedido
        pela metade.
        """

        async def com_trava() -> dict[str, Any]:
            async with self._trava(pedido_id):
                return await operacao()

        return await asyncio.shield(asyncio.create_task(com_trava()))

    async def _executar(self, pedido_id: str, mensagem: types.Content) -> None:
        """Roda o workflow até concluir ou pausar esperando um humano."""
        try:
            async for _ in self._runner.run_async(user_id=USUARIO, session_id=pedido_id, new_message=mensagem):
                pass
        except Exception as erro:
            descricao = f"{type(erro).__name__}: {erro}"[:1000]
            self._trilha.marcar_falha(pedido_id, descricao)
            self._trilha.registrar(pedido_id, "pedido_falhou", {"erro": descricao})

    async def abrir(self, texto: str) -> dict[str, Any]:
        pedido_id = uuid.uuid4().hex
        self._trilha.criar_pedido(pedido_id)
        self._trilha.registrar(pedido_id, "pedido_recebido", {"texto": texto})
        await self._sessoes.create_session(app_name=self._runner.app_name, user_id=USUARIO, session_id=pedido_id)

        async def operacao() -> dict[str, Any]:
            await self._executar(pedido_id, types.Content(role="user", parts=[types.Part(text=texto)]))
            return await self._resumo(pedido_id)

        return await self._exclusivo(pedido_id, operacao)

    async def responder(self, pedido_id: str, pendencia_id: str, resposta: dict[str, Any]) -> dict[str, Any]:
        async def operacao() -> dict[str, Any]:
            sessao = await self._sessao(pedido_id)
            pendencia = None if self._trilha.falhou(pedido_id) else pendencia_aberta(sessao.events)
            if pendencia is None or pendencia["id"] != pendencia_id:
                raise PendenciaInexistente(pendencia_id)
            try:
                if pendencia["tipo"] == "aprovacao":
                    conteudo = DecisaoGestor.model_validate(resposta).model_dump()
                else:
                    conteudo = RespostaRH.model_validate(resposta).model_dump()
            except ValidationError as erro:
                raise RespostaInvalida(str(erro)) from erro
            # Retomada: a FunctionResponse com o id da pendência volta para o
            # Runner, que acha a invocação pausada e segue do nó que esperava.
            parte = types.Part(
                function_response=types.FunctionResponse(id=pendencia_id, name=PEDIDO_DE_ENTRADA, response=conteudo)
            )
            await self._executar(pedido_id, types.Content(role="user", parts=[parte]))
            return await self._resumo(pedido_id)

        return await self._exclusivo(pedido_id, operacao)

    async def consultar(self, pedido_id: str) -> dict[str, Any]:
        return await self._exclusivo(pedido_id, lambda: self._resumo(pedido_id))

    async def trilha(self, pedido_id: str) -> list[dict[str, Any]]:
        if not self._trilha.existe(pedido_id):
            await self._sessao(pedido_id)
        return self._trilha.listar(pedido_id)

    async def _resumo(self, pedido_id: str) -> dict[str, Any]:
        sessao = await self._sessao(pedido_id)
        estado = sessao.state
        pendencia = pendencia_aberta(sessao.events)
        if self._trilha.falhou(pedido_id):
            situacao, pendencia = "falhou", None
        elif pendencia is not None:
            situacao = "aguardando_resposta"
        elif estado.get("concluido"):
            situacao = "concluido"
        else:
            situacao = "falhou"
        pedido = estado.get("pedido") or {}
        return {
            "pedido_id": pedido_id,
            "situacao": situacao,
            "pendencia": pendencia,
            "pedido": {campo: pedido.get(campo) for campo in CAMPOS},
            "acessos": acessos_do_estado(estado),
        }
