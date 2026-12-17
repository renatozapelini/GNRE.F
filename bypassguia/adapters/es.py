"""Adapter do DUA ICMS Transporte do Espírito Santo."""

from __future__ import annotations

import re
import time
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeout

from ..models import Guia, somente_digitos
from .base import BaseAdapter, CaptchaRequerido, DivergenciaGuia, FalhaPortal, Resultado, normalizar


class AdapterES(BaseAdapter):
    uf = "ES"
    nome = "DUA ICMS Transporte"

    def emitir(self, page: Page, guia: Guia) -> Resultado:
        cfg = self.config["ufs"]["ES"]
        if cfg.get("exige_cte", True) and guia.origem != "cte":
            raise FalhaPortal(
                "ES: envie o XML do CT-e (o lote do GNRE não traz o município de início "
                "da prestação, exigido pelo DUA)."
            )

        page.goto(cfg["url"], wait_until="domcontentloaded")
        self.esperar(page, "#codCpfCnpjPessoa")

        municipio = guia.municipio_ini_nome or guia.emitente.municipio_nome
        if not municipio:
            raise FalhaPortal("ES: município de início não identificado no XML.")
        try:
            self.selecionar_texto(page, "#codMunicipioTom", municipio, uf="ES")
        except FalhaPortal as erro:
            raise FalhaPortal(
                f"ES: município de início '{municipio}' não está na lista do DUA. {erro}"
            ) from erro

        self.preencher(page, "#codCpfCnpjPessoa", guia.emitente.documento)
        codigo_servico = (
            cfg["servico_autonomo"] if guia.emitente.cpf else cfg["servico_outros_estados"]
        )
        page.select_option("#idServico", str(codigo_servico))
        page.wait_for_timeout(900 if self.calmo else 300)

        self.preencher(page, "#datReferencia", guia.referencia_aaaa_mm)
        self.preencher(page, "#datVencimento", guia.vencimento.isoformat())
        self.preencher(page, "#vlrReceita", guia.valor_br)
        page.locator("#vlrReceita").press("Tab")
        if not page.locator("#vlrCredito").first.is_disabled():
            self.preencher(page, "#vlrCredito", "0,00")

        informacao = (cfg.get("informacao") or "CT-e {chave}").format(
            chave=guia.chave_cte or guia.numero_cte,
            numero=guia.numero_cte,
        )[:500]
        self.preencher(page, "#dscInformacao", informacao)

        self.log("ES: avançando para a conferência do DUA", "passo")
        self.clicar_texto(page, "Próximo")

        if not self._esperar_conferencia(page):
            self.diagnostico(page, "conferencia")
            raise FalhaPortal("ES: a conferência não abriu. " + self.erro_na_pagina(page))

        self._conferir_resumo(page, guia, codigo_servico)
        self.log("ES: conferência OK, gerando o DUA", "passo")

        pdf = self._gerar_e_capturar(page, guia)
        if not pdf:
            self.diagnostico(page, "geracao")
            raise FalhaPortal("ES: o DUA não foi gerado/baixado. " + self.erro_na_pagina(page))

        return Resultado(
            pdf=pdf,
            identificador=self._identificador(page),
            detalhes={
                "arquivo": "dua.pdf",
                "municipio": municipio,
                "servico": codigo_servico,
                "referencia": guia.referencia_mmaaaa,
                "informacao": informacao,
            },
            avisos=list(guia.avisos),
        )

    # ------------------------------------------------------------------ internos
    def _gerar_dua_visivel(self, page: Page) -> bool:
        try:
            return page.get_by_text("Gerar DUA", exact=False).first.is_visible(timeout=200)
        except Exception:
            return False

    def _esperar_conferencia(self, page: Page) -> bool:
        limite = time.monotonic() + 30.0
        while time.monotonic() < limite:
            if self._gerar_dua_visivel(page):
                return True
            if self.tem_captcha(page):
                if self.aguardar_captcha(
                    page,
                    lambda: self._gerar_dua_visivel(page),
                    "conferencia",
                    "o portal pediu captcha antes da conferência do DUA. "
                    "Resolva o captcha no navegador e clique em Próximo se necessário",
                ):
                    return True
                self.falhar_captcha(
                    page,
                    "conferencia",
                    "ES: o portal pediu captcha.",
                    "ES: tempo esgotado aguardando a resolução do captcha.",
                )
            if self.pagina_fechada(page):
                raise FalhaPortal("ES: o navegador foi fechado.")
            page.wait_for_timeout(400)
        return self._gerar_dua_visivel(page)

    def _conferir_resumo(self, page: Page, guia: Guia, codigo_servico: str) -> None:
        corpo = normalizar(page.inner_text("body"))
        faltas = []
        if somente_digitos(guia.emitente.documento) not in somente_digitos(corpo):
            faltas.append("CNPJ do contribuinte")
        if normalizar(guia.valor_br) not in corpo:
            faltas.append(f"valor {guia.valor_br}")
        if normalizar(guia.referencia_mmaaaa) not in corpo:
            faltas.append(f"referência {guia.referencia_mmaaaa}")
        if guia.municipio_ini_nome and normalizar(guia.municipio_ini_nome) not in corpo:
            faltas.append(f"município {guia.municipio_ini_nome}")
        if faltas:
            self.diagnostico(page, "divergencia")
            raise DivergenciaGuia(
                "ES: a conferência não confere com o XML: " + ", ".join(faltas)
            )

    def _gerar_e_capturar(self, page: Page, guia: Guia) -> bytes:
        downloads: list = []

        # Função nomeada, não downloads.append: o Playwright grava atributos
        # no handler e métodos nativos (list.append) não os aceitam.
        def guardar_download(download) -> None:
            downloads.append(download)

        page.on("download", guardar_download)
        try:
            # Depois deste clique o DUA é gerado: não repetir a tentativa.
            self.submeteu = True
            self.clicar_texto(page, "Gerar DUA")
            limite = time.monotonic() + 45.0
            while time.monotonic() < limite:
                if downloads:
                    caminho: Path | None = downloads[0].path()
                    if caminho:
                        return caminho.read_bytes()
                if self.visivel(page, "a[href*='html-dua']"):
                    break
                if self.tem_captcha(page):
                    resolvido = self.aguardar_captcha(
                        page,
                        lambda: bool(downloads) or self.visivel(page, "a[href*='html-dua']"),
                        "geracao",
                        "o portal pediu captcha na geração do DUA. "
                        "Resolva o captcha no navegador e conclua a geração",
                    )
                    if not resolvido:
                        self.falhar_captcha(
                            page,
                            "geracao",
                            "ES: o portal pediu captcha na geração do DUA.",
                            "ES: tempo esgotado aguardando a resolução do captcha na geração do DUA.",
                        )
                    if downloads:
                        caminho = downloads[0].path()
                        if caminho:
                            return caminho.read_bytes()
                    break
                if self.pagina_fechada(page):
                    raise FalhaPortal("ES: o navegador foi fechado durante a geração do DUA.")
                page.wait_for_timeout(400)
        finally:
            try:
                page.remove_listener("download", guardar_download)
            except Exception:
                pass

        if not self.visivel(page, "a[href*='html-dua']"):
            raise FalhaPortal(
                "ES: a tela de sucesso do DUA não abriu. " + self.erro_na_pagina(page)
            )

        link = page.locator("a[href*='html-dua']").first.get_attribute("href") or ""
        if not link:
            return b""
        if link.startswith("/"):
            link = "https://s1-internet.sefaz.es.gov.br" + link

        pagina = page.context.new_page()
        try:
            pagina.goto(link, wait_until="networkidle", timeout=60000)
            pagina.emulate_media(media="print")
            return pagina.pdf(
                format="A4",
                print_background=True,
                margin={"top": "6mm", "bottom": "6mm", "left": "8mm", "right": "8mm"},
            )
        except Exception as erro:
            self.log(f"ES: falha ao renderizar o DUA: {erro}", "aviso")
            return b""
        finally:
            pagina.close()

    def _identificador(self, page: Page) -> str:
        texto = page.inner_text("body")
        achado = re.search(r"DUA\s*N[ºo°]?\s*(\d{6,})", texto, re.IGNORECASE)
        if achado:
            return achado.group(1)
        digitos = somente_digitos(texto)
        return digitos[-10:] if len(digitos) > 44 else ""
