"""Normalização de texto e regra do endereço de e-mail corporativo."""

import re
import unicodedata

DOMINIO_EMAIL = "nimbus.dev"


def sem_acentos(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def normalizar(texto: str | None) -> str:
    """Minúsculas, sem acentos e com espaços simples, para comparar termos."""
    if not texto:
        return ""
    return re.sub(r"\s+", " ", sem_acentos(texto).casefold()).strip()


def partes_do_nome(nome: str | None) -> list[str]:
    """Palavras do nome em minúsculas, sem acentos e sem pontuação."""
    palavras = [re.sub(r"[^a-z0-9-]", "", p) for p in normalizar(nome).split(" ")]
    return [p.strip("-") for p in palavras if p.strip("-")]


def endereco_email(nome_completo: str) -> str:
    """Primeiro nome e último sobrenome, em minúsculas, sem acentos, separados por ponto.

    "Carla Mendes" -> carla.mendes@nimbus.dev
    "José da Silva Araújo" -> jose.araujo@nimbus.dev
    """
    partes = partes_do_nome(nome_completo)
    if len(partes) < 2:
        raise ValueError(f"nome sem sobrenome: {nome_completo!r}")
    return f"{partes[0]}.{partes[-1]}@{DOMINIO_EMAIL}"
