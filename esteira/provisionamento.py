"""O que cada ramo de sistema faz na admissão e no desligamento.

As funções aqui são seguras para repetir do início: cada item confere o
estado atual antes de escrever (ver `esteira.sistemas`). É isso que permite
usar a RetryConfig do ADK, que repete o nó inteiro, sem duplicar efeito.

Dentro de um ramo, recursos diferentes (canais, papéis, times) são escritos
ao mesmo tempo: cada recurso tem um único escritor e `em_conjunto` só devolve
depois que todas as escritas terminaram, então nenhuma fica em voo quando a
RetryConfig repete o nó.
"""

import asyncio
from collections.abc import Awaitable
from typing import Any

from esteira.politica import Politica
from esteira.recursos import recursos
from esteira.sistemas import Chat, ClienteNimbus, Email, GitHub, Nuvem, SistemaIndisponivel


def cliente_para(pedido_id: str, origem: str, tentativa: int) -> ClienteNimbus:
    trilha = recursos().trilha

    def registrar(chamada: dict[str, Any]) -> None:
        trilha.registrar(pedido_id, "chamada_sistema", {**chamada, "no": origem, "tentativa_do_no": tentativa})

    return ClienteNimbus(recursos().http, registrar)


def chave_de_idempotencia(pedido_id: str, canal: str, email: str) -> str:
    """Mesma chave em todas as tentativas de adicionar esta pessoa a este canal neste pedido."""
    return f"esteira:{pedido_id}:{canal}:{email}"


async def em_conjunto[T](operacoes: list[Awaitable[T]]) -> list[T]:
    """Roda as operações juntas e só propaga falha depois que todas terminaram.

    Erro que repetir não resolve tem prioridade sobre `SistemaIndisponivel`,
    para a RetryConfig não insistir à toa.
    """
    resultados = await asyncio.gather(*operacoes, return_exceptions=True)
    falhas = [r for r in resultados if isinstance(r, BaseException)]
    if falhas:
        falhas.sort(key=lambda erro: isinstance(erro, SistemaIndisponivel))
        raise falhas[0]
    return resultados


async def garantir(cliente: ClienteNimbus, pedido_id: str, email: str, acesso: dict[str, Any]) -> str:
    sistema, recurso = acesso["sistema"], acesso["recurso"]
    if sistema == "email":
        return await Email(cliente).garantir_conta(recurso)
    if sistema == "github":
        return await GitHub(cliente).garantir_membro(recurso, email)
    if sistema == "chat":
        return await Chat(cliente).garantir_membro(recurso, email, chave_de_idempotencia(pedido_id, recurso, email))
    if sistema == "nuvem":
        return await Nuvem(cliente).garantir_papel(email, recurso)
    raise ValueError(f"sistema desconhecido: {sistema}")


async def garantir_itens(cliente: ClienteNimbus, pedido_id: str, email: str, itens: list[dict[str, Any]]) -> list[str]:
    """Garante cada acesso da lista (sem repetir efeito) e devolve os rótulos garantidos."""
    await em_conjunto([garantir(cliente, pedido_id, email, acesso) for acesso in itens])
    return [f"{acesso['sistema']}:{acesso['recurso']}" for acesso in itens]


async def acessos_atuais(cliente: ClienteNimbus, email: str, politica: Politica) -> list[dict[str, Any]]:
    """Lê, sem escrever nada, o que a pessoa tem hoje nos quatro sistemas."""
    escopo = politica.escopo_de_revogacao()
    atuais: list[dict[str, Any]] = []
    if await Email(cliente).conta_existe(email):
        atuais.append({"sistema": "email", "recurso": email})
    for time in escopo["github"]:
        if await GitHub(cliente).e_membro(time, email):
            atuais.append({"sistema": "github", "recurso": time})
    for canal in escopo["chat"]:
        if await Chat(cliente).registros_de(canal, email):
            atuais.append({"sistema": "chat", "recurso": canal})
    papeis = {a["papel"] for a in await Nuvem(cliente).atribuicoes(email)}
    atuais += [{"sistema": "nuvem", "recurso": papel} for papel in sorted(papeis)]
    return atuais


async def revogar(cliente: ClienteNimbus, sistema: str, email: str, politica: Politica) -> list[str]:
    """Deixa a pessoa sem nenhum acesso no sistema. Só toca registros com o e-mail dela."""
    escopo = politica.escopo_de_revogacao()
    if sistema == "email":
        removido = await Email(cliente).remover_conta(email) == "removido"
        return [f"email:{email}"] if removido else []
    if sistema == "github":
        times = escopo["github"]
        resultados = await em_conjunto([GitHub(cliente).remover_membro(time, email) for time in times])
        return [f"github:{time}" for time, r in zip(times, resultados, strict=True) if r == "removido"]
    if sistema == "chat":
        canais = escopo["chat"]
        resultados = await em_conjunto([Chat(cliente).remover_membro(canal, email) for canal in canais])
        return [f"chat:{canal}" for canal, r in zip(canais, resultados, strict=True) if r == "removido"]
    if sistema == "nuvem":
        nuvem = Nuvem(cliente)
        atribuicoes = await nuvem.atribuicoes(email)
        resultados = await em_conjunto([nuvem.remover_atribuicao(a["id"], a["papel"]) for a in atribuicoes])
        return [f"nuvem:{a['papel']}" for a, r in zip(atribuicoes, resultados, strict=True) if r == "removido"]
    raise ValueError(f"sistema desconhecido: {sistema}")
