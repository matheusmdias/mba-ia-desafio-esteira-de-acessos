"""Clientes dos quatro sistemas da Nimbus com efeito exatamente uma vez (garantia 3).

Cada sistema trata a chamada repetida de um jeito, então cada operação aqui
tem a sua defesa:

- e-mail: POST responde 409 se a conta já existe, então repetir é seguro;
- GitHub: PUT é idempotente (`ja_era_membro`);
- chat: POST cria um registro por chamada, então toda adição leva o
  cabeçalho Idempotency-Key, fixo por pedido, canal e pessoa;
- nuvem: POST cria uma atribuição por chamada e não tem chave, então antes de
  cada POST o estado é lido em GET /nuvem/papeis?email=...; se uma tentativa
  anterior gravou e respondeu 504, a leitura mostra o papel e o POST não sai.

Toda escrita é precedida de uma leitura do estado atual (leituras não sofrem
falha injetada e não levam os 800 ms das escritas). 503, 504, prazo esgotado
ou conexão recusada viram `SistemaIndisponivel`, que a RetryConfig do nó
repete; como cada operação confere o estado antes de escrever, repetir o nó
inteiro nunca duplica efeito.
"""

import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

# Recebe cada chamada feita aos sistemas, para a trilha de auditoria.
Registrador = Callable[[dict[str, Any]], None]


class SistemaIndisponivel(Exception):
    """Falha transitória: 503, 504, prazo esgotado ou erro de rede. O nó é repetido."""


class ErroDeSistema(Exception):
    """Resposta inesperada que repetir não resolve (por exemplo, 422)."""


def _segmento(valor: str) -> str:
    return quote(valor, safe="@")


class ClienteNimbus:
    """Faz as chamadas HTTP e registra cada uma com o resultado na trilha."""

    def __init__(self, http: httpx.AsyncClient, registrar: Registrador) -> None:
        self._http = http
        self._registrar = registrar

    async def chamar(
        self,
        sistema: str,
        operacao: str,
        metodo: str,
        caminho: str,
        recurso: str,
        *,
        json: Any = None,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        inicio = time.monotonic()
        detalhe: dict[str, Any] = {
            "sistema": sistema,
            "operacao": operacao,
            "metodo": metodo,
            "caminho": caminho,
            "recurso": recurso,
        }
        if headers and "Idempotency-Key" in headers:
            detalhe["idempotency_key"] = headers["Idempotency-Key"]
        try:
            resposta = await self._http.request(metodo, caminho, json=json, params=params, headers=headers)
        except httpx.HTTPError as erro:
            detalhe.update(status=None, resultado="erro_de_rede", erro=f"{type(erro).__name__}: {erro}")
            detalhe["duracao_ms"] = round((time.monotonic() - inicio) * 1000)
            self._registrar(detalhe)
            raise SistemaIndisponivel(f"{sistema} {metodo} {caminho}: {type(erro).__name__}") from erro
        detalhe["status"] = resposta.status_code
        detalhe["duracao_ms"] = round((time.monotonic() - inicio) * 1000)
        detalhe["resultado"] = _resultado(metodo, resposta)
        self._registrar(detalhe)
        if resposta.status_code >= 500:
            raise SistemaIndisponivel(f"{sistema} {metodo} {caminho}: HTTP {resposta.status_code}")
        return resposta


def _resultado(metodo: str, resposta: httpx.Response) -> str:
    """O que a chamada fez, para a trilha."""
    status = resposta.status_code
    if status == 503:
        return "indisponivel_sem_efeito"
    if status == 504:
        return "sem_confirmacao_pode_ter_gravado"
    if status >= 500:
        return "erro_do_sistema"
    if metodo == "GET":
        return "leitura"
    if status == 201:
        return "criado"
    if status == 200 and metodo == "PUT":
        return "ja_existia" if resposta.json().get("ja_era_membro") else "criado"
    if status in (200, 409):
        return "ja_existia"
    if status == 204:
        return "removido"
    if status == 404:
        return "nao_encontrado"
    return f"http_{status}"


class Email:
    def __init__(self, cliente: ClienteNimbus) -> None:
        self._c = cliente

    async def conta_existe(self, email: str) -> bool:
        resposta = await self._c.chamar("email", "listar_contas", "GET", "/email/contas", "*")
        return email in resposta.json()["contas"]

    async def garantir_conta(self, email: str) -> str:
        if await self.conta_existe(email):
            return "ja_existia"
        resposta = await self._c.chamar("email", "criar_conta", "POST", "/email/contas", email, json={"email": email})
        if resposta.status_code == 201:
            return "criado"
        if resposta.status_code == 409:
            return "ja_existia"
        raise ErroDeSistema(f"e-mail respondeu {resposta.status_code} ao criar {email}")

    async def remover_conta(self, email: str) -> str:
        if not await self.conta_existe(email):
            return "nao_existia"
        caminho = f"/email/contas/{_segmento(email)}"
        resposta = await self._c.chamar("email", "remover_conta", "DELETE", caminho, email)
        if resposta.status_code == 204:
            return "removido"
        if resposta.status_code == 404:
            return "nao_existia"
        raise ErroDeSistema(f"e-mail respondeu {resposta.status_code} ao remover {email}")


class GitHub:
    def __init__(self, cliente: ClienteNimbus) -> None:
        self._c = cliente

    async def e_membro(self, time: str, email: str) -> bool:
        caminho = f"/github/times/{_segmento(time)}/membros"
        resposta = await self._c.chamar("github", "listar_membros", "GET", caminho, time)
        return email in resposta.json()["membros"]

    async def garantir_membro(self, time: str, email: str) -> str:
        if await self.e_membro(time, email):
            return "ja_existia"
        caminho = f"/github/times/{_segmento(time)}/membros/{_segmento(email)}"
        resposta = await self._c.chamar("github", "adicionar_membro", "PUT", caminho, time)
        if resposta.status_code == 200:
            return "ja_existia" if resposta.json().get("ja_era_membro") else "criado"
        raise ErroDeSistema(f"github respondeu {resposta.status_code} ao adicionar {email} em {time}")

    async def remover_membro(self, time: str, email: str) -> str:
        if not await self.e_membro(time, email):
            return "nao_existia"
        caminho = f"/github/times/{_segmento(time)}/membros/{_segmento(email)}"
        resposta = await self._c.chamar("github", "remover_membro", "DELETE", caminho, time)
        if resposta.status_code == 204:
            return "removido"
        raise ErroDeSistema(f"github respondeu {resposta.status_code} ao remover {email} de {time}")


class Chat:
    def __init__(self, cliente: ClienteNimbus) -> None:
        self._c = cliente

    async def registros_de(self, canal: str, email: str) -> list[dict[str, Any]]:
        caminho = f"/chat/canais/{_segmento(canal)}/membros"
        resposta = await self._c.chamar("chat", "listar_membros", "GET", caminho, canal)
        return [r for r in resposta.json()["registros"] if r["email"] == email]

    async def garantir_membro(self, canal: str, email: str, chave: str) -> str:
        """`chave` é a Idempotency-Key: a mesma em todas as tentativas desta adição."""
        if await self.registros_de(canal, email):
            return "ja_existia"
        caminho = f"/chat/canais/{_segmento(canal)}/membros"
        resposta = await self._c.chamar(
            "chat", "adicionar_membro", "POST", caminho, canal, json={"email": email}, headers={"Idempotency-Key": chave}
        )
        if resposta.status_code == 201:
            return "criado"
        if resposta.status_code == 200:
            return "ja_existia"
        raise ErroDeSistema(f"chat respondeu {resposta.status_code} ao adicionar {email} em {canal}")

    async def remover_membro(self, canal: str, email: str) -> str:
        if not await self.registros_de(canal, email):
            return "nao_existia"
        caminho = f"/chat/canais/{_segmento(canal)}/membros/{_segmento(email)}"
        resposta = await self._c.chamar("chat", "remover_membro", "DELETE", caminho, canal)
        if resposta.status_code == 204:
            return "removido"
        raise ErroDeSistema(f"chat respondeu {resposta.status_code} ao remover {email} de {canal}")


class Nuvem:
    def __init__(self, cliente: ClienteNimbus) -> None:
        self._c = cliente

    async def atribuicoes(self, email: str) -> list[dict[str, Any]]:
        resposta = await self._c.chamar(
            "nuvem", "listar_atribuicoes", "GET", "/nuvem/papeis", email, params={"email": email}
        )
        return [a for a in resposta.json()["atribuicoes"] if a["email"] == email]

    async def garantir_papel(self, email: str, papel: str) -> str:
        # Sem chave de idempotência: a leitura logo antes do POST é o que impede
        # repetir uma atribuição que já foi gravada por uma tentativa com 504.
        if any(a["papel"] == papel for a in await self.atribuicoes(email)):
            return "ja_existia"
        corpo = {"email": email, "papel": papel}
        resposta = await self._c.chamar("nuvem", "atribuir_papel", "POST", "/nuvem/papeis", papel, json=corpo)
        if resposta.status_code == 201:
            return "criado"
        raise ErroDeSistema(f"nuvem respondeu {resposta.status_code} ao atribuir {papel} a {email}")

    async def remover_atribuicao(self, id_atribuicao: str, papel: str) -> str:
        caminho = f"/nuvem/papeis/{_segmento(id_atribuicao)}"
        resposta = await self._c.chamar("nuvem", "remover_atribuicao", "DELETE", caminho, papel)
        if resposta.status_code == 204:
            return "removido"
        if resposta.status_code == 404:
            return "nao_existia"
        raise ErroDeSistema(f"nuvem respondeu {resposta.status_code} ao remover {id_atribuicao}")
