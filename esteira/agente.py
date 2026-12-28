"""O agente que lê o pedido do RH.

Ele só transforma texto livre em `PedidoExtraido`. Não escolhe acesso, não
chama sistema e não decide nada: o que ele devolve é conferido no diretório
pelo nó `conferir_pedido` antes de qualquer efeito.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator

import httpx
from google.adk.agents import LlmAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.models.google_llm import Gemini
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import errors, types
from pydantic import Field

from esteira.modelos import PedidoExtraido

logger = logging.getLogger("esteira.agente")

# gemini-flash-latest recusa o nível MINIMAL de raciocínio; os demais aceitam.
NIVEL_DE_RACIOCINIO = {"gemini-flash-latest": types.ThinkingLevel.LOW}

INSTRUCAO = """\
Você é o intérprete de pedidos do RH da Nimbus. Leia o pedido e, se houver, as \
perguntas já feitas ao RH com as respostas recebidas, e devolva só o pedido estruturado.

Campos:
- tipo: "admissao" quando alguém entra na empresa; "desligamento" quando alguém sai \
(desligamento, demissão, saída, último dia). null se o texto não deixar claro.
- pessoa: nome completo de quem entra ou sai, como está escrito, sem cargo nem tratamento. \
null se não houver nome.
- time: id do time da lista do diretório. Se o texto citar um time que não está na lista, \
devolva o nome citado em minúsculas e sem acentos (exemplo: "juridico"), sem trocar por um \
time parecido. null se o texto não citar time.
- cargo: id do cargo da lista do diretório (a função, como engenheiro de software ou \
analista de produto). Mesmo tratamento para termo fora da lista. null se não citado.
- nivel: "junior", "pleno" ou "senior" (a senioridade). Mesmo tratamento. null se não citado.

Regras:
1. Nunca invente nem deduza um valor que não está escrito. Não deduza o time a partir do \
cargo nem do nome da pessoa.
2. Gênero e acento não mudam o valor: "engenheira de software plena" é o cargo \
"engenheiro-de-software" com nível "pleno"; "sênior" é "senior"; "júnior" é "junior".
3. Cargo é a função e nível é a senioridade. Não troque um pelo outro.
4. Havendo respostas do RH, combine com o pedido original; para o campo perguntado vale a \
resposta mais recente.
5. No desligamento, preencha só tipo e pessoa; time, cargo e nivel ficam null.
"""


def montar_entrada(catalogo: dict, texto: str, conversa: list[dict]) -> str:
    """Texto que o agente recebe: o catálogo vindo do MCP, o pedido e as perguntas já respondidas."""
    times = ", ".join(f"{t['id']} ({t['nome']})" for t in catalogo["times"])
    cargos = ", ".join(f"{c['id']} ({c['nome']})" for c in catalogo["cargos"])
    linhas = [
        "Diretório da Nimbus (consultado agora pelo servidor MCP):",
        f"- Times: {times}",
        f"- Cargos: {cargos}",
        f"- Níveis: {', '.join(catalogo['niveis'])}",
        "",
        "Pedido do RH:",
        f'"""{texto}"""',
    ]
    for numero, troca in enumerate(conversa, start=1):
        linhas += ["", f"Pergunta {numero} ao RH: {troca['pergunta']}", f'Resposta {numero} do RH: """{troca["resposta"]}"""']
    return "\n".join(linhas)


class RespostaVaziaDoModelo(Exception):
    """O modelo terminou sem texto. O nó do agente é repetido pela RetryConfig."""


def exigir_resposta(callback_context: CallbackContext, llm_response: LlmResponse) -> LlmResponse | None:
    """Transforma resposta vazia em erro, para o workflow repetir o nó em vez de seguir sem pedido."""
    if llm_response.partial or llm_response.error_code:
        return None
    partes = llm_response.content.parts if llm_response.content and llm_response.content.parts else []
    texto = "".join(p.text for p in partes if p.text and not p.thought)
    if not texto.strip():
        raise RespostaVaziaDoModelo("o modelo devolveu resposta vazia")
    return None


def _falha_passageira(erro: Exception) -> bool:
    """Cota, sobrecarga, prazo ou modelo indisponível para a chave: vale tentar o próximo modelo."""
    if isinstance(erro, errors.ServerError):
        return True
    if isinstance(erro, errors.ClientError) and erro.code in (403, 404, 408, 429):
        # 429: cota do modelo; 403/404: modelo não liberado para a chave.
        return True
    return isinstance(erro, (httpx.TransportError, asyncio.TimeoutError))


class GeminiComReserva(Gemini):
    """Gemini que passa para o próximo modelo quando o atual falha por cota, sobrecarga ou prazo.

    O plano gratuito tem limite diário por modelo e os modelos em preview às
    vezes respondem 503 ou demoram minutos. Cada modelo já tem repetição HTTP
    própria (`retry_options`); esgotada, a mesma leitura segue no próximo.
    """

    reservas: list[str] = Field(default_factory=list)

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        modelos = [self.model, *self.reservas]
        for posicao, modelo in enumerate(modelos):
            llm_request.model = modelo
            if llm_request.config is not None:
                nivel = NIVEL_DE_RACIOCINIO.get(modelo, types.ThinkingLevel.MINIMAL)
                llm_request.config.thinking_config = types.ThinkingConfig(thinking_level=nivel)
            try:
                async for resposta in super().generate_content_async(llm_request, stream):
                    yield resposta
                return
            except Exception as erro:
                if posicao + 1 == len(modelos) or not _falha_passageira(erro):
                    raise
                logger.warning("modelo %s falhou (%s); seguindo com %s", modelo, str(erro)[:160], modelos[posicao + 1])


def criar_interprete(modelo: str, reservas: tuple[str, ...], timeout_s: float) -> LlmAgent:
    return LlmAgent(
        name="interprete",
        description="Lê o pedido do RH em português e devolve tipo, pessoa, time, cargo e nível.",
        model=GeminiComReserva(
            model=modelo,
            reservas=[m for m in reservas if m != modelo],
            retry_options=types.HttpRetryOptions(
                attempts=2, initial_delay=1.0, max_delay=8.0, http_status_codes=[408, 429, 500, 502, 503, 504]
            ),
        ),
        instruction=INSTRUCAO,
        output_schema=PedidoExtraido,
        generate_content_config=types.GenerateContentConfig(
            temperature=0.0,
            http_options=types.HttpOptions(timeout=int(timeout_s * 1000)),
        ),
        after_model_callback=exigir_resposta,
        disallow_transfer_to_parent=True,
        disallow_transfer_to_peers=True,
    )
