"""Esquemas trocados entre a API, o agente e o workflow."""

from typing import Literal

from pydantic import BaseModel, Field


class PedidoExtraido(BaseModel):
    """Saída estruturada do agente intérprete (output schema)."""

    tipo: Literal["admissao", "desligamento"] | None = Field(
        default=None, description="admissao quando a pessoa entra, desligamento quando sai; null se não estiver claro"
    )
    pessoa: str | None = Field(default=None, description="nome completo da pessoa, como escrito no texto")
    time: str | None = Field(default=None, description="id do time da lista do diretório, ou o termo citado se não estiver na lista")
    cargo: str | None = Field(default=None, description="id do cargo da lista do diretório, ou o termo citado se não estiver na lista")
    nivel: str | None = Field(default=None, description="junior, pleno ou senior, ou o termo citado se for outro")


class RespostaRH(BaseModel):
    """Resposta a uma pendência do tipo dado_faltante."""

    texto: str = Field(min_length=1)


class DecisaoGestor(BaseModel):
    """Resposta a uma pendência do tipo aprovacao."""

    aprovado: bool
