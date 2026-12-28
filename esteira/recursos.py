"""Recursos compartilhados pelos nós do workflow, montados uma vez na subida da API."""

from dataclasses import dataclass

import httpx

from esteira.config import Config
from esteira.diretorio import DiretorioMCP
from esteira.politica import Politica
from esteira.trilha import Trilha


@dataclass
class Recursos:
    config: Config
    trilha: Trilha
    politica: Politica
    diretorio: DiretorioMCP
    http: httpx.AsyncClient


_recursos: Recursos | None = None


def configurar(recursos: Recursos) -> None:
    global _recursos
    _recursos = recursos


def recursos() -> Recursos:
    if _recursos is None:
        raise RuntimeError("recursos da esteira não configurados")
    return _recursos
