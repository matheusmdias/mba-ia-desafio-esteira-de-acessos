"""Cliente do diretório da Nimbus pelo servidor MCP.

O diretório só é lido por aqui, com as ferramentas listar_times,
consultar_time, listar_cargos e consultar_colaborador do servidor MCP. A
solução nunca lê o arquivo de dados do diretório direto.
"""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

# Recebe (ferramenta, argumentos, resultado) de cada consulta, para a trilha.
Observador = Callable[[str, dict[str, Any], dict[str, Any]], None]


class ErroDiretorio(Exception):
    """O servidor MCP do diretório falhou ou respondeu algo inesperado."""


class ConsultaDiretorio:
    def __init__(self, sessao: ClientSession, observador: Observador | None) -> None:
        self._sessao = sessao
        self._observador = observador

    async def _chamar(self, ferramenta: str, argumentos: dict[str, Any]) -> dict[str, Any]:
        resultado = await self._sessao.call_tool(ferramenta, argumentos)
        if resultado.isError:
            raise ErroDiretorio(f"{ferramenta} falhou: {resultado.content}")
        dados = resultado.structuredContent
        if dados is None:
            texto = "".join(getattr(item, "text", "") for item in resultado.content)
            dados = json.loads(texto)
        if set(dados) == {"result"} and isinstance(dados["result"], dict):
            dados = dados["result"]
        if self._observador:
            self._observador(ferramenta, argumentos, dados)
        return dados

    async def listar_times(self) -> list[dict[str, Any]]:
        return (await self._chamar("listar_times", {}))["times"]

    async def consultar_time(self, nome_ou_id: str) -> dict[str, Any] | None:
        dados = await self._chamar("consultar_time", {"nome_ou_id": nome_ou_id})
        return dados if dados.get("encontrado") else None

    async def listar_cargos(self) -> dict[str, Any]:
        """Devolve {"cargos": [{"id", "nome"}], "niveis": [...]}."""
        return await self._chamar("listar_cargos", {})

    async def consultar_colaborador(self, nome_ou_email: str) -> dict[str, Any] | None:
        dados = await self._chamar("consultar_colaborador", {"nome_ou_email": nome_ou_email})
        return dados if dados.get("encontrado") else None

    async def catalogo(self) -> dict[str, Any]:
        cargos = await self.listar_cargos()
        return {"times": await self.listar_times(), "cargos": cargos["cargos"], "niveis": cargos["niveis"]}


class DiretorioMCP:
    def __init__(self, url: str) -> None:
        self._url = url

    @asynccontextmanager
    async def consulta(self, observador: Observador | None = None) -> AsyncIterator[ConsultaDiretorio]:
        async with streamable_http_client(self._url) as (leitura, escrita, _), ClientSession(leitura, escrita) as sessao:
            await sessao.initialize()
            yield ConsultaDiretorio(sessao, observador)
