"""Configuração lida do ambiente (e do .env na raiz do projeto)."""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent

MODELO_PADRAO = "gemini-3.1-flash-lite-preview"
RESERVAS_PADRAO = ("gemini-3-flash-preview", "gemini-flash-latest")


def _env(nome: str, padrao: str) -> str:
    """Valor da variável; vazio conta como ausente, para o .env copiado do .env.example funcionar."""
    valor = os.environ.get(nome, "").strip()
    return valor or padrao


def _caminho(valor: str) -> Path:
    caminho = Path(valor)
    return caminho if caminho.is_absolute() else RAIZ / caminho


@dataclass(frozen=True)
class Config:
    host: str
    porta: int
    sistemas_url: str
    diretorio_url: str
    modelo: str
    modelos_reserva: tuple[str, ...]
    timeout_modelo_s: float
    caminho_politica: Path
    caminho_sessoes: Path
    caminho_trilha: Path


def carregar_config() -> Config:
    load_dotenv(RAIZ / ".env")
    if not os.environ.get("GOOGLE_GENAI_USE_VERTEXAI", "").strip():
        os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "FALSE"
    reservas = _env("ESTEIRA_MODELOS_RESERVA", ",".join(RESERVAS_PADRAO))
    return Config(
        host=_env("ESTEIRA_HOST", "127.0.0.1"),
        porta=int(_env("ESTEIRA_PORTA", "8000")),
        sistemas_url=_env("NIMBUS_SISTEMAS_URL", "http://localhost:8100").rstrip("/"),
        diretorio_url=_env("NIMBUS_DIRETORIO_URL", "http://localhost:8765/mcp"),
        modelo=_env("ESTEIRA_MODELO", MODELO_PADRAO),
        modelos_reserva=tuple(m.strip() for m in reservas.split(",") if m.strip()),
        timeout_modelo_s=float(_env("ESTEIRA_TIMEOUT_MODELO_S", "20")),
        caminho_politica=_caminho(_env("ESTEIRA_POLITICA", "dados/politica.json")),
        caminho_sessoes=_caminho(_env("ESTEIRA_BANCO_SESSOES", "var/esteira-sessoes.db")),
        caminho_trilha=_caminho(_env("ESTEIRA_BANCO_TRILHA", "var/esteira-trilha.db")),
    )
