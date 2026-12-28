"""Trilha de auditoria por pedido, gravada em SQLite para sobreviver a reinícios.

Quem escreve aqui: a API (pedido recebido, falha), o plugin do ADK (perguntas
ao RH, pedidos de aprovação, respostas recebidas, falhas de nó, chamadas ao
modelo), os nós do workflow (consultas ao diretório, pedido estruturado,
política aplicada, decisão do gestor, conclusão) e o cliente dos sistemas
(cada chamada com o resultado).
"""

import json
import sqlite3
import threading
from datetime import datetime, UTC
from pathlib import Path
from typing import Any

ESQUEMA = """
CREATE TABLE IF NOT EXISTS pedidos (
    pedido_id TEXT PRIMARY KEY,
    criado_em TEXT NOT NULL,
    falhou INTEGER NOT NULL DEFAULT 0,
    erro TEXT
);
CREATE TABLE IF NOT EXISTS trilha (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id TEXT NOT NULL,
    horario TEXT NOT NULL,
    etapa TEXT NOT NULL,
    detalhe TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trilha_por_pedido ON trilha (pedido_id, seq);
"""


def agora() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class Trilha:
    def __init__(self, caminho: Path) -> None:
        caminho.parent.mkdir(parents=True, exist_ok=True)
        self._trava = threading.Lock()
        self._conexao = sqlite3.connect(caminho, check_same_thread=False, isolation_level=None)
        self._conexao.execute("PRAGMA journal_mode=WAL")
        self._conexao.executescript(ESQUEMA)

    def registrar(self, pedido_id: str, etapa: str, detalhe: dict[str, Any]) -> None:
        texto = json.dumps(detalhe, ensure_ascii=False, default=str)
        with self._trava:
            self._conexao.execute(
                "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
                (pedido_id, agora(), etapa, texto),
            )

    def listar(self, pedido_id: str) -> list[dict[str, Any]]:
        with self._trava:
            linhas = self._conexao.execute(
                "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,)
            ).fetchall()
        return [{"horario": h, "etapa": e, "detalhe": json.loads(d)} for h, e, d in linhas]

    # Registro dos pedidos: existência e falha definitiva da execução.

    def criar_pedido(self, pedido_id: str) -> None:
        with self._trava:
            self._conexao.execute("INSERT INTO pedidos (pedido_id, criado_em) VALUES (?, ?)", (pedido_id, agora()))

    def existe(self, pedido_id: str) -> bool:
        with self._trava:
            linha = self._conexao.execute("SELECT 1 FROM pedidos WHERE pedido_id = ?", (pedido_id,)).fetchone()
        return linha is not None

    def marcar_falha(self, pedido_id: str, erro: str) -> None:
        with self._trava:
            self._conexao.execute("UPDATE pedidos SET falhou = 1, erro = ? WHERE pedido_id = ?", (erro, pedido_id))

    def falhou(self, pedido_id: str) -> bool:
        with self._trava:
            linha = self._conexao.execute("SELECT falhou FROM pedidos WHERE pedido_id = ?", (pedido_id,)).fetchone()
        return bool(linha and linha[0])

    def fechar(self) -> None:
        with self._trava:
            self._conexao.close()
