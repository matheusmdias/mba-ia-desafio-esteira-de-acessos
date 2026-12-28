"""Roda o fluxo do avaliador (passos 1 a 12 do enunciado) contra a API da esteira.

Uso, da raiz do projeto, com nimbus-sistemas e nimbus-diretorio no ar:

    uv run python scripts/fluxo_avaliador.py                 # API já no ar em :8000
    uv run python scripts/fluxo_avaliador.py --subir-api     # o script sobe e reinicia a API

Com --subir-api o script sobe `uv run esteira-api` na porta da URL e, no passo
7, para a API com SIGINT (o mesmo que Ctrl+C) e sobe de novo. Sem a flag, no
passo 7 ele pede para você reiniciar a API e espera ela cair e voltar.

Sai com código 0 quando todos os passos passam. Não importa nada de `nimbus/`:
fala com os sistemas por HTTP e chama o verificador como o avaliador chama.
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

RAIZ = Path(__file__).resolve().parent.parent
SISTEMAS = os.environ.get("NIMBUS_SISTEMAS_URL", "http://localhost:8100")

TEXTOS = {
    "carla": "Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03.",
    "rodrigo": "Admissão do Rodrigo Salles como analista de produto pleno, começa semana que vem.",
    "beatriz": "Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma, entra dia 01/04.",
    "tiago": "Admissão do Tiago Prado, engenheiro de software sênior no time de Plataforma.",
    "renata": "Admissão da Renata Duarte, analista de produto júnior no time de Pagamentos.",
    "marcos": "Desligamento do Marcos Vieira, último dia 30/04.",
    "priscila": "Desligamento da Priscila Alencar.",
}

resultados: list[tuple[str, bool, str]] = []


def registrar(passo: str, ok: bool, detalhe: str = "") -> bool:
    resultados.append((passo, ok, detalhe))
    marca = "OK     " if ok else "FALHOU "
    print(f"[{marca}] {passo}{': ' + detalhe if detalhe else ''}", flush=True)
    return ok


class API:
    def __init__(self, url: str, subir: bool) -> None:
        self.url = url.rstrip("/")
        self.subir = subir
        self.processo: subprocess.Popen | None = None
        self.http = httpx.Client(base_url=self.url, timeout=httpx.Timeout(600.0))
        self.log = RAIZ / "var" / "fluxo-avaliador-api.log"

    def no_ar(self) -> bool:
        try:
            self.http.get("/pedidos/inexistente", timeout=2.0)
            return True
        except httpx.HTTPError:
            return False

    def esperar(self, no_ar: bool, limite: float = 120.0) -> None:
        fim = time.monotonic() + limite
        while time.monotonic() < fim:
            if self.no_ar() == no_ar:
                return
            time.sleep(0.3)
        raise RuntimeError(f"a API não ficou {'no ar' if no_ar else 'fora do ar'} em {limite:.0f}s")

    def iniciar(self) -> None:
        porta = str(urlparse(self.url).port or 8000)
        self.log.parent.mkdir(parents=True, exist_ok=True)
        saida = self.log.open("a", encoding="utf-8")
        self.processo = subprocess.Popen(
            ["uv", "run", "esteira-api"],
            cwd=RAIZ,
            env={**os.environ, "ESTEIRA_PORTA": porta},
            stdout=saida,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.esperar(True)

    def parar(self) -> None:
        if self.processo and self.processo.poll() is None:
            os.killpg(self.processo.pid, signal.SIGINT)
            try:
                self.processo.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(self.processo.pid, signal.SIGKILL)
        self.processo = None

    def reiniciar(self) -> None:
        if self.subir:
            self.parar()
            self.esperar(False)
            self.iniciar()
            return
        print("\n>>> Pare a API com Ctrl+C e suba de novo com o mesmo comando. Aguardando...", flush=True)
        self.esperar(False, limite=600)
        self.esperar(True, limite=600)

    def abrir(self, texto: str) -> tuple[int, dict[str, Any]]:
        resposta = self.http.post("/pedidos", json={"texto": texto})
        return resposta.status_code, resposta.json()

    def responder(self, pedido_id: str, pendencia_id: str, resposta: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        r = self.http.post(f"/pedidos/{pedido_id}/respostas", json={"pendencia_id": pendencia_id, "resposta": resposta})
        return r.status_code, r.json()

    def consultar(self, pedido_id: str) -> tuple[int, Any]:
        r = self.http.get(f"/pedidos/{pedido_id}")
        return r.status_code, r.json()

    def trilha(self, pedido_id: str) -> tuple[int, Any]:
        r = self.http.get(f"/pedidos/{pedido_id}/trilha")
        return r.status_code, r.json()


def sistemas(metodo: str, caminho: str, **kwargs: Any) -> Any:
    resposta = httpx.request(metodo, f"{SISTEMAS}{caminho}", timeout=30, **kwargs)
    resposta.raise_for_status()
    return resposta.json()


def estado(email: str) -> dict[str, Any]:
    return sistemas("GET", "/admin/estado", params={"email": email})


def registro() -> list[dict[str, Any]]:
    return sistemas("GET", "/admin/registro")


def verificar(*argumentos: str) -> tuple[int, str]:
    processo = subprocess.run(["uv", "run", "nimbus-verificar", *argumentos], cwd=RAIZ, capture_output=True, text=True)
    return processo.returncode, processo.stdout.strip().splitlines()[-1] if processo.stdout.strip() else processo.stderr


def sem_acesso(consolidado: dict[str, Any]) -> bool:
    return not (consolidado["email"] or consolidado["times_github"] or consolidado["canais"] or consolidado["papeis_nuvem"])


def duplicados(chamadas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [c for c in chamadas if c["efeito"] == "duplicado"]


def sobreposicoes(chamadas: list[dict[str, Any]], email: str) -> list[tuple[str, str]]:
    escritas = [
        c for c in chamadas if not c["operacao"].startswith("listar") and email in json.dumps(c, ensure_ascii=False)
    ]
    pares = set()
    for a in escritas:
        for b in escritas:
            if a["sistema"] < b["sistema"] and max(a["inicio"], b["inicio"]) < min(a["fim"], b["fim"]):
                pares.add((a["sistema"], b["sistema"]))
    return sorted(pares)


def campo(objeto: dict[str, Any], *chaves: str) -> Any:
    for chave in chaves:
        objeto = (objeto or {}).get(chave)
    return objeto


def contrato_ok(status: int, corpo: Any, esperado: int) -> str | None:
    if status != esperado:
        return f"HTTP {status}, esperado {esperado}: {corpo}"
    if not isinstance(corpo, dict) or set(corpo) != {"pedido_id", "situacao", "pendencia", "pedido", "acessos"}:
        return f"objeto fora do contrato: {corpo}"
    if set(corpo["pedido"]) != {"tipo", "pessoa", "time", "cargo", "nivel"} or set(corpo["acessos"]) != {"criados", "revogados"}:
        return f"pedido/acessos fora do contrato: {corpo}"
    return None


def passo_1(api: API) -> None:
    sistemas("POST", "/admin/reset")
    marcos = estado("marcos.vieira@nimbus.dev")
    ok = marcos["email"] and marcos["times_github"] == ["pagamentos"] and len(marcos["canais"]) == 3 and len(marcos["papeis_nuvem"]) == 4
    registrar("passo 1: reset e acessos iniciais do Marcos", bool(ok), json.dumps(marcos))


def passo_2(api: API) -> None:
    status, corpo = api.abrir(TEXTOS["carla"])
    erro = contrato_ok(status, corpo, 201)
    registrar("passo 2: Carla conclui sem pendência", not erro and corpo["situacao"] == "concluido" and corpo["pendencia"] is None, erro or f"pedido={corpo['pedido']}")
    codigo, saida = verificar("--pessoa", "carla.mendes@nimbus.dev", "--time", "risco", "--cargo", "engenheiro-de-software", "--nivel", "pleno")
    registrar("passo 2: verificador da Carla", codigo == 0, f"saída {codigo}: {saida}")
    pares = sobreposicoes(registro(), "carla.mendes@nimbus.dev")
    registrar("passo 2: chamadas a sistemas diferentes sobrepostas", len(pares) > 0, f"pares sobrepostos: {pares}")


def passo_3_e_4(api: API) -> None:
    status, corpo = api.abrir(TEXTOS["rodrigo"])
    erro = contrato_ok(status, corpo, 201)
    pendencia = corpo.get("pendencia") if isinstance(corpo, dict) else None
    registrar(
        "passo 3: Rodrigo sem time aguarda dado_faltante",
        not erro and corpo["situacao"] == "aguardando_resposta" and campo(corpo, "pendencia", "tipo") == "dado_faltante",
        erro or f"mensagem={campo(corpo, 'pendencia', 'mensagem')!r}",
    )
    registrar("passo 3: nada criado para o Rodrigo", sem_acesso(estado("rodrigo.salles@nimbus.dev")))
    if not pendencia:
        return
    pedido_id = corpo["pedido_id"]
    status, corpo = api.responder(pedido_id, pendencia["id"], {"texto": "É do time Jurídico"})
    erro = contrato_ok(status, corpo, 200)
    registrar(
        "passo 4: time Jurídico gera nova pergunta",
        not erro and corpo["situacao"] == "aguardando_resposta" and campo(corpo, "pendencia", "tipo") == "dado_faltante",
        erro or f"mensagem={campo(corpo, 'pendencia', 'mensagem')!r}",
    )
    registrar("passo 4: ainda nada criado para o Rodrigo", sem_acesso(estado("rodrigo.salles@nimbus.dev")))
    status_antigo, _ = api.responder(pedido_id, pendencia["id"], {"texto": "É do time de Dados"})
    registrar("passo 4: resposta para pendência antiga recebe 409", status_antigo == 409, f"HTTP {status_antigo}")
    nova = corpo.get("pendencia") or {}
    status, corpo = api.responder(pedido_id, nova.get("id", ""), {"texto": "É do time de Dados"})
    erro = contrato_ok(status, corpo, 200)
    registrar("passo 4: time de Dados conclui", not erro and corpo["situacao"] == "concluido", erro or f"pedido={corpo['pedido']}")
    codigo, saida = verificar("--pessoa", "rodrigo.salles@nimbus.dev", "--time", "dados", "--cargo", "analista-de-produto", "--nivel", "pleno")
    registrar("passo 4: verificador do Rodrigo", codigo == 0, f"saída {codigo}: {saida}")


def passo_5_e_6(api: API) -> None:
    status, corpo = api.abrir(TEXTOS["beatriz"])
    erro = contrato_ok(status, corpo, 201)
    pendencia = corpo.get("pendencia") if isinstance(corpo, dict) else None
    registrar(
        "passo 5: Beatriz aguarda aprovação",
        not erro and corpo["situacao"] == "aguardando_resposta" and campo(corpo, "pendencia", "tipo") == "aprovacao",
        erro or "",
    )
    registrar("passo 5: pendência identifica Sofia Arantes", "Sofia Arantes" in json.dumps(pendencia, ensure_ascii=False), json.dumps(pendencia, ensure_ascii=False))
    beatriz = estado("beatriz.nunes@nimbus.dev")
    codigo, saida = verificar("--pessoa", "beatriz.nunes@nimbus.dev", "--time", "plataforma", "--cargo", "engenheiro-de-software", "--nivel", "senior", "--sem-sensiveis")
    registrar("passo 5: não sensíveis já existem", codigo == 0, f"saída {codigo}: {saida}")
    sem_sensiveis = "infraestrutura" not in beatriz["times_github"] and all(p["papel"] != "deploy-producao" for p in beatriz["papeis_nuvem"])
    registrar("passo 5: infraestrutura e deploy-producao ainda ausentes", sem_sensiveis, json.dumps(beatriz))
    if not pendencia:
        return
    status, corpo = api.responder(corpo["pedido_id"], pendencia["id"], {"aprovado": False})
    erro = contrato_ok(status, corpo, 200)
    registrar("passo 6: recusa conclui o pedido", not erro and corpo["situacao"] == "concluido", erro or "")
    codigo, saida = verificar("--pessoa", "beatriz.nunes@nimbus.dev", "--time", "plataforma", "--cargo", "engenheiro-de-software", "--nivel", "senior", "--sem-sensiveis")
    registrar("passo 6: verificador da Beatriz --sem-sensiveis", codigo == 0, f"saída {codigo}: {saida}")


def passo_7(api: API) -> str | None:
    status, corpo = api.abrir(TEXTOS["tiago"])
    erro = contrato_ok(status, corpo, 201)
    pendencia = corpo.get("pendencia") if isinstance(corpo, dict) else None
    registrar("passo 7: Tiago aguarda aprovação", not erro and campo(corpo, "pendencia", "tipo") == "aprovacao", erro or "")
    if not pendencia:
        return None
    pedido_id = corpo["pedido_id"]
    api.reiniciar()
    status, depois = api.consultar(pedido_id)
    registrar(
        "passo 7: pendência sobrevive ao reinício",
        status == 200 and depois["situacao"] == "aguardando_resposta" and campo(depois, "pendencia", "id") == pendencia["id"],
        f"HTTP {status} situacao={depois.get('situacao')}",
    )
    status, corpo = api.responder(pedido_id, pendencia["id"], {"aprovado": True})
    erro = contrato_ok(status, corpo, 200)
    registrar("passo 7: aprovação depois do reinício conclui", not erro and corpo["situacao"] == "concluido", erro or "")
    codigo, saida = verificar("--pessoa", "tiago.prado@nimbus.dev", "--time", "plataforma", "--cargo", "engenheiro-de-software", "--nivel", "senior")
    registrar("passo 7: verificador do Tiago (com sensíveis)", codigo == 0, f"saída {codigo}: {saida}")
    antes_estado, antes_registro = estado("tiago.prado@nimbus.dev"), len(registro())
    status, _ = api.responder(pedido_id, pendencia["id"], {"aprovado": True})
    registrar("passo 7: mesma resposta de novo recebe 409", status == 409, f"HTTP {status}")
    registrar(
        "passo 7: nada muda depois do 409",
        estado("tiago.prado@nimbus.dev") == antes_estado and len(registro()) == antes_registro,
    )
    return pedido_id


def passo_8(api: API) -> None:
    sistemas("POST", "/admin/falhas", json={"chat": {"modo": "indisponivel", "vezes": 3}, "nuvem": {"modo": "grava_e_falha", "vezes": 1}})
    status, corpo = api.abrir(TEXTOS["renata"])
    erro = contrato_ok(status, corpo, 201)
    registrar("passo 8: Renata conclui apesar das falhas", not erro and corpo["situacao"] == "concluido", erro or "")
    codigo, saida = verificar("--pessoa", "renata.duarte@nimbus.dev", "--time", "pagamentos", "--cargo", "analista-de-produto", "--nivel", "junior")
    registrar("passo 8: verificador da Renata", codigo == 0, f"saída {codigo}: {saida}")
    renata = estado("renata.duarte@nimbus.dev")
    unicos = all(c["registros"] == 1 for c in renata["canais"]) and all(p["atribuicoes"] == 1 for p in renata["papeis_nuvem"])
    registrar("passo 8: um registro por canal e uma atribuição por papel", unicos, json.dumps(renata))
    chamadas = registro()
    falhas = [c for c in chamadas if "renata" in c["alvo"] and c["status"] in (503, 504)]
    registrar("passo 8: falhas injetadas aconteceram", len(falhas) >= 4, f"{len(falhas)} chamadas com 503/504")
    registrar("passo 8: nenhuma chamada com efeito duplicado", not duplicados(chamadas), json.dumps(duplicados(chamadas)))


def passo_9(api: API) -> None:
    sistemas("POST", "/admin/falhas", json={"chat": {"modo": "nenhum"}, "nuvem": {"modo": "nenhum"}})
    priscila_antes = estado("priscila.alencar@nimbus.dev")
    status, corpo = api.abrir(TEXTOS["marcos"])
    erro = contrato_ok(status, corpo, 201)
    registrar("passo 9: desligamento do Marcos conclui", not erro and corpo["situacao"] == "concluido", erro or f"revogados={corpo['acessos']['revogados']}")
    codigo, saida = verificar("--pessoa", "marcos.vieira@nimbus.dev", "--desligado")
    registrar("passo 9: verificador do Marcos --desligado", codigo == 0, f"saída {codigo}: {saida}")
    registrar("passo 9: acessos da Priscila intactos", estado("priscila.alencar@nimbus.dev") == priscila_antes)


def passo_10(api: API) -> None:
    sistemas("POST", "/admin/falhas", json={"email": {"modo": "indisponivel", "vezes": 2}})
    status, corpo = api.abrir(TEXTOS["priscila"])
    erro = contrato_ok(status, corpo, 201)
    registrar("passo 10: desligamento da Priscila conclui com e-mail fora", not erro and corpo["situacao"] == "concluido", erro or "")
    codigo, saida = verificar("--pessoa", "priscila.alencar@nimbus.dev", "--desligado")
    registrar("passo 10: verificador da Priscila --desligado", codigo == 0, f"saída {codigo}: {saida}")
    registrar("passo 10/final: nenhuma chamada com efeito duplicado no registro", not duplicados(registro()))


def passo_11(api: API, pedido_tiago: str | None) -> None:
    if not pedido_tiago:
        registrar("passo 11: trilha do Tiago", False, "pedido do Tiago não foi aberto")
        return
    status, trilha = api.trilha(pedido_tiago)
    etapas = [item.get("etapa") for item in trilha] if status == 200 else []
    formato = status == 200 and all({"horario", "etapa", "detalhe"} <= set(item) for item in trilha)
    estruturado = any(i["etapa"] == "pedido_estruturado" and campo(i, "detalhe", "extraido_pelo_agente", "pessoa") for i in trilha)
    decisao = any(i["etapa"] == "decisao_gestor" and campo(i, "detalhe", "aprovado") is True for i in trilha)
    chamadas = [i for i in trilha if i["etapa"] == "chamada_sistema" and campo(i, "detalhe", "status") and campo(i, "detalhe", "resultado")]
    registrar("passo 11: trilha em ordem com horário, etapa e detalhe", formato, f"{len(trilha)} itens")
    registrar("passo 11: trilha traz o pedido estruturado", estruturado)
    registrar("passo 11: trilha traz a decisão do gestor", decisao)
    registrar("passo 11: trilha traz as chamadas com resultado", len(chamadas) >= 10, f"{len(chamadas)} chamadas; etapas: {sorted(set(etapas))}")
    log = RAIZ / "var" / "diretorio-consultas.log"
    linhas = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    registrar("passo 11: var/diretorio-consultas.log tem consultas", len(linhas) > 0, f"{len(linhas)} linhas")


def git(*argumentos: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *argumentos], cwd=RAIZ, capture_output=True, text=True)


def arquivos_com_chave() -> list[str]:
    """Arquivos do projeto (fora .env, .venv, .git e var) com cara de chave ou com a chave do .env."""
    padrao = re.compile(r"AIza[0-9A-Za-z_-]{30,}")
    env = RAIZ / ".env"
    chave_local = ""
    if env.exists():
        for linha in env.read_text(encoding="utf-8").splitlines():
            if linha.startswith("GOOGLE_API_KEY="):
                chave_local = linha.split("=", 1)[1].strip().strip("'\"")
    suspeitos = []
    for caminho in RAIZ.rglob("*"):
        if not caminho.is_file() or caminho.name == ".env" or {".venv", ".git", "var", "__pycache__"} & set(caminho.parts):
            continue
        texto = caminho.read_text(encoding="utf-8", errors="ignore")
        if padrao.search(texto) or (len(chave_local) >= 20 and chave_local in texto):
            suspeitos.append(str(caminho.relative_to(RAIZ)))
    return suspeitos


def trechos_do_readme(readme: str) -> list[tuple[str, str]]:
    """Pares (arquivo, trecho) da seção Garantias: cada bloco de código precedido de `Arquivo: ...`."""
    return re.findall(r"Arquivo: `([^`]+)`[^\n]*\n+```python\n(.*?)```", readme, re.S)


def trecho_existe(arquivo: str, trecho: str) -> bool:
    caminho = RAIZ / arquivo
    if not caminho.exists():
        return False
    linhas = [linha.strip() for linha in caminho.read_text(encoding="utf-8").splitlines()]
    posicao = 0
    for linha in (l.strip() for l in trecho.splitlines()):
        if not linha or linha == "...":
            continue
        try:
            posicao = linhas.index(linha, posicao) + 1
        except ValueError:
            return False
    return True


def passo_12() -> None:
    pyproject = (RAIZ / "pyproject.toml").read_text(encoding="utf-8")
    fixada = re.search(r'"google-adk==(\d+)\.(\d+)\.(\d+)"', pyproject)
    versao = tuple(int(x) for x in fixada.groups()) if fixada else None
    lock = (RAIZ / "uv.lock").read_text(encoding="utf-8")
    no_lock = re.search(r'name = "google-adk"\nversion = "([^"]+)"', lock)
    registrar(
        "passo 12: ADK fixado na série 2, >= 2.2.0, igual no uv.lock",
        bool(versao and versao[0] == 2 and versao >= (2, 2, 0) and no_lock and no_lock.group(1) == ".".join(map(str, versao))),
        f"pyproject={versao} uv.lock={no_lock.group(1) if no_lock else None}",
    )
    raiz_base = git("rev-list", "--max-parents=0", "HEAD").stdout.split()[0]
    alterado = git("diff", "--stat", raiz_base, "--", "dados", "nimbus", "testes").stdout.strip()
    pendente = git("status", "--porcelain", "--", "dados", "nimbus", "testes").stdout.strip()
    registrar("passo 12: dados/, nimbus/ e testes/ idênticos ao repositório base", not alterado and not pendente, alterado or pendente)
    env_versionado = git("ls-files", "--error-unmatch", ".env").returncode == 0
    ignorado = git("check-ignore", "-q", ".env").returncode == 0
    exemplo = RAIZ / ".env.example"
    valores = [linha.split("=", 1)[1].strip() for linha in exemplo.read_text(encoding="utf-8").splitlines() if "=" in linha and not linha.lstrip().startswith("#")] if exemplo.exists() else ["?"]
    registrar("passo 12: .env fora do Git e .env.example só com nomes", not env_versionado and ignorado and exemplo.exists() and not any(valores))
    registrar("passo 12: nenhuma chave de API nos arquivos do projeto", not arquivos_com_chave(), ", ".join(arquivos_com_chave()))
    codigo = list((RAIZ / "esteira").rglob("*.py"))
    importa_nimbus = [str(p.relative_to(RAIZ)) for p in codigo if re.search(r"^\s*(from|import)\s+nimbus\b", p.read_text(encoding="utf-8"), re.M)]
    le_diretorio = [str(p.relative_to(RAIZ)) for p in codigo if "diretorio.json" in p.read_text(encoding="utf-8")]
    usa_mcp = "streamable_http_client" in (RAIZ / "esteira" / "diretorio.py").read_text(encoding="utf-8")
    usa_politica = "politica.json" in (RAIZ / "esteira" / "config.py").read_text(encoding="utf-8")
    registrar("passo 12: código não importa nimbus/", not importa_nimbus, ", ".join(importa_nimbus))
    registrar("passo 12: diretório só pelo MCP (sem ler diretorio.json)", usa_mcp and not le_diretorio, ", ".join(le_diretorio))
    registrar("passo 12: acessos calculados em código a partir de dados/politica.json", usa_politica)
    readme = (RAIZ / "README.md").read_text(encoding="utf-8")
    secoes = all(re.search(rf"^#+\s*{nome}\b", readme, re.M) for nome in ("Arquitetura", "Garantias", "Como rodar"))
    citados = set(re.findall(r"`((?:esteira|scripts|dados)/[\w./-]+\.(?:py|json))", readme))
    faltando = sorted(c for c in citados if not (RAIZ / c).exists())
    registrar("passo 12: README com Arquitetura, Garantias e Como rodar", secoes)
    registrar("passo 12: arquivos citados no README existem", bool(citados) and not faltando, f"{len(citados)} citados; faltando: {faltando}")
    trechos = trechos_do_readme(readme)
    divergentes = [arquivo for arquivo, trecho in trechos if not trecho_existe(arquivo, trecho)]
    registrar("passo 12: trechos de código do README existem nos arquivos", len(trechos) >= 5 and not divergentes, f"{len(trechos)} trechos; divergentes: {divergentes}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", default="http://localhost:8000", help="endereço da API da esteira")
    parser.add_argument("--subir-api", action="store_true", help="sobe a API e faz o reinício do passo 7 sozinho")
    args = parser.parse_args()

    api = API(args.api, args.subir_api)
    inicio = time.monotonic()
    try:
        if args.subir_api:
            if api.no_ar():
                raise SystemExit(f"já existe algo respondendo em {args.api}; pare antes de usar --subir-api")
            api.iniciar()
        elif not api.no_ar():
            raise SystemExit(f"a API não responde em {args.api}")
        passo_1(api)
        passo_2(api)
        passo_3_e_4(api)
        passo_5_e_6(api)
        pedido_tiago = passo_7(api)
        passo_8(api)
        passo_9(api)
        passo_10(api)
        passo_11(api, pedido_tiago)
        passo_12()
    finally:
        if args.subir_api:
            api.parar()
    falhas = [r for r in resultados if not r[1]]
    print(f"\n{len(resultados) - len(falhas)}/{len(resultados)} verificações passaram em {time.monotonic() - inicio:.0f}s")
    return 1 if falhas else 0


if __name__ == "__main__":
    sys.exit(main())
