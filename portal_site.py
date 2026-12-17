"""Guia emitida no site nacional do GNRE (robô BypassGuia) como fallback do WS.

Usado quando o WebService não conclui o lote ou falha de forma transitória:
o robô abre o site nacional no Firefox do robô, preenche a guia com os dados
do XML do lote/documento, valida e baixa o PDF. O PDF só é entregue depois
de conferido contra o XML (guia divergente nunca vira PDF pagável).
"""

from __future__ import annotations

from pathlib import Path

from gnre_api import ResultadoEmissao

_PREFIXO = {"aviso": "AVISO: ", "erro": "ERRO: "}


def emitir(
    caminho: str | Path,
    dados=None,
    log=None,
    visivel: bool | None = None,
    saida_dir: Path | None = None,
    vencimento=None,
    pagamento=None,
    liberar=None,
    tipo_doc_origem: str | None = None,
    detalhamento: str | None = None,
    cancelar=None,
) -> ResultadoEmissao:
    """Emite a guia no site nacional e devolve o resultado no formato do app."""

    def _log(mensagem: str, nivel: str = "info") -> None:
        if log is not None:
            log(_PREFIXO.get(nivel, "") + mensagem)

    config: dict = {}
    try:
        from bypassguia.config import carregar
        from bypassguia.runner import Runner

        config = carregar()
        if visivel is not None:
            config["modo_visivel"] = bool(visivel)
        # Portal pediu captcha: abre o navegador (só o quadro do desafio) e
        # espera o usuário resolver, mesmo que a emissão tenha começado oculta.
        config["tentar_visivel_em_captcha"] = True
        config["exibir_somente_captcha"] = True
        if callable(liberar):
            config["liberar_emissao"] = liberar
        if callable(cancelar):
            config["cancelar_emissao"] = cancelar
        runner = Runner(
            config=config,
            log=_log,
            saida_dir=Path(saida_dir) if saida_dir else None,
        )
        entrega = runner.processar(
            caminho,
            nacional=True,
            vencimento=vencimento,
            pagamento=pagamento,
            tipo_doc_origem=tipo_doc_origem or None,
            detalhamento=detalhamento or None,
        )
    except Exception as erro:  # navegador ausente, portal fora do ar, etc.
        return ResultadoEmissao(
            sucesso=False,
            ambiente="portal",
            dados=dados,
            falha_origem="portal",
            mensagens=[f"Falha no robô do site nacional do GNRE: {erro}"],
        )

    detalhes = dict(entrega.detalhes or {})
    resultado = ResultadoEmissao(
        sucesso=entrega.estado == "ok",
        ambiente="portal",
        dados=dados,
        avisos=list(entrega.avisos),
        pdf_path=entrega.pdf,
        numero_controle=str(entrega.identificador or ""),
        linha_digitavel=str(detalhes.get("linha_digitavel") or ""),
        valor=str(detalhes.get("valor") or ""),
        falha_origem="portal",
    )
    if entrega.estado == "ok":
        resultado.pdf_local = True
        resultado.mensagens.append(
            "Guia emitida no site nacional do GNRE (modo robô) e conferida "
            "contra o documento."
        )
        return resultado
    if entrega.estado == "divergente":
        resultado.sucesso = False
        resultado.guia_divergente = True
        resultado.divergencias = [entrega.mensagem]
        resultado.pdf_path = None
        resultado.mensagens = [entrega.mensagem]
        return resultado
    if entrega.estado == "captcha":
        resultado.sucesso = False
        resultado.pdf_path = None
        if config.get("modo_visivel"):
            resultado.mensagens = [
                "O tempo para resolver o captcha no navegador terminou.",
                entrega.mensagem,
            ]
        else:
            resultado.mensagens = [
                "O site do GNRE pediu captcha: o navegador abriu automaticamente "
                "para você resolver, mas o tempo terminou. Emita novamente e "
                "conclua a verificação na janela do navegador.",
                entrega.mensagem,
            ]
        return resultado
    resultado.sucesso = False
    resultado.pdf_path = None
    resultado.mensagens = [
        entrega.mensagem or "Falha ao emitir pelo site nacional do GNRE."
    ]
    return resultado
