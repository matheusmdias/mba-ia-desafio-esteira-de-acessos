"""Política de acessos aplicada em código (garantia 1).

A lista de acessos de uma pessoa é a soma de três blocos de
`dados/politica.json`: `todos`, o bloco do time em `por_time` e o bloco do
nível em `por_nivel`. O bloco `sensiveis` só marca quais desses acessos
dependem do gestor. O modelo não participa de nada aqui.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Chave da política -> sistema da Nimbus que concede o acesso.
SISTEMA_DA_CHAVE = {"times_github": "github", "canais": "chat", "papeis_nuvem": "nuvem"}
SISTEMAS = ("email", "github", "chat", "nuvem")


@dataclass(frozen=True)
class Acesso:
    sistema: str
    recurso: str
    sensivel: bool = False

    @property
    def rotulo(self) -> str:
        return f"{self.sistema}:{self.recurso}"

    def como_dict(self) -> dict[str, Any]:
        return {"sistema": self.sistema, "recurso": self.recurso, "sensivel": self.sensivel}


class Politica:
    def __init__(self, dados: dict[str, Any]) -> None:
        self._dados = dados

    @classmethod
    def carregar(cls, caminho: Path) -> "Politica":
        with caminho.open(encoding="utf-8") as arquivo:
            return cls(json.load(arquivo))

    def _blocos(self, time: str, nivel: str) -> list[dict[str, Any]]:
        return [
            self._dados.get("todos", {}),
            self._dados.get("por_time", {}).get(time, {}),
            self._dados.get("por_nivel", {}).get(nivel, {}),
        ]

    def _sensivel(self, chave: str, recurso: str) -> bool:
        return recurso in self._dados.get("sensiveis", {}).get(chave, [])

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

    def escopo_de_revogacao(self) -> dict[str, list[str]]:
        """Todos os times do GitHub e canais citados em qualquer bloco, inclusive os sensíveis.

        Não existe rota que liste os times ou canais de uma pessoa, então o
        desligamento confere cada um que a política conhece. Papéis da nuvem
        são listados pelo e-mail direto no sistema.
        """
        blocos = [
            self._dados.get("todos", {}),
            *self._dados.get("por_time", {}).values(),
            *self._dados.get("por_nivel", {}).values(),
            self._dados.get("sensiveis", {}),
        ]
        escopo: dict[str, list[str]] = {}
        for chave, sistema in SISTEMA_DA_CHAVE.items():
            recursos = [recurso for bloco in blocos for recurso in bloco.get(chave, [])]
            escopo[sistema] = list(dict.fromkeys(recursos))
        return escopo
