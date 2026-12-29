# Esteira de acessos da Nimbus

Uma API em Python que recebe pedidos de admissão e de desligamento escritos em português livre pelo RH e
transforma cada pedido em exatamente os acessos previstos na política, criados uma única vez, com aprovação
do gestor para o que é sensível. Feita com Google ADK 2 (`google-adk==2.2.0`, a versão do curso, fixada no
`pyproject.toml` e no `uv.lock`).

A ideia que guia o código: **o modelo lê o pedido, a política decide o acesso e o código garante que ele
aconteça uma vez só.** O único passo que usa o modelo é a leitura do texto. Conferir o pedido no diretório,
calcular os acessos, pedir aprovação, escrever nos sistemas, repetir depois de falha e montar a trilha são
nós de código do workflow.

As pastas `dados/`, `nimbus/` e `testes/` estão como no repositório base. A solução mora em `esteira/` e não
importa nada de `nimbus/`: fala com os sistemas simulados por HTTP e com o diretório pelo servidor MCP.

## Arquitetura

```
RH ──HTTP──▶ API FastAPI (esteira/api.py)
                │  ServicoPedidos (esteira/servico.py): uma sessão do ADK por pedido
                ▼
             Runner do ADK ── App ── Workflow "esteira_de_acessos" (esteira/workflow.py)
                │                 └─ PluginTrilha (esteira/plugin_trilha.py)
                ├─ sessões em SQLite: var/esteira-sessoes.db (SqliteSessionService)
                ├─ trilha em SQLite:  var/esteira-trilha.db  (esteira/trilha.py)
                ├─ diretório: servidor MCP em http://localhost:8765/mcp (esteira/diretorio.py)
                └─ sistemas:  HTTP em http://localhost:8100 (esteira/sistemas.py)
```

### O grafo do workflow

```mermaid
flowchart TD
    S([START]) --> receber_pedido --> montar_leitura --> interprete[["interprete (LlmAgent)"]] --> conferir_pedido
    conferir_pedido -->|faltante| perguntar_rh{{"perguntar_rh (RequestInput)"}}
    perguntar_rh --> registrar_resposta --> montar_leitura
    conferir_pedido -->|admissao| aplicar_politica
    conferir_pedido -->|desligamento| mapear_acessos
    aplicar_politica --> sistema_email & sistema_github & sistema_chat & sistema_nuvem
    aplicar_politica --> aprovacao_gestor{{"aprovacao_gestor (RequestInput)"}}
    mapear_acessos --> sistema_email & sistema_github & sistema_chat & sistema_nuvem
    aprovacao_gestor --> acessos_sensiveis
    sistema_email & sistema_github & sistema_chat & sistema_nuvem -->|admissao| juncao_admissao(("juncao_admissao (JoinNode)"))
    acessos_sensiveis --> juncao_admissao
    sistema_email & sistema_github & sistema_chat & sistema_nuvem -->|desligamento| juncao_desligamento(("juncao_desligamento (JoinNode)"))
    juncao_admissao --> concluir
    juncao_desligamento --> concluir
```

O grafo é montado em `criar_workflow` (`esteira/workflow.py`) só com a sintaxe de arestas do ADK: tupla
para encadear, tupla dentro da tupla para abrir ramos em paralelo, dicionário para rotear pelo valor de
`route` e `JoinNode` para juntar.

| Nó | Tipo | O que faz | Por quê |
|---|---|---|---|
| `receber_pedido` | código | Guarda o texto do RH no estado da sessão e zera a conversa. | O texto original precisa sobreviver às voltas do laço de perguntas. |
| `montar_leitura` | código | Lê o catálogo (times, cargos, níveis) no diretório **pelo MCP** e monta a entrada do agente com o pedido e as perguntas já respondidas. | O agente recebe os ids válidos sem gastar chamadas de ferramenta; cada volta do laço relê tudo. |
| `interprete` | agente (`LlmAgent`) | Transforma o texto em `{tipo, pessoa, time, cargo, nivel}` com `output_schema` (`PedidoExtraido`). | É a única parte que precisa entender português livre. Não tem ferramentas e não decide nada. |
| `conferir_pedido` | código | Confere no diretório, pelo MCP, o que o agente propôs: time (`consultar_time`), cargo e nível (`listar_cargos`) e, no desligamento, a pessoa (`consultar_colaborador`). Roteia para `faltante`, `admissao` ou `desligamento`. | Quem decide se o pedido está completo é o código. Valor que falta, que não existe no diretório ou que ninguém escreveu vira pergunta, não chute. |
| `perguntar_rh` | código + `RequestInput` | Pausa o pedido com uma pendência `dado_faltante`. | Nada é criado antes da resposta: os sistemas só aparecem depois de `conferir_pedido` rotear para `admissao`. |
| `registrar_resposta` | código | Junta a resposta do RH à conversa e volta para `montar_leitura`. | O laço é uma aresta do grafo; o ciclo passa pela aresta condicional `faltante`, como o ADK exige. |
| `aplicar_politica` | código | Calcula os acessos de `dados/politica.json` (blocos `todos` + `por_time` + `por_nivel`) e marca os sensíveis. | Garantia 1. |
| `mapear_acessos` | código | No desligamento, lê o que a pessoa tem hoje em cada sistema, olhando todos os times e canais citados na política e os papéis da nuvem pelo e-mail. | Garantia 5: o plano de revogação vem do estado real dos sistemas. |
| `sistema_email`, `sistema_github`, `sistema_chat`, `sistema_nuvem` | código, 4 ramos paralelos | Cada um cria os acessos não sensíveis do seu sistema (admissão) ou revoga tudo da pessoa (desligamento), com a defesa de duplicidade própria do sistema e `RetryConfig`. Saem com `route` igual ao tipo do pedido. | Garantias 3, 4 e 5. Os mesmos ramos servem às duas rotas. |
| `aprovacao_gestor` | código + `RequestInput` | Se houver acesso sensível, pausa **só este ramo** com uma pendência `aprovacao` que traz o gestor do time e os acessos sensíveis; senão segue direto. | Garantia 2: os ramos irmãos terminam enquanto a decisão não chega. |
| `acessos_sensiveis` | código | Com aprovação, cria os sensíveis (todos ao mesmo tempo); com recusa, termina sem eles e sem erro. | Garantia 2. |
| `juncao_admissao`, `juncao_desligamento` | `JoinNode` | Esperam todos os ramos da rota. | Garantia 4: o pedido só conclui quando todos terminam. |
| `concluir` | código | Consolida criados e revogados e grava `pedido_concluido` na trilha. | Único nó terminal do grafo. |

### O agente

`esteira/agente.py`. Um `LlmAgent` chamado `interprete`, com `output_schema=PedidoExtraido`, temperatura 0 e
raciocínio mínimo. A instrução manda devolver ids da lista do diretório, nunca deduzir valor que não está
escrito (por exemplo, o time a partir do cargo), tratar gênero e acento ("engenheira de software plena" é
`engenheiro-de-software` + `pleno`), não trocar cargo por nível e devolver o termo citado quando ele não
existe na lista (`"juridico"`), para o código perguntar de novo. O catálogo chega na entrada do agente,
montado por `montar_leitura` a partir do MCP, em vez de o agente chamar ferramentas: uma chamada ao modelo
por leitura, sem o risco de resposta vazia depois de uma chamada de ferramenta, e a conferência fica no
código, também pelo MCP.

Robustez do modelo, de dentro para fora:

1. `retry_options` do `Gemini` (2 tentativas para 408, 429, 500, 502, 503 e 504) e prazo de 20 s por
   chamada (`ESTEIRA_TIMEOUT_MODELO_S`).
2. `GeminiComReserva`: se o modelo principal continua falhando por cota, sobrecarga, prazo ou por não
   estar liberado para a chave, a mesma leitura segue no próximo modelo da lista
   (`gemini-3.1-flash-lite-preview` → `gemini-3-flash-preview` → `gemini-flash-latest`), com o nível de
   raciocínio que cada um aceita.
3. `exigir_resposta` (callback `after_model_callback`) transforma resposta vazia em erro, e a `RetryConfig`
   do nó (`REPETIR_AGENTE`, 3 tentativas) roda o agente de novo.

### Escolha do modelo

Medido com a instrução e o esquema finais, nos textos do fluxo do avaliador e em variações (pedido sem
nível, desligamento escrito de outro jeito), em 28/12/2026, no plano gratuito:

| Modelo | Respostas corretas | Latência | Observação |
|---|---|---|---|
| `gemini-3.1-flash-lite-preview` | todas as que voltaram (19 de 19 nas medições, mais as de cada execução do fluxo) | cerca de 1 s; picos de 17 s e 82 s; alguns 503 de alta demanda | **principal**: rápido e sem erro de leitura; os picos são cortados pelo prazo de 20 s e repetidos |
| `gemini-3-flash-preview` | 5 de 5 que voltaram | 10 a 40 s; 4 de 9 estouraram o prazo (504) | primeira reserva: acerta, mas é lento no horário medido |
| `gemini-flash-latest` | não deu para medir (503, 504 e 429 o tempo todo) | n/d | segunda reserva; recusa o nível MINIMAL de raciocínio, por isso usa LOW |

Em quatro execuções completas do fluxo do avaliador (36 leituras), todas saíram corretas. Na última, com o
serviço do Gemini sobrecarregado (503 de alta demanda), 7 leituras vieram do modelo principal e 2 da reserva
`gemini-3-flash-preview`, sem intervenção.

O fluxo completo faz 9 chamadas bem-sucedidas ao modelo (uma por leitura: Carla, Rodrigo três vezes, Beatriz,
Tiago, Renata, Marcos e Priscila), mais as repetições que o serviço exigir. O modelo pode ser trocado por
`ESTEIRA_MODELO` e a lista de reservas por `ESTEIRA_MODELOS_RESERVA`.

### Pausa e retomada pela API

Cada pedido é uma sessão do ADK (`session_id` = `pedido_id`) num `SqliteSessionService`
(`var/esteira-sessoes.db`). Um nó que precisa de um humano emite `RequestInput`; o ADK grava isso como um
evento com a chamada de função `adk_request_input` (o `interrupt_id` vira o id da pendência) e o Runner
devolve o controle quando não há mais nada para rodar. É nessa hora que a API responde.

Para responder fora do `adk web`, o código-fonte do ADK (`Runner._run_node_async` em
`google/adk/runners.py`, `Workflow._scan_child_events` em `google/adk/workflow/_workflow.py` e
`check_interception` em `google/adk/workflow/utils/_replay_interceptor.py`) mostra o caminho:
enviar ao `Runner.run_async` uma mensagem do usuário com uma `FunctionResponse` de mesmo id e nome
`adk_request_input`. O Runner acha a invocação pausada pelo id da chamada, recupera o texto original do
pedido, e o `Workflow` reconstrói o estado de cada nó a partir dos eventos gravados: nós que já terminaram
não rodam de novo (a saída gravada é reaproveitada) e o nó que esperava conclui com a resposta como saída.
`esteira/servico.py` faz exatamente isso em `responder`. Como tudo está no SQLite, o pedido continua de onde
parou depois de reiniciar a API.

A API só aceita resposta para a pendência que está aberta naquele pedido (a última `adk_request_input` sem
`FunctionResponse`). Qualquer outro id, inclusive o de uma pendência já respondida, recebe 409 e não chega ao
Runner. As chamadas de um mesmo pedido são serializadas por uma trava, e a execução roda numa tarefa
protegida de cancelamento: se o cliente HTTP desistir, o workflow termina mesmo assim.

### Paralelo, junção e política de repetição

- **Ramo paralelo**: `(n_politica, (*ramos, n_aprovacao))` dispara os quatro sistemas e a aprovação ao mesmo
  tempo. O ADK roda cada nó como uma tarefa `asyncio`, e o cliente HTTP é assíncrono, então as escritas de
  sistemas diferentes acontecem juntas (no registro, os intervalos se sobrepõem). Dentro de cada ramo, os
  recursos diferentes (canais, papéis, times) também são escritos juntos, e uma admissão inteira leva cerca de
  uma escrita (800 ms) depois da leitura do pedido.
- **Junção**: `JoinNode` espera **todos** os antecessores estáticos, independentemente da rota. Por isso a
  aprovação sempre termina (sem sensíveis ou com recusa ela segue sem criar nada) e os ramos de sistema
  escolhem a junção pela `route`: em admissão só `juncao_admissao` é disparada; em desligamento, só
  `juncao_desligamento`.
- **Repetição**: `RetryConfig` do ADK em cada ramo (`REPETIR_SISTEMA`: até 30 tentativas, espera de 0,5 s
  dobrando até 4 s, só para `SistemaIndisponivel`, que é 503, 504, prazo ou erro de rede). O ADK repete o nó
  inteiro, então cada nó é seguro para rodar de novo do início: toda escrita confere o estado antes (ver
  garantia 3).

### Trilha de auditoria

`GET /pedidos/{id}/trilha` devolve a lista em ordem, cada item com `horario`, `etapa` e `detalhe`, lida de
`var/esteira-trilha.db` (sobrevive a reinícios). Quem escreve:

| Etapa | Quem grava | Conteúdo |
|---|---|---|
| `pedido_recebido` | API | o texto do RH |
| `consulta_diretorio` | nós que usam o MCP | ferramenta, argumentos e se encontrou |
| `chamada_ao_modelo` | plugin (`after_model_callback`) | modelo que respondeu, duração, tokens e o texto bruto |
| `erro_do_modelo` | plugin (`on_model_error_callback`) | agente, modelo e erro de cada chamada ao modelo que falhou (timeout, 503 etc.) antes do modelo de reserva |
| `pedido_estruturado` | nó `conferir_pedido` | o que o agente extraiu e o que foi conferido no diretório, com os campos que faltam |
| `pergunta_ao_rh`, `aprovacao_solicitada` | plugin (`on_event_callback`) | id da pendência, mensagem, gestor e acessos sensíveis |
| `resposta_do_rh`, `resposta_do_gestor` | plugin (`on_user_message_callback`) | a resposta recebida pela API |
| `politica_aplicada`, `escopo_de_revogacao` | nós de planejamento | acessos calculados ou encontrados |
| `decisao_gestor` | nó `acessos_sensiveis` | gestor, aprovado ou não e os acessos em questão |
| `chamada_sistema` | cliente dos sistemas | método, caminho, status, resultado (`criado`, `ja_existia`, `removido`, `indisponivel_sem_efeito`, `sem_confirmacao_pode_ter_gravado`...), duração, nó e tentativa |
| `falha_de_no` | plugin | cada falha que a `RetryConfig` vai repetir |
| `no_concluido` | plugin | a saída de cada nó |
| `pedido_concluido`, `pedido_falhou` | nó `concluir`, API | criados e revogados, ou o erro |

### Limitações do ADK encontradas e como contornei

- **A saída do agente não chega ao plugin como saída de nó.** O Runner limpa `event.output` dos eventos com
  `message_as_output` antes de chamar `on_event_callback`. O pedido estruturado entra na trilha pelo nó
  `conferir_pedido`, que recebe essa saída como entrada; o plugin só guarda o texto bruto do modelo.
- **`JoinNode` espera todos os antecessores, mesmo os de rotas que não rodaram.** Um ramo opcional ligado à
  junção travaria o pedido. A aprovação sempre conclui (sem sensíveis ou com recusa, sem criar nada) e os
  ramos de sistema usam `route` para escolher entre duas junções.
- **A `RetryConfig` repete o nó inteiro e a contagem não é persistida na retomada.** Os nós são idempotentes
  por construção (leitura antes de cada escrita, chave de idempotência no chat), então repetir é seguro.
- **Um nó que espera humano pausa só o próprio ramo.** Foi usado a favor: os acessos não sensíveis são criados
  enquanto a aprovação espera.
- **`SqliteSessionService` não é exportado em `google.adk.sessions`** na 2.2.0; é importado de
  `google.adk.sessions.sqlite_session_service`.
- **Modelos em preview oscilam** (503, 504, minutos de latência) e `gemini-flash-latest` recusa o raciocínio
  MINIMAL. Contorno: prazo por chamada, repetição HTTP, lista de modelos de reserva com o nível de raciocínio
  de cada um e repetição do nó do agente.

### Limites conhecidos

- Reiniciar a API no meio da criação dos acessos está fora do escopo do desafio: o pedido interrompido fica
  sem pendência e sem conclusão, e a API o mostra como `falhou`. O reinício enquanto o pedido espera uma
  resposta humana é suportado.
- Chamadas para o mesmo pedido são atendidas uma de cada vez (trava por pedido). O enunciado testa um pedido
  por vez.
- O diretório é somente leitura: quem foi admitido pela esteira não passa a constar nele, então o desligamento
  aceita apenas colaboradores ativos do diretório, como pede o enunciado.

## Garantias

### Garantia 1: quem decide acesso é a política

Arquivo: `esteira/politica.py` (`Politica.acessos_da_admissao`)

```python
    def acessos_da_admissao(self, time: str, nivel: str, email: str) -> list[Acesso]:
        """Soma dos blocos todos + por_time[time] + por_nivel[nivel], sem repetir."""
        blocos = self._blocos(time, nivel)
        acessos: list[Acesso] = []
        if any(bloco.get("email", False) for bloco in blocos):
            acessos.append(Acesso("email", email))
        for chave, sistema in SISTEMA_DA_CHAVE.items():
            recursos = [recurso for bloco in blocos for recurso in bloco.get(chave, [])]
            for recurso in dict.fromkeys(recursos):
                acessos.append(Acesso(sistema, recurso, self._sensivel(chave, recurso)))
        return acessos
```

Arquivo: `esteira/workflow.py` (nó `aplicar_politica`)

```python
    pedido = ctx.state["pedido"]
    email = ctx.state["pessoa_email"]
    acessos = recursos().politica.acessos_da_admissao(pedido["time"], pedido["nivel"], email)
```

**Por que não depende do modelo:** o agente só devolve `tipo`, `pessoa`, `time`, `cargo` e `nivel`; não
existe campo de acesso no `PedidoExtraido`. O time e o nível ainda passam por `conferir_pedido` (precisam
existir no diretório) antes de chegar aqui, e a lista sai de `dados/politica.json` por código determinístico.
Os ramos de sistema só executam os itens desse plano. O e-mail também é regra de código
(`esteira/texto.py`, `endereco_email`: primeiro nome e último sobrenome, sem acentos).

### Garantia 2: nada sensível sem o gestor

Arquivo: `esteira/workflow.py` (nó `aprovacao_gestor`, ramo irmão dos quatro sistemas)

```python
async def aprovacao_gestor(ctx: Context, node_input: dict[str, Any]) -> AsyncGenerator[Any, None]:
    """Garantia 2: pausa só este ramo até o gestor do time responder; os irmãos seguem."""
    sensiveis = [f"{a['sistema']}:{a['recurso']}" for a in node_input["acessos"] if a["sensivel"]]
    if not sensiveis:
        yield {"necessaria": False}
        return
    gestor = node_input["gestor"]
    yield RequestInput(
    ...
        response_schema=DecisaoGestor,
    )
```

Arquivo: `esteira/workflow.py` (nó `acessos_sensiveis`, depois da resposta)

```python
        aprovado = DecisaoGestor.model_validate(node_input).aprovado
        ...
        if aprovado:
            cliente = cliente_para(_pedido_id(ctx), ctx.node_path, ctx.attempt_count)
            criados = await garantir_itens(cliente, _pedido_id(ctx), plano["email"], itens)
```

Arquivo: `esteira/servico.py` (resposta só para a pendência aberta; o resto é 409)

```python
            pendencia = None if self._trilha.falhou(pedido_id) else pendencia_aberta(sessao.events)
            if pendencia is None or pendencia["id"] != pendencia_id:
                raise PendenciaInexistente(pendencia_id)
```

**Por que não depende do modelo:** o que é sensível vem do bloco `sensiveis` da política
(`Politica._sensivel`), os ramos de sistema filtram `not a["sensivel"]` e só `acessos_sensiveis` cria os
sensíveis, e só depois de uma `FunctionResponse` com `{"aprovado": true}` chegar pela API. O gestor é o do
time no diretório (`consultar_time` pelo MCP). A pendência fica gravada no SQLite das sessões, então
sobrevive ao reinício, e uma segunda resposta não encontra pendência aberta: 409, sem tocar no Runner.

### Garantia 3: cada acesso acontece uma vez só

Arquivo: `esteira/sistemas.py` (nuvem: sem chave de idempotência, lê antes de cada POST)

```python
    async def garantir_papel(self, email: str, papel: str) -> str:
        # Sem chave de idempotência: a leitura logo antes do POST é o que impede
        # repetir uma atribuição que já foi gravada por uma tentativa com 504.
        if any(a["papel"] == papel for a in await self.atribuicoes(email)):
            return "ja_existia"
        corpo = {"email": email, "papel": papel}
        resposta = await self._c.chamar("nuvem", "atribuir_papel", "POST", "/nuvem/papeis", papel, json=corpo)
```

Arquivo: `esteira/sistemas.py` (chat: Idempotency-Key em toda adição)

```python
        resposta = await self._c.chamar(
            "chat", "adicionar_membro", "POST", caminho, canal, json={"email": email}, headers={"Idempotency-Key": chave}
        )
```

Arquivo: `esteira/provisionamento.py` (a chave é a mesma em todas as tentativas)

```python
def chave_de_idempotencia(pedido_id: str, canal: str, email: str) -> str:
    """Mesma chave em todas as tentativas de adicionar esta pessoa a este canal neste pedido."""
    return f"esteira:{pedido_id}:{canal}:{email}"
```

Arquivo: `esteira/workflow.py` (política de repetição dos ramos)

```python
REPETIR_SISTEMA = RetryConfig(
    max_attempts=30, initial_delay=0.5, backoff_factor=2.0, max_delay=4.0, jitter=0.2, exceptions=[SistemaIndisponivel]
)
```

**Por que não depende do modelo:** é só código e o estado real dos sistemas. Cada sistema tem a sua defesa:
e-mail aceita repetição porque responde 409; GitHub usa `PUT`, idempotente; chat leva a Idempotency-Key fixa
por pedido, canal e pessoa; nuvem confere `GET /nuvem/papeis?email=...` imediatamente antes de cada POST, de
modo que uma escrita que gravou e respondeu 504 é vista na tentativa seguinte e não se repete. Toda escrita é
precedida de leitura (leituras não sofrem falha injetada). Dentro de um ramo, recursos diferentes são escritos
ao mesmo tempo, cada um com um único escritor, e `em_conjunto` (`esteira/provisionamento.py`) espera todas as
escritas terminarem antes de propagar a falha, para não haver escrita em voo quando a `RetryConfig` repetir o
nó. Nada é criado para depois ser limpo.

### Garantia 4: os quatro sistemas em paralelo

Arquivo: `esteira/workflow.py` (arestas de `criar_workflow`)

```python
            (n_politica, (*ramos, n_aprovacao)),
            (n_mapear, ramos),
            (n_aprovacao, n_sensiveis),
            *((ramo, {"admissao": n_juncao_admissao, "desligamento": n_juncao_desligamento}) for ramo in ramos),
            (n_sensiveis, n_juncao_admissao),
            ((n_juncao_admissao, n_juncao_desligamento), n_concluir),
```

**Por que não depende do modelo:** o paralelismo é a forma do grafo. A tupla `(*ramos, n_aprovacao)` faz o ADK
agendar os quatro ramos e a aprovação como tarefas simultâneas, o cliente HTTP (`httpx.AsyncClient`) não
bloqueia o laço de eventos, e as junções (`JoinNode`) só liberam `concluir` quando todos os ramos da rota
terminaram. No registro de chamadas, as escritas de e-mail, GitHub, chat e nuvem começam no mesmo instante e
os intervalos de cerca de 800 ms se sobrepõem.

### Garantia 5: desligamento não deixa sobra

Arquivo: `esteira/politica.py` (`Politica.escopo_de_revogacao`: todos os times e canais da política,
inclusive os sensíveis)

```python
        blocos = [
            self._dados.get("todos", {}),
            *self._dados.get("por_time", {}).values(),
            *self._dados.get("por_nivel", {}).values(),
            self._dados.get("sensiveis", {}),
        ]
```

Arquivo: `esteira/provisionamento.py` (`revogar`, executado por cada ramo de sistema)

```python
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
```

**Por que não depende do modelo:** o modelo só diz que é um desligamento e de quem; a pessoa precisa ser
colaboradora ativa no diretório (`consultar_colaborador` pelo MCP), e o e-mail usado é o do diretório. A
revogação percorre todo time do GitHub e todo canal citado em qualquer bloco da política (não existe rota que
liste os times ou canais de uma pessoa), remove todas as atribuições da nuvem com o e-mail dela e apaga a conta
de e-mail. Cada remoção só acontece depois de a leitura confirmar o acesso, só usa o e-mail da pessoa no
caminho (ou o id de uma atribuição dela) e, se um sistema estiver fora do ar, a `RetryConfig` insiste com
espera exponencial. A rota `desligamento` nem passa pela aprovação: revogar sensível não depende do gestor.

### E quando falta dado no pedido

Arquivo: `esteira/workflow.py` (nó `conferir_pedido`)

```python
    if not conferencia.pronto:
        pergunta = {"mensagem": conferencia.mensagem, "campos": conferencia.faltando}
        ctx.state["pergunta_atual"] = pergunta
        return Event(output=pergunta, route="faltante")
```

`esteira/conferencia.py` decide o que falta: time, cargo e nível precisam existir no diretório, e o time só
vale se estiver escrito no texto do RH (`time_citado`), uma defesa contra o modelo deduzir um time que ninguém
citou. A rota `faltante` leva a `perguntar_rh`, que pausa antes de qualquer nó de sistema.

## Como rodar

### Pré-requisitos

- Python 3.12 ou mais novo e [uv](https://docs.astral.sh/uv/).
- Uma chave do Google AI Studio com acesso aos modelos Gemini.

### Variáveis do `.env`

Copie `.env.example` para `.env` e preencha a chave. As demais variáveis são opcionais; vazio usa o padrão.

| Variável | Padrão | Para quê |
|---|---|---|
| `GOOGLE_API_KEY` | (obrigatória) | chave do Google AI Studio |
| `GOOGLE_GENAI_USE_VERTEXAI` | `FALSE` | mantém a API do Google AI Studio |
| `ESTEIRA_PORTA` | `8000` | porta da API |
| `ESTEIRA_MODELO` | `gemini-3.1-flash-lite-preview` | modelo do agente |
| `ESTEIRA_MODELOS_RESERVA` | `gemini-3-flash-preview,gemini-flash-latest` | modelos tentados quando o principal falha |
| `ESTEIRA_TIMEOUT_MODELO_S` | `20` | prazo de cada chamada ao modelo, em segundos. Se o Gemini estiver sobrecarregado (muitos 503/504 ou timeouts na trilha), use `60` |
| `NIMBUS_SISTEMAS_URL` | `http://localhost:8100` | sistemas simulados |
| `NIMBUS_DIRETORIO_URL` | `http://localhost:8765/mcp` | servidor MCP do diretório |

O `.env` está no `.gitignore` e nunca é versionado.

### Subindo tudo

Na raiz do projeto, cada serviço no seu terminal:

```bash
cp .env.example .env        # e preencha GOOGLE_API_KEY
uv sync

uv run nimbus-sistemas      # terminal 1: sistemas simulados em http://localhost:8100
uv run nimbus-diretorio     # terminal 2: diretório MCP em http://localhost:8765/mcp
uv run esteira-api          # terminal 3: a API da esteira em http://localhost:8000
```

`uv run python -m esteira` sobe a mesma API. Ctrl+C para a API sem perder nada: sessões e trilha ficam em
`var/esteira-sessoes.db` e `var/esteira-trilha.db`. Para começar do zero, pare a API e apague
`var/esteira-*.db*`.

### Usando a API

```bash
curl -s -X POST localhost:8000/pedidos -H 'content-type: application/json' \
  -d '{"texto": "Admissão do Rodrigo Salles como analista de produto pleno, começa semana que vem."}'
# 201 {"pedido_id": "...", "situacao": "aguardando_resposta", "pendencia": {"id": "...", "tipo": "dado_faltante", ...}, ...}

curl -s -X POST localhost:8000/pedidos/<pedido_id>/respostas -H 'content-type: application/json' \
  -d '{"pendencia_id": "<id>", "resposta": {"texto": "É do time de Dados"}}'

curl -s localhost:8000/pedidos/<pedido_id>
curl -s localhost:8000/pedidos/<pedido_id>/trilha
```

Numa pendência de aprovação, a resposta é `{"aprovado": true}` ou `{"aprovado": false}` e a pendência traz
`gestor` (id, nome e e-mail) e `acessos_sensiveis`. Os itens de `criados` e `revogados` têm a forma
`sistema:recurso` (por exemplo `github:infraestrutura`, `email:carla.mendes@nimbus.dev`).

### Conferindo o fluxo do avaliador

`scripts/fluxo_avaliador.py` roda os passos 1 a 12 do enunciado e confere cada verificação (estado dos
sistemas, registro de chamadas, verificador, trilha e repositório). Com os dois serviços da Nimbus no ar:

```bash
uv run python scripts/fluxo_avaliador.py                 # contra a API já no ar em :8000
uv run python scripts/fluxo_avaliador.py --subir-api     # o script sobe a API e faz o reinício do passo 7
```

O script chama `POST /admin/reset` no começo, então o estado dos sistemas parte do inicial.
