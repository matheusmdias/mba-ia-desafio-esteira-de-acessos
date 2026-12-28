"""API da esteira de acessos, no contrato do enunciado.

POST /pedidos                       201  abre um pedido em texto livre
POST /pedidos/{pedido_id}/respostas 200  responde a pendência aberta (409 se não for ela)
GET  /pedidos/{pedido_id}           200  situação, pendência, pedido e acessos
GET  /pedidos/{pedido_id}/trilha    200  trilha de auditoria em ordem
Rotas com {pedido_id} respondem 404 quando o pedido não existe.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from pydantic import BaseModel, Field

from esteira.config import carregar_config
from esteira.diretorio import DiretorioMCP
from esteira.plugin_trilha import PluginTrilha
from esteira.politica import Politica
from esteira.recursos import Recursos, configurar
from esteira.servico import PedidoNaoEncontrado, PendenciaInexistente, RespostaInvalida, ServicoPedidos
from esteira.sistemas import SistemaIndisponivel
from esteira.trilha import Trilha
from esteira.workflow import criar_workflow

logger = logging.getLogger("esteira")


class NovoPedido(BaseModel):
    texto: str = Field(min_length=1)


class NovaResposta(BaseModel):
    pendencia_id: str
    resposta: dict[str, Any]


def _silenciar_falhas_esperadas() -> None:
    """Falha passageira de sistema é repetida pela RetryConfig; não precisa de traceback no console."""

    def filtro(registro: logging.LogRecord) -> bool:
        return not (registro.exc_info and isinstance(registro.exc_info[1], SistemaIndisponivel))

    logging.getLogger("google_adk.google.adk.workflow._node_runner").addFilter(filtro)


@asynccontextmanager
async def ciclo_de_vida(app: FastAPI) -> AsyncIterator[None]:
    config = carregar_config()
    trilha = Trilha(config.caminho_trilha)
    config.caminho_sessoes.parent.mkdir(parents=True, exist_ok=True)
    sessoes = SqliteSessionService(str(config.caminho_sessoes))
    async with httpx.AsyncClient(base_url=config.sistemas_url, timeout=httpx.Timeout(30.0)) as http:
        configurar(
            Recursos(
                config=config,
                trilha=trilha,
                politica=Politica.carregar(config.caminho_politica),
                diretorio=DiretorioMCP(config.diretorio_url),
                http=http,
            )
        )
        aplicacao = App(name="esteira_de_acessos", root_agent=criar_workflow(config), plugins=[PluginTrilha(trilha)])
        runner = Runner(app=aplicacao, session_service=sessoes)
        app.state.servico = ServicoPedidos(runner, sessoes, trilha)
        logger.info("esteira pronta: modelo %s (reservas %s)", config.modelo, ", ".join(config.modelos_reserva))
        yield
    trilha.fechar()


app = FastAPI(title="Esteira de acessos da Nimbus", lifespan=ciclo_de_vida)


@app.exception_handler(PedidoNaoEncontrado)
async def _nao_encontrado(request: Request, erro: PedidoNaoEncontrado) -> JSONResponse:
    return JSONResponse(status_code=404, content={"erro": "pedido não encontrado"})


@app.exception_handler(PendenciaInexistente)
async def _sem_pendencia(request: Request, erro: PendenciaInexistente) -> JSONResponse:
    return JSONResponse(status_code=409, content={"erro": "não existe pendência com esse id nesse pedido"})


@app.exception_handler(RespostaInvalida)
async def _resposta_invalida(request: Request, erro: RespostaInvalida) -> JSONResponse:
    return JSONResponse(status_code=422, content={"erro": "resposta inválida para esta pendência", "detalhes": str(erro)})


def _servico(request: Request) -> ServicoPedidos:
    return request.app.state.servico


@app.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: NovoPedido, request: Request) -> dict[str, Any]:
    return await _servico(request).abrir(corpo.texto)


@app.post("/pedidos/{pedido_id}/respostas")
async def responder_pendencia(pedido_id: str, corpo: NovaResposta, request: Request) -> dict[str, Any]:
    return await _servico(request).responder(pedido_id, corpo.pendencia_id, corpo.resposta)


@app.get("/pedidos/{pedido_id}")
async def consultar_pedido(pedido_id: str, request: Request) -> dict[str, Any]:
    return await _servico(request).consultar(pedido_id)


@app.get("/pedidos/{pedido_id}/trilha")
async def consultar_trilha(pedido_id: str, request: Request) -> list[dict[str, Any]]:
    return await _servico(request).trilha(pedido_id)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("google_adk").setLevel(logging.WARNING)
    logging.getLogger("google_genai.models").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("mcp").setLevel(logging.WARNING)
    _silenciar_falhas_esperadas()
    config = carregar_config()
    uvicorn.run(app, host=config.host, port=config.porta)


if __name__ == "__main__":
    main()
