"""Configuração do BypassGuia."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from .paths import CONFIG_PATH

PADRAO: dict[str, Any] = {
    "modo_visivel": False,
    "abrir_pdf": True,
    "tentar_visivel_em_captcha": True,
    "exibir_somente_captcha": True,
    "navegador_fora_da_tela": True,
    # Firefox: o Chromium corrompia a máscara do CNPJ no portal nacional
    # (decisão do usuário em 2026-12-09). "chromium" volta pelo config.
    "navegador_robo": "firefox",
    # Portais estaduais (SP/ES/PR): o Chromium preenche os vue-multiselect
    # do GR-PR sem os timeouts de estabilidade do Firefox (decisão do
    # usuário em 2026-12-09). O site nacional continua no Firefox.
    "navegador_robo_estadual": "chromium",
    # Mascara os sinais de automação do Chromium do robô (navigator.webdriver
    # e --enable-automation): o reCAPTCHA v3 do GR-PR devolvia Score (0.0)
    # mesmo com o preenchimento correto (17/12/2026).
    "modo_discreto": True,
    "timeout_ms": 45000,
    "espera_portal_ms": 20000,
    "captcha_timeout_ms": 300000,
    # Site nacional do GNRE: atende qualquer UF (fallback do WS).
    # Ajustes de uma UF específica entram em "ufs.<UF>" e sobrepõem este bloco.
    "portal_gnre": {
        "url": "https://www.gnre.pe.gov.br:444/gnre/v/guia/index",
        "receita": "100030",
        "tipo_doc_origem": "07",
    },
    "ufs": {
        "SP": {
            "ativo": True,
            "url": "https://www4.fazenda.sp.gov.br/DareICMS/GnreLote",
            "receita_gnre": "100030",
            "telefone_fallback": "4835121000",
        },
        "ES": {
            "ativo": True,
            "url": "https://s1-internet.sefaz.es.gov.br/site-internet-dua/emissao/dua/icms-transporte",
            "servico_outros_estados": "1458",
            "servico_autonomo": "1459",
            "informacao": "CT-e {chave}",
            "exige_cte": True,
        },
        "PR": {
            "ativo": True,
            "url": "https://emitirgrpr.sefa.pr.gov.br/arrecadacao/emitir/guiatela",
            "categoria": 1,
            "categoria_texto": "ICMS",
            "arrecadacao": 1317,
            "arrecadacao_texto": "Transporte",
            "uga": 990000,
            "telefone_fallback": "4835121000",
            "email": "",
            "exige_cte": True,
        },
        "GO": {
            "ativo": True,
            "url": "https://arr.economia.go.gov.br/arr-www/view/entradaContribuinte.jsf",
            "tipo_contribuinte": "nao_inscrito",
            "menu_texto": "OUTRAS RECEITAS DO TESOURO ESTADUAL",
            "receita_codigo": "",
            "receita_texto": "TRANSPORTE",
        },
        "RS": {
            "ativo": True,
            "receita": "100030",
            "tipo_doc_origem": "07",
        },
        "RJ": {
            "ativo": True,
            "detalhamento": "000086",
        },
    },
}


def _merge(base: dict[str, Any], dados: dict[str, Any]) -> dict[str, Any]:
    resultado = deepcopy(base)
    for chave, valor in dados.items():
        if isinstance(valor, dict) and isinstance(resultado.get(chave), dict):
            resultado[chave] = _merge(resultado[chave], valor)
        else:
            resultado[chave] = valor
    return resultado


def carregar() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        salvar(PADRAO)
        return deepcopy(PADRAO)
    try:
        dados = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return deepcopy(PADRAO)
    return _merge(PADRAO, dados)


def salvar(config: dict[str, Any]) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
    )
