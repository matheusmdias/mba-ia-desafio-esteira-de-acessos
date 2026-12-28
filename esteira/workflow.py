"""O workflow da esteira: grafo do ADK com nós de código e um agente.

    START
      -> receber_pedido -> montar_leitura -> interprete (agente) -> conferir_pedido
    conferir_pedido --faltante-->     perguntar_rh (RequestInput) -> registrar_resposta -> montar_leitura
    conferir_pedido --admissao-->     aplicar_politica
    conferir_pedido --desligamento--> mapear_acessos
    aplicar_politica -> sistema_email | sistema_github | sistema_chat | sistema_nuvem | aprovacao_gestor
    mapear_acessos   -> sistema_email | sistema_github | sistema_chat | sistema_nuvem
    aprovacao_gestor (RequestInput) -> acessos_sensiveis
    sistema_* --admissao-->     juncao_admissao   <- acessos_sensiveis
    sistema_* --desligamento--> juncao_desligamento
    juncao_admissao | juncao_desligamento -> concluir

Só o `interprete` usa o modelo. Política, conferência, aprovação e escrita
nos sistemas são nós de código.
"""

from collections.abc import AsyncGenerator
from typing import Any

from google.adk.agents.context import Context
from google.adk.events import Event, RequestInput
from google.adk.workflow import JoinNode, RetryConfig, Workflow, node

from esteira.agente import criar_interprete, montar_entrada
from esteira.conferencia import conferir_pedido as conferir_no_diretorio
from esteira.config import Config
from esteira.modelos import DecisaoGestor, RespostaRH
from esteira.politica import SISTEMAS
from esteira.provisionamento import acessos_atuais, cliente_para, garantir_itens, revogar
from esteira.recursos import recursos
from esteira.sistemas import SistemaIndisponivel

# Política de repetição dos ramos de sistema: só falha passageira (503, 504,
# prazo, rede) é repetida, com espera exponencial. Repetir o nó inteiro é
# seguro porque cada escrita confere o estado antes (garantia 3).
REPETIR_SISTEMA = RetryConfig(
    max_attempts=30, initial_delay=0.5, backoff_factor=2.0, max_delay=4.0, jitter=0.2, exceptions=[SistemaIndisponivel]
)
# Nós que leem o diretório pelo MCP: repete falha de conexão.
REPETIR_DIRETORIO = RetryConfig(max_attempts=4, initial_delay=1.0, max_delay=4.0)
# Agente: resposta vazia ou modelo indisponível depois das reservas.
REPETIR_AGENTE = RetryConfig(max_attempts=3, initial_delay=2.0, max_delay=10.0)


def _pedido_id(ctx: Context) -> str:
    return ctx.session.id


def _registrar(ctx: Context, etapa: str, detalhe: dict[str, Any]) -> None:
    recursos().trilha.registrar(_pedido_id(ctx), etapa, detalhe)


def _observador_do_diretorio(ctx: Context):
    def observar(ferramenta: str, argumentos: dict[str, Any], resultado: dict[str, Any]) -> None:
        resumo = {"encontrado": resultado.get("encontrado")} if "encontrado" in resultado else {"campos": sorted(resultado)}
        _registrar(ctx, "consulta_diretorio", {"ferramenta": ferramenta, "argumentos": argumentos, **resumo})

    return observar


# Leitura do pedido ------------------------------------------------------------


async def receber_pedido(ctx: Context, node_input: str) -> dict[str, Any]:
    """Guarda o texto do RH no estado da sessão; as respostas do RH entram em `conversa`."""
    ctx.state["texto_original"] = node_input
    ctx.state["conversa"] = []
    return {"texto": node_input}


async def montar_leitura(ctx: Context, node_input: Any) -> str:
    """Monta a entrada do agente com o catálogo do diretório lido pelo MCP agora."""
    async with recursos().diretorio.consulta(_observador_do_diretorio(ctx)) as consulta:
        catalogo = await consulta.catalogo()
    return montar_entrada(catalogo, ctx.state["texto_original"], ctx.state.get("conversa") or [])


async def conferir_pedido(ctx: Context, node_input: Any) -> Event:
    """Confere no diretório o que o agente extraiu e decide a rota: faltante, admissao ou desligamento."""
    extraido = node_input if isinstance(node_input, dict) else None
    conversa = ctx.state.get("conversa") or []
    textos = [ctx.state["texto_original"], *(troca["resposta"] for troca in conversa)]
    ultima_pergunta = conversa[-1] if conversa else None
    async with recursos().diretorio.consulta(_observador_do_diretorio(ctx)) as consulta:
        conferencia = await conferir_no_diretorio(extraido, textos, ultima_pergunta, consulta)

    _registrar(
        ctx,
        "pedido_estruturado",
        {"extraido_pelo_agente": extraido, "conferido_no_diretorio": conferencia.pedido, "faltando": conferencia.faltando},
    )
    ctx.state["pedido"] = conferencia.pedido
    if not conferencia.pronto:
        pergunta = {"mensagem": conferencia.mensagem, "campos": conferencia.faltando}
        ctx.state["pergunta_atual"] = pergunta
        return Event(output=pergunta, route="faltante")
    ctx.state["pessoa_email"] = conferencia.email
    ctx.state["gestor"] = conferencia.gestor
    return Event(output={"pedido": conferencia.pedido, "email": conferencia.email}, route=conferencia.pedido["tipo"])


async def perguntar_rh(ctx: Context, node_input: dict[str, Any]) -> AsyncGenerator[Any, None]:
    """Pausa este ramo até o RH responder pela API (pendência dado_faltante)."""
    yield RequestInput(
        message=node_input["mensagem"],
        payload={"tipo": "dado_faltante", "campos": node_input["campos"]},
        response_schema=RespostaRH,
    )


async def registrar_resposta(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    """Junta a resposta do RH à conversa; o agente relê tudo na próxima volta do laço."""
    pergunta = ctx.state.get("pergunta_atual") or {}
    conversa = list(ctx.state.get("conversa") or [])
    troca = {"pergunta": pergunta.get("mensagem"), "campos": pergunta.get("campos"), "resposta": node_input["texto"]}
    conversa.append(troca)
    ctx.state["conversa"] = conversa
    ctx.state["pergunta_atual"] = None
    return {"respostas": len(conversa)}


# Planejamento -------------------------------------------------------------------


async def aplicar_politica(ctx: Context, node_input: Any) -> dict[str, Any]:
    """Garantia 1: a lista de acessos sai de dados/politica.json, aplicada em código."""
    pedido = ctx.state["pedido"]
    email = ctx.state["pessoa_email"]
    acessos = recursos().politica.acessos_da_admissao(pedido["time"], pedido["nivel"], email)
    plano = {
        "tipo": "admissao",
        "pessoa": pedido["pessoa"],
        "email": email,
        "gestor": ctx.state.get("gestor"),
        "acessos": [acesso.como_dict() for acesso in acessos],
    }
    ctx.state["plano"] = plano
    _registrar(
        ctx,
        "politica_aplicada",
        {
            "fonte": "dados/politica.json",
            "time": pedido["time"],
            "nivel": pedido["nivel"],
            "acessos": [a.rotulo for a in acessos if not a.sensivel],
            "sensiveis": [a.rotulo for a in acessos if a.sensivel],
        },
    )
    return plano


async def mapear_acessos(ctx: Context, node_input: Any) -> dict[str, Any]:
    """Desligamento: lê o que a pessoa tem hoje em cada sistema, dentro do escopo da política."""
    email = ctx.state["pessoa_email"]
    cliente = cliente_para(_pedido_id(ctx), ctx.node_path, ctx.attempt_count)
    atuais = await acessos_atuais(cliente, email, recursos().politica)
    plano = {"tipo": "desligamento", "pessoa": ctx.state["pedido"]["pessoa"], "email": email, "acessos": atuais}
    ctx.state["plano"] = plano
    _registrar(
        ctx,
        "escopo_de_revogacao",
        {"email": email, "escopo_da_politica": recursos().politica.escopo_de_revogacao(), "acessos_atuais": [f"{a['sistema']}:{a['recurso']}" for a in atuais]},
    )
    return plano


# Ramos de sistema (em paralelo) ---------------------------------------------------


async def atender_sistema(ctx: Context, sistema: str, plano: dict[str, Any]) -> Event:
    """Um ramo do paralelo: cria os acessos não sensíveis (admissão) ou revoga tudo (desligamento)."""
    pedido_id = _pedido_id(ctx)
    cliente = cliente_para(pedido_id, ctx.node_path, ctx.attempt_count)
    if plano["tipo"] == "admissao":
        itens = [a for a in plano["acessos"] if a["sistema"] == sistema and not a["sensivel"]]
        resultado = {"sistema": sistema, "criados": await garantir_itens(cliente, pedido_id, plano["email"], itens), "revogados": []}
    else:
        removidos = await revogar(cliente, sistema, plano["email"], recursos().politica)
        previstos = [f"{a['sistema']}:{a['recurso']}" for a in plano["acessos"] if a["sistema"] == sistema]
        resultado = {"sistema": sistema, "criados": [], "revogados": list(dict.fromkeys(previstos + removidos))}
    ctx.state[f"resultado_{sistema}"] = resultado
    return Event(output=resultado, route=plano["tipo"])


async def sistema_email(ctx: Context, node_input: dict[str, Any]) -> Event:
    return await atender_sistema(ctx, "email", node_input)


async def sistema_github(ctx: Context, node_input: dict[str, Any]) -> Event:
    return await atender_sistema(ctx, "github", node_input)


async def sistema_chat(ctx: Context, node_input: dict[str, Any]) -> Event:
    return await atender_sistema(ctx, "chat", node_input)


async def sistema_nuvem(ctx: Context, node_input: dict[str, Any]) -> Event:
    return await atender_sistema(ctx, "nuvem", node_input)


# Aprovação do gestor ----------------------------------------------------------------


async def aprovacao_gestor(ctx: Context, node_input: dict[str, Any]) -> AsyncGenerator[Any, None]:
    """Garantia 2: pausa só este ramo até o gestor do time responder; os irmãos seguem."""
    sensiveis = [f"{a['sistema']}:{a['recurso']}" for a in node_input["acessos"] if a["sensivel"]]
    if not sensiveis:
        yield {"necessaria": False}
        return
    gestor = node_input["gestor"]
    yield RequestInput(
        message=(
            f"{gestor['nome']}, aprova os acessos sensíveis de {node_input['pessoa']} "
            f"({node_input['email']}): {', '.join(sensiveis)}?"
        ),
        payload={
            "tipo": "aprovacao",
            "gestor": gestor,
            "acessos_sensiveis": sensiveis,
            "pessoa": node_input["pessoa"],
            "email": node_input["email"],
        },
        response_schema=DecisaoGestor,
    )


async def acessos_sensiveis(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    """Cria os sensíveis só com aprovação; recusa termina sem eles e sem erro."""
    plano = ctx.state["plano"]
    itens = [a for a in plano["acessos"] if a["sensivel"]]
    rotulos = [f"{a['sistema']}:{a['recurso']}" for a in itens]
    if node_input.get("necessaria") is False:
        resultado = {"sistema": "sensiveis", "decisao": "nao_necessaria", "criados": [], "revogados": []}
    else:
        aprovado = DecisaoGestor.model_validate(node_input).aprovado
        decisao = {"gestor": plano["gestor"], "aprovado": aprovado, "acessos_sensiveis": rotulos}
        ctx.state["decisao_gestor"] = decisao
        if ctx.attempt_count == 1:
            _registrar(ctx, "decisao_gestor", decisao)
        criados = []
        if aprovado:
            cliente = cliente_para(_pedido_id(ctx), ctx.node_path, ctx.attempt_count)
            criados = await garantir_itens(cliente, _pedido_id(ctx), plano["email"], itens)
        resultado = {
            "sistema": "sensiveis",
            "decisao": "aprovado" if aprovado else "recusado",
            "criados": criados,
            "recusados": [] if aprovado else rotulos,
            "revogados": [],
        }
    ctx.state["resultado_sensiveis"] = resultado
    return resultado


# Conclusão -------------------------------------------------------------------------


def acessos_do_estado(estado: dict[str, Any]) -> dict[str, list[str]]:
    criados: list[str] = []
    revogados: list[str] = []
    for chave in (*(f"resultado_{s}" for s in SISTEMAS), "resultado_sensiveis"):
        resultado = estado.get(chave) or {}
        criados += resultado.get("criados", [])
        revogados += resultado.get("revogados", [])
    return {"criados": list(dict.fromkeys(criados)), "revogados": list(dict.fromkeys(revogados))}


async def concluir(ctx: Context, node_input: Any) -> dict[str, Any]:
    """Só roda depois da junção: todos os ramos terminaram."""
    acessos = acessos_do_estado(ctx.state.to_dict())
    ctx.state["concluido"] = True
    _registrar(ctx, "pedido_concluido", {"pedido": ctx.state["pedido"], "acessos": acessos})
    return {"situacao": "concluido", "acessos": acessos}


def criar_workflow(config: Config) -> Workflow:
    n_receber = node(receber_pedido)
    n_montar = node(montar_leitura, retry_config=REPETIR_DIRETORIO)
    n_interprete = node(criar_interprete(config.modelo, config.modelos_reserva, config.timeout_modelo_s), retry_config=REPETIR_AGENTE)
    n_conferir = node(conferir_pedido, retry_config=REPETIR_DIRETORIO)
    n_perguntar = node(perguntar_rh)
    n_registrar = node(registrar_resposta)
    n_politica = node(aplicar_politica)
    n_mapear = node(mapear_acessos, retry_config=REPETIR_SISTEMA)
    ramos = tuple(
        node(funcao, retry_config=REPETIR_SISTEMA) for funcao in (sistema_email, sistema_github, sistema_chat, sistema_nuvem)
    )
    n_aprovacao = node(aprovacao_gestor)
    n_sensiveis = node(acessos_sensiveis, retry_config=REPETIR_SISTEMA)
    n_juncao_admissao = JoinNode(name="juncao_admissao")
    n_juncao_desligamento = JoinNode(name="juncao_desligamento")
    n_concluir = node(concluir)

    return Workflow(
        name="esteira_de_acessos",
        edges=[
            ("START", n_receber, n_montar, n_interprete, n_conferir),
            (n_conferir, {"faltante": n_perguntar, "admissao": n_politica, "desligamento": n_mapear}),
            (n_perguntar, n_registrar, n_montar),
            (n_politica, (*ramos, n_aprovacao)),
            (n_mapear, ramos),
            (n_aprovacao, n_sensiveis),
            *((ramo, {"admissao": n_juncao_admissao, "desligamento": n_juncao_desligamento}) for ramo in ramos),
            (n_sensiveis, n_juncao_admissao),
            ((n_juncao_admissao, n_juncao_desligamento), n_concluir),
        ],
    )
