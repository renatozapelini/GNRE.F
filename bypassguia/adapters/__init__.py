"""Registro dos adapters por UF."""

from __future__ import annotations

from .base import (
    BaseAdapter,
    CaptchaRequerido,
    DivergenciaGuia,
    FalhaPortal,
    LoteConcluido,
    RecusaPortal,
    Resultado,
)
from .es import AdapterES
from .gnre_site import AdapterPortalGNRE
from .pr import AdapterPR
from .sp import AdapterSP

ADAPTERS: dict[str, type[BaseAdapter]] = {
    "ES": AdapterES,
    "PR": AdapterPR,
    "SP": AdapterSP,
}

UFS_ATENDIDAS = tuple(sorted(ADAPTERS))


def adapter_para(uf: str, config: dict, log=None) -> BaseAdapter:
    uf = (uf or "").strip().upper()
    classe = ADAPTERS.get(uf)
    if classe is None:
        raise FalhaPortal(f"Nenhum robô implementado para a UF {uf or '?'}.")
    return classe(config, log=log)


def adapter_portal_gnre(uf: str, config: dict, log=None) -> BaseAdapter:
    """Robô do site nacional do GNRE (serve qualquer UF)."""
    return AdapterPortalGNRE(config, log=log, uf=uf)


__all__ = [
    "ADAPTERS",
    "UFS_ATENDIDAS",
    "BaseAdapter",
    "CaptchaRequerido",
    "DivergenciaGuia",
    "FalhaPortal",
    "LoteConcluido",
    "RecusaPortal",
    "Resultado",
    "adapter_para",
    "adapter_portal_gnre",
]
