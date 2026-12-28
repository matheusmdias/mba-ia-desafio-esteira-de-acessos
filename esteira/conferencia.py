"""Conferência do pedido extraído pelo agente contra o diretório (via MCP).

O agente só propõe valores. Aqui o código decide se o pedido está completo:
time, cargo e nível precisam existir no diretório (e, no desligamento, a
pessoa precisa ser colaboradora ativa). O que falta ou não existe vira uma
pergunta ao RH, sem chute e sem nenhum efeito nos sistemas.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from esteira.diretorio import ConsultaDiretorio
from esteira.texto import endereco_email, normalizar, partes_do_nome

CAMPOS = ("tipo", "pessoa", "time", "cargo", "nivel")

# Expressões de cargo ("engenheira de dados", "analista de produto") saem do
# texto antes de procurar o time, para "dados" do cargo não valer como time.
_EXPRESSAO_DE_CARGO = re.compile(r"\b(engenheir|analist|desenvolvedor|cientist)\w*\s+de\s+\w+")


@dataclass
class Conferencia:
    pedido: dict[str, Any]
    pronto: bool
    email: str | None = None
    gestor: dict[str, Any] | None = None
    faltando: list[str] = field(default_factory=list)
    mensagem: str | None = None


def _raiz(palavra: str) -> str:
    """Raiz simples para casar singular/plural e masculino/feminino."""
    if len(palavra) > 4 and palavra.endswith(("os", "as")):
        return palavra[:-2]
    if len(palavra) > 4 and palavra.endswith(("o", "a", "s")):
        return palavra[:-1]
    return palavra


def _chave(termo: str) -> str:
    """Chave de comparação: "Engenheira de Software" e "engenheiro-de-software" dão a mesma chave."""
    return "-".join(_raiz(p) for p in re.split(r"[\s_-]+", normalizar(termo)) if p)


def time_citado(time: dict[str, Any], textos: list[str]) -> bool:
    """O time aparece escrito no pedido ou nas respostas do RH?

    Defesa contra o modelo deduzir um time que ninguém escreveu: o time só vale
    se o id ou o nome dele estiver no texto do RH.
    """
    texto = _EXPRESSAO_DE_CARGO.sub(" ", " ".join(normalizar(t) for t in textos))
    for termo in (time["id"], time["nome"]):
        raiz = _raiz(normalizar(termo))
        if raiz and re.search(rf"\b{re.escape(raiz)}", texto):
            return True
    return False


def _limpo(valor: Any) -> str | None:
    if not isinstance(valor, str):
        return None
    valor = valor.strip()
    return valor or None


async def conferir_pedido(
    extraido: dict[str, Any] | None, textos: list[str], ultima_pergunta: dict[str, Any] | None, consulta: ConsultaDiretorio
) -> Conferencia:
    bruto = {campo: _limpo((extraido or {}).get(campo)) for campo in CAMPOS}
    pedido: dict[str, Any] = {campo: None for campo in CAMPOS}
    pedido["pessoa"] = bruto["pessoa"]
    tipo = normalizar(bruto["tipo"])
    perguntas: list[str] = []
    faltando: list[str] = []

    def faltar(campo: str, pergunta: str) -> None:
        faltando.append(campo)
        perguntas.append(pergunta)

    if tipo not in ("admissao", "desligamento"):
        faltar("tipo", "O pedido é de admissão ou de desligamento? Informe também o nome completo da pessoa.")
        return Conferencia(pedido=pedido, pronto=False, faltando=faltando, mensagem=" ".join(perguntas))
    pedido["tipo"] = tipo

    if tipo == "desligamento":
        if not bruto["pessoa"]:
            faltar("pessoa", "Qual é o nome completo ou o e-mail de quem será desligado?")
            return Conferencia(pedido=pedido, pronto=False, faltando=faltando, mensagem=" ".join(perguntas))
        colaborador = await consulta.consultar_colaborador(bruto["pessoa"])
        if not colaborador or colaborador.get("situacao") != "ativo":
            faltar(
                "pessoa",
                f'Não encontrei "{bruto["pessoa"]}" entre os colaboradores ativos do diretório. '
                "Qual é o nome completo ou o e-mail de quem será desligado?",
            )
            return Conferencia(pedido=pedido, pronto=False, faltando=faltando, mensagem=" ".join(perguntas))
        pedido.update(pessoa=colaborador["nome"], time=colaborador["time"], cargo=colaborador["cargo"], nivel=colaborador["nivel"])
        return Conferencia(pedido=pedido, pronto=True, email=colaborador["email"])

    # Admissão
    nome = bruto["pessoa"] or "a pessoa"
    email = None
    if not bruto["pessoa"]:
        faltar("pessoa", "Qual é o nome completo da pessoa que será admitida?")
    elif len(partes_do_nome(bruto["pessoa"])) < 2:
        faltar("pessoa", f'Qual é o nome completo (nome e sobrenome) de "{bruto["pessoa"]}"?')
    else:
        email = endereco_email(bruto["pessoa"])

    times = await consulta.listar_times()
    opcoes_time = ", ".join(t["nome"] for t in times)
    gestor = None
    time = await consulta.consultar_time(bruto["time"]) if bruto["time"] else None
    if time and time_citado(time, textos):
        pedido["time"] = time["id"]
        gestor = time["gestor"]
    else:
        repetida = bool(ultima_pergunta and "time" in (ultima_pergunta.get("campos") or []))
        if bruto["time"] and not time:
            aviso = f'O time "{bruto["time"]}" não existe no diretório. '
        elif repetida:
            aviso = "O time informado não corresponde a nenhum time do diretório. "
        else:
            aviso = ""
        faltar("time", f"{aviso}Qual é o time de {nome}? Times do diretório: {opcoes_time}.")

    catalogo = await consulta.listar_cargos()
    cargos = {_chave(c["id"]): c["id"] for c in catalogo["cargos"]}
    cargos.update({_chave(c["nome"]): c["id"] for c in catalogo["cargos"]})
    opcoes_cargo = ", ".join(c["nome"] for c in catalogo["cargos"])
    cargo = cargos.get(_chave(bruto["cargo"])) if bruto["cargo"] else None
    if cargo:
        pedido["cargo"] = cargo
    else:
        aviso = f'O cargo "{bruto["cargo"]}" não existe no diretório. ' if bruto["cargo"] else ""
        faltar("cargo", f"{aviso}Qual é o cargo de {nome}? Cargos do diretório: {opcoes_cargo}.")

    niveis = {_chave(n): n for n in catalogo["niveis"]}
    nivel = niveis.get(_chave(bruto["nivel"])) if bruto["nivel"] else None
    if nivel:
        pedido["nivel"] = nivel
    else:
        aviso = f'O nível "{bruto["nivel"]}" não existe no diretório. ' if bruto["nivel"] else ""
        faltar("nivel", f"{aviso}Qual é o nível de {nome}? Níveis do diretório: {', '.join(catalogo['niveis'])}.")

    if faltando:
        return Conferencia(pedido=pedido, pronto=False, faltando=faltando, mensagem=" ".join(perguntas))
    return Conferencia(pedido=pedido, pronto=True, email=email, gestor=gestor)
