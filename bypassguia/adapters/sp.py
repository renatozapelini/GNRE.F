"""Adapter de São Paulo: DARE ICMS via 'Gnre em Lote (arquivo XML)'.

O DARE Unitário de SP quebra no 'Consultar' do CNPJ (erro interno
`IndexOutOfRange` no serviço de receitas da SEFAZ-SP). O lote por XML-GNRE
faz o mesmo DARE sem essa consulta: sobe o XML de lote, processa e baixa
o ZIP com o PDF do DARE.
"""

from __future__ import annotations

import io
import re
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import date
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeout

from ..models import Guia, somente_digitos
from .base import BaseAdapter, FalhaPortal, Resultado

NS = "http://www.gnre.pe.gov.br"


def montar_lote_gnre(guia: Guia, receita: str = "100030", telefone_fallback: str = "") -> str:
    """XML de lote GNRE 2.00 com uma guia para SP, no formato aceito pelo portal."""
    emit = guia.emitente
    cnpj = somente_digitos(emit.documento)
    municipio = somente_digitos(emit.municipio_codigo)[-5:]
    faltando = [
        rotulo
        for rotulo, valor in (
            ("CNPJ/CPF", cnpj),
            ("razão social", emit.nome),
            ("endereço", emit.endereco_completo),
            ("município IBGE", municipio if len(municipio) == 5 else ""),
            ("CEP", somente_digitos(emit.cep)),
        )
        if not valor
    ]
    if faltando:
        raise FalhaPortal(
            "SP: o CT-e não traz os dados exigidos pelo lote ("
            + ", ".join(faltando)
            + ")."
        )
    vencimento = guia.vencimento or date.today()
    numero = somente_digitos(guia.numero_cte)
    if not numero:
        chave = somente_digitos(guia.chave_cte)
        if len(chave) == 44:
            numero = chave[25:34].lstrip("0")
    if not numero:
        raise FalhaPortal("SP: o CT-e sem número e sem chave válida para o documento de origem.")
    mes = guia.referencia_mes or vencimento.month
    ano = guia.referencia_ano or vencimento.year
    telefone = somente_digitos(emit.telefone) or somente_digitos(telefone_fallback)
    valor = f"{guia.valor:.2f}"

    ET.register_namespace("", NS)

    def no(pai: ET.Element, nome: str, texto: str | None = None, **attrs: str) -> ET.Element:
        filho = ET.SubElement(pai, f"{{{NS}}}{nome}", attrs)
        if texto is not None:
            filho.text = str(texto)
        return filho

    lote = ET.Element(f"{{{NS}}}TLote_GNRE", {"versao": "2.00"})
    dados = no(no(lote, "guias"), "TDadosGNRE", versao="2.00")
    no(dados, "ufFavorecida", "SP")
    no(dados, "tipoGnre", "0")
    contribuinte = no(dados, "contribuinteEmitente")
    no(no(contribuinte, "identificacao"), "CNPJ", cnpj)
    no(contribuinte, "razaoSocial", (emit.nome or "")[:60])
    no(contribuinte, "endereco", (emit.endereco_completo or "")[:60])
    no(contribuinte, "municipio", municipio)
    no(contribuinte, "uf", (emit.uf or guia.uf or "")[:2].upper())
    no(contribuinte, "cep", somente_digitos(emit.cep)[:8])
    if telefone:
        no(contribuinte, "telefone", telefone[:11])
    item = no(no(dados, "itensGNRE"), "item")
    no(item, "receita", receita)
    no(item, "documentoOrigem", numero, tipo="07")
    referencia = no(item, "referencia")
    no(referencia, "periodo", "0")
    no(referencia, "mes", f"{mes:02d}")
    no(referencia, "ano", f"{ano:04d}")
    no(item, "dataVencimento", vencimento.isoformat())
    no(item, "valor", valor, tipo="11")
    no(dados, "valorGNRE", valor)
    no(dados, "dataPagamento", date.today().isoformat())
    return ET.tostring(lote, encoding="utf-8", xml_declaration=True).decode("utf-8")


class AdapterSP(BaseAdapter):
    uf = "SP"
    nome = "DARE ICMS - GNRE em Lote (XML)"
    URL = "https://www4.fazenda.sp.gov.br/DareICMS/GnreLote"
    oculto_headless = True

    def emitir(self, page: Page, guia: Guia) -> Resultado:
        cfg = self.config.get("ufs", {}).get("SP", {}) or {}
        xml = montar_lote_gnre(
            guia,
            receita=str(cfg.get("receita_gnre") or "100030"),
            telefone_fallback=str(cfg.get("telefone_fallback") or ""),
        )

        self.log("SP: abrindo o portal do DARE (lote XML-GNRE)", "passo")
        page.goto(self.URL, wait_until="domcontentloaded")
        self.esperar(page, "#uplXmlGnre", estado="attached")

        downloads: list = []
        page.on("download", lambda d: downloads.append(d))
        with tempfile.NamedTemporaryFile(
            "w", prefix="lote_sp_", suffix=".xml", delete=False, encoding="utf-8"
        ) as temporario:
            temporario.write(xml)
        arquivo = Path(temporario.name)
        try:
            self.log("SP: enviando o lote XML ao portal", "passo")
            page.set_input_files("#uplXmlGnre", str(arquivo))
            try:
                page.wait_for_function(
                    "() => { const v = document.getElementById('idArquivo');"
                    " return v && (v.value || '').length > 0; }",
                    timeout=90000,
                )
            except PlaywrightTimeout as erro:
                aviso = self._modal(page) or self.erro_na_pagina(page)
                self.diagnostico(page, "sp_upload")
                raise FalhaPortal(
                    "SP: o portal recusou o XML do lote. " + (aviso or "sem mensagem.")
                ) from erro
        finally:
            try:
                arquivo.unlink()
            except OSError:
                pass

        self.log("SP: processando o lote no portal", "passo")
        # O processamento do lote emite os DAREs: não repetir depois daqui.
        self.submeteu = True
        self.clicar(page, "#btnProcessarLote")
        try:
            page.wait_for_function(
                """() => {
                    const ok = document.getElementById('divResultadoSucesso');
                    const err = document.getElementById('divResultadoErro');
                    return (ok && ok.style.display === 'block') ||
                           (err && err.style.display === 'block');
                }""",
                timeout=180000,
            )
        except PlaywrightTimeout as erro:
            self.diagnostico(page, "sp_processar")
            raise FalhaPortal(
                "SP: o portal não respondeu ao 'Processar Lote' em 3 minutos. "
                "Nada foi emitido; tente novamente."
            ) from erro

        sucesso = page.evaluate(
            "() => document.getElementById('divResultadoSucesso').style.display === 'block'"
        )
        if not sucesso:
            linhas = page.evaluate(
                """() => Array.from(document.querySelectorAll('#tabelaErros tbody tr'))
                       .map(tr => Array.from(tr.cells).map(td => td.innerText.trim()).join(' - '))"""
            )
            self.diagnostico(page, "sp_lote_recusado")
            detalhe = " | ".join(linhas[:4]) if linhas else self._modal(page)
            raise FalhaPortal(
                "SP: o lote foi recusado pelo portal" + (f": {detalhe}" if detalhe else ".")
            )

        self.log("SP: gerando e baixando o DARE", "passo")
        self.clicar(page, "#btnSucessoGerarDAREs")
        limite = time.monotonic() + 90
        while time.monotonic() < limite and not downloads:
            if self.visivel(page, "#opcaoCaptcha2"):
                resolvido = self.aguardar_captcha(
                    page,
                    lambda: bool(downloads),
                    "geracao",
                    "a SEFAZ-SP pediu captcha para gerar o DARE. Digite o código "
                    "no navegador e confirme para continuar",
                )
                if not resolvido:
                    self.falhar_captcha(
                        page,
                        "geracao",
                        "SP: captcha exigido para gerar o DARE.",
                        "SP: tempo esgotado aguardando a resolução do captcha na geração do DARE.",
                    )
                break
            aviso = self._modal(page)
            if aviso:
                self.diagnostico(page, "sp_geracao")
                raise FalhaPortal(f"SP: o portal recusou a geração do DARE: {aviso}")
            page.wait_for_timeout(400)

        if not downloads:
            self.diagnostico(page, "sp_sem_download")
            raise FalhaPortal(
                "SP: o portal não devolveu o DARE depois de gerar. Nada foi pago; "
                "confira a emissão no portal antes de repetir."
            )

        caminho = downloads[0].path()
        conteudo = Path(caminho).read_bytes() if caminho else b""
        pdf, nome_arquivo = self._extrair_pdf(conteudo)
        return Resultado(
            pdf=pdf,
            identificador=self._numero_dare(pdf),
            detalhes={
                "arquivo": nome_arquivo,
                "receita": str(cfg.get("receita_gnre") or "100030"),
                "referencia": guia.referencia_mmaaaa,
            },
            avisos=list(guia.avisos),
        )

    # ------------------------------------------------------------------ internos
    def _modal(self, page: Page) -> str:
        try:
            texto = page.evaluate(
                """() => {
                    const partes = [];
                    document.querySelectorAll('.modal.show .modal-body, .modal.show .modal-header')
                        .forEach(el => partes.push(el.innerText));
                    return partes.join(' | ').replace(/\\s+/g, ' ').trim().slice(0, 500);
                }"""
            )
            return texto or ""
        except Exception:
            return ""

    @staticmethod
    def _extrair_pdf(conteudo: bytes) -> tuple[bytes, str]:
        try:
            z = zipfile.ZipFile(io.BytesIO(conteudo))
        except zipfile.BadZipFile as erro:
            raise FalhaPortal("SP: o portal não devolveu o ZIP com o DARE.") from erro
        pdfs = [nome for nome in z.namelist() if nome.lower().endswith(".pdf")]
        if not pdfs:
            raise FalhaPortal("SP: o ZIP do portal não contém o PDF do DARE.")
        if len(pdfs) > 1:
            raise FalhaPortal(
                f"SP: o ZIP trouxe {len(pdfs)} DAREs; confira no portal antes de usar."
            )
        dados = z.read(pdfs[0])
        # O portal entrega o PDF com o marcador final quebrado (%%EO + NUL).
        if re.search(rb"%%EO\x00+$", dados):
            dados = re.sub(rb"%%EO\x00+$", b"%%EOF\n", dados)
        return dados, pdfs[0]

    @staticmethod
    def _numero_dare(pdf: bytes) -> str:
        try:
            from ..pdfcheck import _extrair_texto

            texto = _extrair_texto(pdf)
        except Exception:
            return ""
        achado = re.search(r"\b(\d{15})\b", texto or "")
        return achado.group(1) if achado else ""
