"""Robô do site nacional do GNRE (https://www.gnre.pe.gov.br:444) para qualquer UF.

Fluxo sem login: UF favorecida -> identificação do contribuinte emitente ->
receita 100030 -> documento de origem -> validar (reCAPTCHA) -> emitir ->
baixar PDF. Se o reCAPTCHA aparecer com o navegador oculto, o adapter avisa
``CaptchaRequerido`` e o runner reabre o navegador visível para o usuário
resolver.

Cada UF pode ter particularidades (receita, tipo de documento, campos
adicionais). O padrão nacional fica em ``portal_gnre`` na configuração; um
bloco ``ufs.<UF>`` sobrepõe o que for necessário, UF a UF.
"""

from __future__ import annotations

import os
import re
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urljoin

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from ..models import Guia, somente_digitos
from ..pdfcheck import _extrair_texto
from .base import BaseAdapter, CaptchaRequerido, FalhaPortal, LoteConcluido, Resultado

URL_PADRAO = "https://www.gnre.pe.gov.br:444/gnre/v/guia/index"


def url_pdf_do_site(bruto: str) -> str:
    """URL do PDF a partir do que o portal põe no iframe/embed.

    O modal "Portal GNRE" aponta para ``emitir/<arquivo>.pdf#navpanes=0...``:
    o fragmento depois do ``#`` não faz parte do arquivo e derrubava o filtro
    antigo (que só aceitava ``.pdf`` no fim). Também aceita ``/emitir/`` e
    ``/baixar/`` sem extensão visível.
    """
    if not bruto:
        return ""
    texto = str(bruto).strip()
    if not texto:
        return ""
    if texto.lower().startswith(("data:", "blob:", "javascript:", "about:", "mailto:")):
        return ""
    texto = texto.split("#")[0].strip()
    baixo = texto.lower()
    if (
        baixo.endswith(".pdf")
        or ".pdf?" in baixo
        or "/emitir/" in baixo
        or "/baixar/" in baixo
    ):
        return texto
    return ""


class AdapterPortalGNRE(BaseAdapter):
    nome = "Portal GNRE (site nacional)"
    _CAMPOS_SEM_MASCARA = (
        "#razaoSocialEmitente",
        "#enderecoEmitente",
        "#campoAdicional00",
        "#campoAdicional01",
    )

    # Tipos de documento de origem que pedem a chave do DFe (44 dígitos):
    # CT-e (23/24) e NF-e (22 no WS, 23/24 "CHAVE DO DFe" no site).
    _TIPOS_CHAVE = ("22", "23", "24")

    def __init__(self, config: dict, log=None, uf: str = "RS"):
        super().__init__(config, log)
        self.uf = (uf or "RS").strip().upper()
        # Tipo escolhido pelas regras da UF para o lote; o site só é um
        # transporte alternativo, então a guia do site deve usar o mesmo tipo.
        self.tipo_doc_origem_override: str = ""
        # Detalhamento da Receita da regra da UF (ex.: RJ 000086); o site
        # nacional exige o mesmo código do lote do WS em "Complementos".
        self.detalhamento_override: str = ""
        self._tipo_doc_lote: str = ""

    # ------------------------------------------------------------------ helpers
    def _opcao(self, chave: str, padrao=None):
        """Preferência: bloco da UF em ``ufs``; senão ``portal_gnre``."""
        valor = self.config.get("ufs", {}).get(self.uf, {}).get(chave)
        if valor in (None, ""):
            valor = self.config.get("portal_gnre", {}).get(chave)
        return padrao if valor in (None, "") else valor

    def _ok(self, page) -> None:
        # O aviso pode aparecer alguns instantes depois do clique.
        for _ in range(3):
            try:
                botao = page.locator(".ui-dialog button:has-text('Ok')")
                if botao.count() and botao.first.is_visible():
                    texto = " ".join(
                        page.locator(".ui-dialog").first.inner_text().split()
                    )
                    self.log(f"{self.uf}: portal avisou: {texto}", "aviso")
                    botao.first.click()
                    page.wait_for_timeout(150)
                    return
            except Exception:
                pass
            page.wait_for_timeout(250)

    def _erro_dialogo(self, page) -> str:
        try:
            for dialogo in page.locator(".ui-dialog").all():
                if not dialogo.is_visible():
                    continue
                texto = " ".join(dialogo.inner_text().split())
                if (
                    texto
                    and "Validando" not in texto
                    and "Carregando" not in texto
                    and "pix" not in texto.lower()
                ):
                    return texto
        except Exception:
            pass
        return ""

    def _dialogo_pix(self, page) -> str:
        """Modal de pagamento PIX: aparece quando a guia foi emitida.

        O portal mostra "Pagar / Copiar código PIX / Fechar" ao gerar a guia
        (MG, 2026-12-10); tratar esse modal como recusa abortava a emissão
        depois de a guia já existir no site.
        """
        try:
            for dialogo in page.locator(".ui-dialog").all():
                if not dialogo.is_visible():
                    continue
                texto = " ".join(dialogo.inner_text().split())
                if "pix" in texto.lower():
                    return texto
        except Exception:
            pass
        return ""

    def _fechar_pix(self, page) -> None:
        if not self._dialogo_pix(page):
            return
        try:
            botao = page.locator(".ui-dialog button:has-text('Fechar')").first
            if botao.count() and botao.is_visible():
                botao.click(timeout=5000)
                page.wait_for_timeout(400)
                return
        except PlaywrightError:
            pass
        try:
            page.evaluate(
                "() => { document.querySelectorAll('.ui-dialog').forEach((d) => {"
                " if (d.innerText.toLowerCase().includes('pix')) {"
                " const b = d.querySelector('button'); if (b) b.click(); } }); }"
            )
        except PlaywrightError:
            pass
        page.wait_for_timeout(400)

    def _clicar(self, page, seletor: str) -> None:
        try:
            page.click(seletor, timeout=5000)
        except PlaywrightTimeout:
            page.evaluate(
                "() => document.querySelectorAll('.ui-widget-overlay')"
                ".forEach((e) => e.remove())"
            )
            page.click(seletor, force=True)

    def _habilitado(self, page, seletor: str, timeout_ms: int = 15000) -> bool:
        try:
            page.wait_for_function(
                "s => { const e = document.querySelector(s);"
                " return !!e && !e.disabled; }",
                arg=seletor,
                timeout=timeout_ms,
            )
            return True
        except PlaywrightTimeout:
            return False

    def _garantir_marcado(self, page, seletor: str, rotulo: str) -> None:
        """Marca o rádio e confere; clique coberto por cortina vai por JS."""
        try:
            if page.locator(seletor).first.is_checked():
                return
        except PlaywrightError:
            pass
        self._clicar(page, seletor)
        try:
            if page.locator(seletor).first.is_checked():
                return
        except PlaywrightError:
            pass
        page.evaluate(
            "s => { const e = document.querySelector(s);"
            " if (e) { e.click();"
            " e.dispatchEvent(new Event('change', { bubbles: true })); } }",
            seletor,
        )
        try:
            if not page.locator(seletor).first.is_checked():
                raise FalhaPortal(
                    f"{self.uf}: o site não aceitou a opção {rotulo}; "
                    "a guia não foi enviada."
                )
        except PlaywrightError:
            pass

    def _digitar(
        self, page, seletor: str, texto: str, atraso: int = 3
    ) -> None:
        self._conferir_cancelamento()
        campo = page.locator(seletor).first
        try:
            campo.click(timeout=5000)
        except PlaywrightTimeout:
            # Overlay do jQuery UI sobra entre tentativas e bloqueia o clique;
            # é só uma camada visual, então some com ela e tenta de novo.
            page.evaluate(
                "() => document.querySelectorAll('.ui-widget-overlay')"
                ".forEach((e) => e.remove())"
            )
            campo.click(force=True)
        texto = str(texto)
        if self.calmo:
            atraso = max(atraso, 30)
        if seletor in self._CAMPOS_SEM_MASCARA or seletor.startswith("#campoAdicional"):
            # Texto livre: preenchimento direto, sem simular tecla por tecla.
            campo.fill(texto)
        else:
            # Campos com máscara dependem dos eventos de tecla.
            campo.fill("")
            campo.press_sequentially(texto, delay=atraso)
        campo.press("Tab")
        if self.calmo:
            page.wait_for_timeout(400)

    def _digitar_conferindo_digitos(
        self, page, seletor: str, texto: str, rotulo: str
    ) -> None:
        """Digita em campo com máscara e confere os dígitos gravados.

        A digitação tecla a tecla já perdeu caracteres em campo longo; se o
        que ficou no portal não bater com o valor, a guia não é enviada.
        """
        esperado = somente_digitos(str(texto))
        campo = page.locator(seletor).first
        for atraso in (3, 25, 60):
            self._digitar(page, seletor, texto, atraso=atraso)
            if somente_digitos(campo.input_value()) == esperado:
                return
        # A máscara às vezes embaralha a digitação por tecla (CNPJ já chegou
        # como 31.288.000/1220-31): grava o valor de uma vez e confere.
        # No CNPJ/CPF o portal valida o texto com máscara, então grava
        # formatado; nos demais campos o próprio texto já serve.
        formatado = str(texto)
        if seletor == "#documentoEmitente":
            if len(esperado) == 14:
                formatado = (
                    f"{esperado[:2]}.{esperado[2:5]}.{esperado[5:8]}/"
                    f"{esperado[8:12]}-{esperado[12:]}"
                )
            elif len(esperado) == 11:
                formatado = f"{esperado[:3]}.{esperado[3:6]}.{esperado[6:9]}-{esperado[9:]}"
        for estrategia in ("fill", "js"):
            try:
                if estrategia == "fill":
                    campo.fill(formatado)
                    campo.press("Tab")
                else:
                    page.evaluate(
                        """([seletor, texto]) => {
                            const el = document.querySelector(seletor);
                            const setter = Object.getOwnPropertyDescriptor(
                                HTMLInputElement.prototype, 'value').set;
                            setter.call(el, texto);
                            el.dispatchEvent(new Event('input', { bubbles: true }));
                            el.dispatchEvent(new Event('change', { bubbles: true }));
                            el.blur();
                        }""",
                        [seletor, formatado],
                    )
            except Exception:
                continue
            if somente_digitos(campo.input_value()) == esperado:
                return
        atual = campo.input_value().strip()
        raise FalhaPortal(
            f"{self.uf}: a {rotulo} não ficou correta no portal "
            f"(esperado '{texto}', ficou '{atual}'). Guia não enviada."
        )

    def _digitar_data(self, page, seletor: str, valor: date) -> None:
        self._conferir_cancelamento()
        # Máscara dd/mm/aaaa: relê o campo e repete com pausas maiores se a
        # digitação rápida embaralhar dígitos (ex.: 07/12/0226 no MG).
        esperado = valor.strftime("%d/%m/%Y")
        texto = valor.strftime("%d%m%Y")
        campo = page.locator(seletor).first
        for atraso in (6, 25, 60):
            campo.click()
            campo.fill("")
            campo.press_sequentially(texto, delay=atraso)
            campo.press("Tab")
            if campo.input_value().strip() == esperado:
                return
        page.evaluate(
            """([seletor, texto]) => {
                const el = document.querySelector(seletor);
                const setter = Object.getOwnPropertyDescriptor(
                    HTMLInputElement.prototype, 'value').set;
                setter.call(el, texto);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                el.blur();
            }""",
            [seletor, esperado],
        )
        atual = campo.input_value().strip()
        if atual != esperado:
            raise FalhaPortal(
                f"{self.uf}: a data não ficou correta no portal "
                f"(esperado {esperado}, ficou '{atual}'). Guia não enviada."
            )

    def _digitar_conferindo(
        self, page, seletor: str, texto: str, rotulo: str
    ) -> None:
        """Digita e confere o valor; nunca segue com campo incompleto.

        A digitação tecla a tecla já perdeu caracteres em campo longo (chave
        do CT-e chegou com 43 dígitos no RS), então o valor digitado é
        relido e o envio é bloqueado se não bater.
        """
        esperado = str(texto)
        campo = page.locator(seletor).first
        for _ in range(3):
            self._digitar(page, seletor, esperado)
            if campo.input_value().strip() == esperado:
                return
        page.evaluate(
            """([seletor, texto]) => {
                const el = document.querySelector(seletor);
                const setter = Object.getOwnPropertyDescriptor(
                    HTMLInputElement.prototype, 'value').set;
                setter.call(el, texto);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                el.blur();
            }""",
            [seletor, esperado],
        )
        atual = campo.input_value().strip()
        if atual != esperado:
            raise FalhaPortal(
                f"{self.uf}: a {rotulo} não ficou completa no portal "
                f"(esperado '{esperado}', ficou '{atual}'). Guia não enviada."
            )

    def _digitar_se_existe(self, page, seletor: str, texto: str) -> bool:
        """Preenche só quando o campo existe e está visível na UF."""
        try:
            campo = page.locator(seletor).first
            if campo.count() and campo.is_visible():
                self._digitar(page, seletor, texto)
                return True
        except Exception:
            pass
        return False

    def _municipio(self, page, nome: str) -> None:
        try:
            page.wait_for_function(
                "() => { const s = document.querySelector('#municipioEmitente');"
                " return s && s.options.length > 1; }",
                timeout=15000,
            )
        except PlaywrightTimeout as erro:
            raise FalhaPortal(
                f"{self.uf}: o portal não carregou os municípios do emitente."
            ) from erro
        alvo = self._normalizar(nome)
        valor = page.evaluate(
            """(alvo) => {
                const s = document.querySelector('#municipioEmitente');
                const n = (t) => t.normalize('NFKD').replace(/[\\u0300-\\u036f]/g, '')
                    .toUpperCase().replace(/\\s+/g, ' ').trim();
                const o = Array.from(s.options).find((e) => n(e.textContent) === alvo);
                return o ? o.value : null;
            }""",
            alvo,
        )
        if not valor:
            raise FalhaPortal(
                f"{self.uf}: município '{nome}' do emitente não encontrado no site."
            )
        page.select_option("#municipioEmitente", valor)

    @staticmethod
    def _normalizar(texto: str) -> str:
        limpo = unicodedata.normalize("NFKD", texto or "")
        return (
            "".join(c for c in limpo if not unicodedata.combining(c))
            .upper()
            .replace("\n", " ")
            .strip()
        )

    def _data_override(self, valor) -> date | None:
        if isinstance(valor, date) and not isinstance(valor, datetime):
            return valor
        if isinstance(valor, datetime):
            return valor.date()
        if isinstance(valor, str) and valor:
            try:
                return date.fromisoformat(valor[:10])
            except ValueError:
                return None
        return None

    @staticmethod
    def _token_captcha(page) -> str:
        """Token preenchido pelo reCAPTCHA assim que o desafio é concluído."""
        try:
            return (
                page.evaluate(
                    """() => {
                        const campos = document.querySelectorAll(
                            'textarea[name="g-recaptcha-response"], ' +
                            'textarea#g-recaptcha-response'
                        );
                        for (const e of campos) {
                            if (e.value && e.value.length > 20) return e.value;
                        }
                        return '';
                    }"""
                )
                or ""
            )
        except Exception:
            return ""

    # ------------------------------------------------------------------- passos
    def _preencher(self, page, guia: Guia) -> float:
        self._conferir_cancelamento()
        inicio = time.monotonic()
        detalhar = bool(os.environ.get("GNRE_ROBO_TEMPOS"))
        marcas: list[tuple[str, float]] = [("inicio", inicio)]

        def marco(rotulo: str) -> None:
            self._conferir_cancelamento()
            if detalhar:
                marcas.append((rotulo, time.monotonic()))

        url = self._opcao("url", URL_PADRAO)
        try:
            resposta_site = page.goto(
                url, wait_until="domcontentloaded", timeout=90000
            )
        except PlaywrightError as erro:
            raise FalhaPortal(
                "O site do GNRE está fora do ar (sem resposta do "
                f"{url}): {erro}. Tente de novo em alguns minutos."
            ) from erro
        if resposta_site is not None and resposta_site.status >= 500:
            raise FalhaPortal(
                "O site do GNRE está fora do ar "
                f"(HTTP {resposta_site.status}). Tente de novo em alguns minutos."
            )
        self.esperar(page, "#ufFavorecida", timeout=30000)
        try:
            page.evaluate(
                "() => document.querySelectorAll('.ui-widget-overlay')"
                ".forEach((e) => e.remove())"
            )
        except Exception:
            pass
        page.select_option("#ufFavorecida", guia.uf)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=30000)
        except PlaywrightTimeout:
            pass
        self.esperar(page, "#fsTipoGnre", timeout=30000)
        marco("portal")
        self._clicar(page, "#optGnreSimples")
        self._ok(page)
        marco("tipo")

        emitente = guia.emitente
        if emitente.ie and emitente.uf == guia.uf:
            self._clicar(page, "#optInscrito")
            self._ok(page)
            self._garantir_marcado(page, "#optInscrito", "inscrito")
            if not self._habilitado(page, "#inscricaoEstadualEmitente"):
                self.diagnostico(page, "ie_desabilitada")
                raise FalhaPortal(
                    f"{self.uf}: o site não liberou a inscrição estadual do "
                    "emitente; nada foi preenchido nem validado."
                )
            self._digitar_conferindo_digitos(
                page, "#inscricaoEstadualEmitente", emitente.ie,
                "inscrição estadual do emitente",
            )
        else:
            self._clicar(page, "#optNaoInscrito")
            self._ok(page)
            self._garantir_marcado(page, "#optNaoInscrito", "não inscrito")
            tipo = "#tipoCNPJ" if emitente.cnpj else "#tipoCPF"
            self._clicar(page, tipo)
            self._ok(page)
            if not self._habilitado(page, "#documentoEmitente"):
                page.evaluate(
                    "s => { const e = document.querySelector(s);"
                    " if (e) { e.click();"
                    " e.dispatchEvent(new Event('change', { bubbles: true })); } }",
                    tipo,
                )
                if not self._habilitado(page, "#documentoEmitente", 10000):
                    self.diagnostico(page, "emitente_desabilitado")
                    raise FalhaPortal(
                        f"{self.uf}: o site não liberou o documento do "
                        "emitente; nada foi preenchido nem validado."
                    )
            self._digitar_conferindo_digitos(
                page, "#documentoEmitente", emitente.documento,
                "documento do emitente",
            )
            self._digitar(page, "#razaoSocialEmitente", emitente.nome)
            endereco = (emitente.endereco_completo or emitente.endereco)[:60]
            self._digitar(page, "#enderecoEmitente", endereco)
            if emitente.uf:
                page.select_option("#ufEmitente", emitente.uf)
            self._municipio(
                page, emitente.municipio_nome or guia.municipio_ini_nome
            )
            if emitente.cep:
                self._digitar(page, "#cepEmitente", emitente.cep)
        marco("emitente")

        if guia.origem == "lote" and guia.receita:
            receita = guia.receita
        else:
            receita = str(self._opcao("receita", guia.receita or "100030"))
        page.select_option("#receita", receita)
        self.esperar(page, "#tipoDocOrigem", timeout=25000)
        self._ok(page)
        marco("receita")
        if guia.origem == "lote":
            self._tipo_doc_lote = str(getattr(guia, "tipo_doc_origem", "") or "")
        tipo_doc = self._escolher_tipo_documento(page)
        page.select_option("#tipoDocOrigem", tipo_doc)
        self.log(f"{self.uf}: documento de origem tipo {tipo_doc}.", "passo")
        if tipo_doc in self._TIPOS_CHAVE:
            documento = somente_digitos(guia.chave_cte)
        else:
            alternativa = "" if guia.origem == "lote" else (
                guia.chave_cte.lstrip("0") if guia.chave_cte else ""
            )
            documento = guia.numero_cte or alternativa
        if not documento:
            raise FalhaPortal(
                f"{self.uf}: documento de origem sem número nem chave."
            )
        self._digitar_conferindo_digitos(
            page, "#numeroDocumentoOrigem", documento, "número do documento de origem"
        )
        marco("documento")

        vencimento = (
            self._data_override(getattr(self, "vencimento_override", None))
            or guia.vencimento
            or date.today()
        )
        self._digitar_data(page, "#dataVencimento", vencimento)
        self._digitar_conferindo_digitos(
            page, "#valor", guia.valor_br, "valor da guia"
        )
        if guia.origem == "lote":
            self._preencher_campos_adicionais(page, guia)
        elif len(somente_digitos(guia.chave_cte)) == 44:
            campo_chave = page.locator("#campoAdicional00").first
            if campo_chave.count() and campo_chave.is_visible():
                self._digitar_conferindo(
                    page, "#campoAdicional00", guia.chave_cte, "chave do CT-e"
                )
            self._digitar_se_existe(
                page, "#campoAdicional01", f"CT-e {guia.chave_cte}"
            )
        self._preencher_complementos(page, guia)
        pagamento = (
            self._data_override(getattr(self, "pagamento_override", None))
            or date.today()
        )
        self._digitar_data(page, "#dataPagamento", pagamento)
        if len(guia.valor_br) > 12:
            raise FalhaPortal(f"{self.uf}: valor inválido para o site.")
        marco("valores")
        if detalhar and len(marcas) > 1:
            partes = [
                f"{marcas[i][0]} {marcas[i][1] - marcas[i - 1][1]:.1f}s"
                for i in range(1, len(marcas))
            ]
            self.log(
                f"{self.uf}: tempos do preenchimento: " + " | ".join(partes),
                "passo",
            )
        return time.monotonic() - inicio

    def _preencher_campos_adicionais(self, page, guia: Guia) -> None:
        """Campos adicionais do lote do WS, na ordem em que o XML os traz."""
        for indice, (codigo, valor) in enumerate(guia.campos_adicionais[:8]):
            seletor = f"#campoAdicional{indice:02d}"
            texto = str(valor or "")
            if not texto:
                continue
            try:
                campo = page.locator(seletor).first
                if not campo.count() or not campo.is_visible():
                    continue
            except Exception:
                continue
            if re.fullmatch(r"[\d./\- ]+", texto) and len(somente_digitos(texto)) >= 6:
                self._digitar_conferindo_digitos(
                    page, seletor, texto, f"campo adicional {codigo}"
                )
            else:
                self._digitar(page, seletor, texto)
                try:
                    ficou = campo.input_value().strip()
                except PlaywrightError:
                    ficou = texto
                if ficou != texto:
                    self.log(
                        f"{self.uf}: campo adicional {codigo} aceitou "
                        f"'{ficou}' (de '{texto[:40]}...').",
                        "aviso",
                    )

    def _preencher_complementos(self, page, guia) -> None:
        """Complementos e Referências da Receita (RJ exige; 2026-12-14).

        O portal recusa a guia com "informações obrigatórias e inválidas:
        Detalhamento da Receita, Mês/Ano de referência" quando os selects
        aparecem vazios. Usa o mesmo detalhamento do lote do WS e a
        referência do CT-e (mês/ano de emissão), como no XML do lote.
        """
        if guia.origem == "lote":
            detalhamento = str(
                getattr(self, "detalhamento_override", "")
                or guia.detalhamento
                or ""
            ).strip()
        else:
            detalhamento = str(
                getattr(self, "detalhamento_override", "")
                or self._opcao("detalhamento", "")
            ).strip()
        if detalhamento:
            try:
                if page.locator("#detalheReceita").count() and page.locator(
                    "#detalheReceita"
                ).first.is_visible():
                    opcoes = [
                        str(v)
                        for v in page.eval_on_selector(
                            "#detalheReceita",
                            "el => Array.from(el.options).map(o => o.value)",
                        )
                    ]
                    atual = str(
                        page.eval_on_selector("#detalheReceita", "el => el.value")
                    )
                    if detalhamento in opcoes:
                        if atual != detalhamento:
                            page.select_option("#detalheReceita", detalhamento)
                            page.wait_for_timeout(150)
                            self.log(
                                f"{self.uf}: detalhamento da receita "
                                f"{detalhamento}.",
                                "passo",
                            )
                    elif atual in ("", "0"):
                        self.log(
                            f"{self.uf}: o site pede detalhamento da receita e "
                            f"não oferece o código {detalhamento} da UF "
                            f"(opções: {', '.join(o for o in opcoes if o != '0')}).",
                            "aviso",
                        )
            except PlaywrightError:
                pass
        mes = int(getattr(guia, "referencia_mes", 0) or 0)
        ano = int(getattr(guia, "referencia_ano", 0) or 0)
        if not mes or not ano:
            hoje = date.today()
            mes = mes or hoje.month
            ano = ano or hoje.year
        for campo, valor in (
            ("#mesReferencia", f"{mes:02d}"),
            ("#anoReferencia", f"{ano:04d}"),
        ):
            try:
                if not page.locator(campo).count() or not page.locator(
                    campo
                ).first.is_visible():
                    continue
                opcoes = [
                    str(v)
                    for v in page.eval_on_selector(
                        campo, "el => Array.from(el.options).map(o => o.value)"
                    )
                ]
                atual = str(page.eval_on_selector(campo, "el => el.value"))
                if atual not in ("", "0"):
                    continue
                if valor not in opcoes:
                    self.log(
                        f"{self.uf}: o site não oferece {campo[1:]} {valor} "
                        f"(opções: {', '.join(o for o in opcoes if o != '0')}).",
                        "aviso",
                    )
                    continue
                page.select_option(campo, valor)
                page.wait_for_timeout(150)
                self.log(f"{self.uf}: {campo[1:]} = {valor}.", "passo")
            except PlaywrightError:
                pass

    def _opcoes_tipo_documento(self, page) -> list[str]:
        try:
            valores = page.eval_on_selector(
                "#tipoDocOrigem",
                "el => Array.from(el.options).map(o => o.value)",
            )
        except Exception:
            return []
        return [str(v) for v in valores if v and str(v) != "0"]

    def _escolher_tipo_documento(self, page) -> str:
        """Tipo de documento da regra da UF, desde que o site o ofereça.

        A lista do portal varia por UF/receita: RJ aceita só 10/21/24 na
        receita 100030 e o RS oferece o 07. Escolher o 07 fixo derrubava o
        robô no RJ (CT-e 4476). Se a regra do WS não estiver na lista, vale a
        primeira opção compatível com CT-e, sempre com aviso no log.
        """
        try:
            page.wait_for_function(
                "() => { const s = document.querySelector('#tipoDocOrigem');"
                " return !!s && Array.from(s.options).some("
                "o => o.value && o.value !== '0'); }",
                timeout=15000,
            )
        except PlaywrightTimeout:
            page.wait_for_timeout(500)
        disponiveis = self._opcoes_tipo_documento(page)
        preferido = str(
            self.tipo_doc_origem_override
            or getattr(self, "_tipo_doc_lote", "")
            or self._opcao("tipo_doc_origem", "")
            or ""
        ).strip()
        candidatos: list[str] = []
        if preferido:
            candidatos.append(preferido)
            if preferido in self._TIPOS_CHAVE:
                candidatos.extend(t for t in self._TIPOS_CHAVE if t != preferido)
        candidatos.extend(["07", "21", "24", "23", "10", "22"])
        for tipo in candidatos:
            if tipo not in disponiveis:
                continue
            if (
                preferido
                and tipo != preferido
                and not (
                    preferido in self._TIPOS_CHAVE and tipo in self._TIPOS_CHAVE
                )
            ):
                self.log(
                    f"{self.uf}: o site não oferece o documento tipo {preferido}; "
                    f"usando o tipo {tipo} (opções: {', '.join(disponiveis)}).",
                    "aviso",
                )
            return tipo
        raise FalhaPortal(
            f"{self.uf}: o site não oferece tipo de documento de origem "
            f"compatível (opções: {', '.join(disponiveis) or 'nenhuma'}); "
            "nada foi preenchido nem validado."
        )

    def _aguardar(self, page, segundos: float) -> str:
        """Espera a validação; devolve ok, captcha, erro:<texto> ou tempo."""
        limite = time.monotonic() + segundos
        while time.monotonic() < limite:
            if self.ativo(page, "#baixar"):
                return "ok"
            if self._dialogo_pix(page):
                return "pix"
            erro = self._erro_dialogo(page)
            if erro:
                return "erro:" + erro
            if self.tem_captcha(page):
                return "captcha"
            page.wait_for_timeout(250)
        return "tempo"

    def _diagnosticar_erro(self, page) -> None:
        """Salva o diálogo e, depois de fechá-lo, o estado dos campos."""
        self.diagnostico(page, "validacao")
        self._ok(page)
        page.wait_for_timeout(500)
        self.diagnostico(page, "validacao_campos")

    def _cancelar_pedido(self) -> bool:
        """Leitura crua do sinal de parada: a guia do lote já foi entregue."""
        cancelar = self.config.get("cancelar_emissao")
        try:
            return bool(cancelar()) if callable(cancelar) else False
        except Exception:
            return False

    def _conferir_cancelamento(self) -> None:
        """Interrompe o preenchimento assim que a guia do lote é entregue.

        Depois de ``submeteu`` o site pode já estar emitindo: abandonar aí
        deixaria uma guia emitida sem PDF (duplicidade), então não cancela.
        """
        if getattr(self, "submeteu", False):
            return
        if self._cancelar_pedido():
            raise LoteConcluido(
                f"{self.uf}: guia do lote já entregue; preenchimento do site "
                "interrompido, nada foi enviado."
            )

    def _aguardar_portao(self, page) -> bool:
        """Espera o lote do WS antes de validar no site.

        O robô começa junto com o clique e preenche o formulário em paralelo;
        a validação (que emite a guia) só acontece quando o lote trava
        (402/403/404) ou não concluiu 45 s depois do clique. Se o lote
        concluir antes, o robô fecha o navegador sem emitir — nunca há guia
        em duplicidade.
        """
        liberar = self.config.get("liberar_emissao")
        if not callable(liberar):
            return True
        limite = time.monotonic() + 300
        while time.monotonic() < limite:
            if self.pagina_fechada(page):
                raise FalhaPortal(
                    f"{self.uf}: o navegador foi fechado enquanto o robô "
                    "aguardava o lote."
                )
            decisao = liberar()
            if decisao is True:
                return True
            if decisao is False:
                return False
            self._conferir_cancelamento()
            if "/guia/resultado" in (getattr(page, "url", "") or ""):
                # O usuário clicou Emitir na janela do robô: a guia do site já
                # saiu; o chamador só baixa o PDF, sem validar de novo.
                return True
            page.wait_for_timeout(500)
        if self._cancelar_pedido():
            return False
        return "/guia/resultado" in (getattr(page, "url", "") or "")

    def _clicar_validar(self, page) -> None:
        """Clica Validar mesmo com cortina/overlay sobre o botão.

        A cortina do captcha e overlays do portal interceptam o clique do
        mouse (o Playwright passa 20 s tentando e desiste, mesmo quando o
        portal navega). Nesse caso o clique vai por JavaScript, que ignora
        a camada de cima; navegar para o resultado conta como sucesso.
        """
        try:
            self.clicar(page, "#validar")
            return
        except PlaywrightTimeout:
            if "/guia/resultado" in page.url:
                return
        try:
            page.evaluate(
                "() => { const el = document.querySelector('#validar');"
                " if (el) el.click(); }"
            )
        except PlaywrightError:
            pass

    def _resultado_vazio(self, page) -> str:
        if "/guia/resultado" in page.url and not self.ativo(page, "#baixar"):
            self.diagnostico(page, "validacao_lenta")
            return (
                f"{self.uf}: o portal abriu a página de resultado, mas não "
                "gerou a guia (Baixar PDF desabilitado); não reenviei."
            )
        return ""

    def _validar(self, page) -> None:
        # Depois daqui o portal emite a guia: uma nova tentativa duplicaria.
        self.submeteu = True
        self._clicar_validar(page)
        estado = self._aguardar(page, 40)
        if estado == "tempo":
            vazio = self._resultado_vazio(page)
            if vazio:
                raise FalhaPortal(vazio)
            # Portal lento: mais uma janela antes de concluir que travou.
            estado = self._aguardar(page, 60)
        if estado == "ok":
            return
        if estado == "pix":
            # Guia emitida: o portal abriu o PIX. Fecha o modal e segue para
            # o PDF; antes isso era lido como recusa e a guia ficava sem PDF.
            self._fechar_pix(page)
            return
        if estado.startswith("erro:"):
            self._diagnosticar_erro(page)
            raise FalhaPortal(f"{self.uf}: o site recusou a guia — {estado[5:]}")
        if estado == "tempo":
            vazio = self._resultado_vazio(page)
            if vazio:
                raise FalhaPortal(vazio)
            # Sem captcha e sem confirmação: não reenviar (evita guia dupla).
            self.diagnostico(page, "validacao_lenta")
            raise FalhaPortal(
                f"{self.uf}: o site não respondeu à validação (nem confirmação "
                "nem captcha); tente de novo em instantes."
            )
        if not self.modo_visivel:
            raise CaptchaRequerido(
                f"{self.uf}: o site pediu reCAPTCHA; exibindo somente o desafio "
                "para você resolver."
            )

        controle = {"clicou": False}

        def concluido() -> bool:
            if self.ativo(page, "#baixar"):
                return True
            if "/guia/resultado" in page.url:
                # O portal já saiu do formulário (validou): o que veio no
                # resultado é decidido pelo _validar, não pela espera do captcha.
                return True
            if self._dialogo_pix(page):
                return True
            erro = self._erro_dialogo(page)
            if erro:
                return True
            # O checkbox resolvido continua visível, então "captcha na tela"
            # não serve: o sinal de conclusão é o token do reCAPTCHA. Token
            # vazio = ainda pendente; com token, valida na hora (o token
            # expira em ~2 min e o portal recusaria a validação).
            if not self._token_captcha(page):
                controle["clicou"] = False
                return False
            if not controle["clicou"]:
                controle["clicou"] = True
                try:
                    if self.config.get("captcha_somente"):
                        # A cortina cobre o botão; o token já está na página,
                        # então o clique por JavaScript é suficiente e direto.
                        page.evaluate(
                            "() => { const el = document.querySelector('#validar');"
                            " if (el) el.click(); }"
                        )
                    else:
                        self._clicar_validar(page)
                except Exception:
                    controle["clicou"] = False
            return False

        def abortar() -> bool:
            # Só dispensa o desafio se ele ainda está na tela (nada foi
            # emitido) e o robô não fez o clique pós-token.
            return (
                not controle["clicou"]
                and self.tem_captcha(page)
                and self._cancelar_pedido()
            )

        resolvido = self.aguardar_captcha(
            page,
            concluido=concluido,
            etapa="validar",
            mensagem_usuario=(
                "resolva o reCAPTCHA no navegador ('não sou um robô') "
                "para validar a guia"
            ),
            abortar=abortar,
        )
        if not resolvido:
            if abortar():
                raise LoteConcluido(
                    f"{self.uf}: guia do lote já entregue; captcha dispensado, "
                    "nada foi enviado pelo site."
                )
            self.falhar_captcha(
                page, "validar", f"{self.uf}: o reCAPTCHA não foi resolvido a tempo."
            )
        if self._dialogo_pix(page):
            self._fechar_pix(page)
        erro = self._erro_dialogo(page)
        if erro:
            self._diagnosticar_erro(page)
            raise FalhaPortal(f"{self.uf}: o site recusou a guia — {erro}")
        limite = time.monotonic() + 60
        while time.monotonic() < limite:
            if self.ativo(page, "#baixar"):
                return
            if self.pagina_fechada(page):
                raise FalhaPortal(
                    f"{self.uf}: o navegador foi fechado antes de liberar o PDF."
                )
            page.wait_for_timeout(500)
        vazio = self._resultado_vazio(page)
        if vazio:
            raise FalhaPortal(vazio)
        raise FalhaPortal(
            f"{self.uf}: o site não liberou o PDF (Baixar PDF não habilitou)."
        )

    def _baixar(self, page) -> bytes:
        # O modal de PIX cobre a página depois de a guia ser emitida.
        self._fechar_pix(page)
        # Caminho antigo: alguns fluxos baixam o arquivo direto pelo botão.
        try:
            with page.expect_download(timeout=15000) as baixado:
                self.clicar(page, "#baixar")
            return Path(baixado.value.path()).read_bytes()
        except (PlaywrightTimeout, PlaywrightError):
            pass
        # No portal atual o botão abre um modal com o PDF num iframe
        # (src "emitir/<arquivo>.pdf#navpanes=0..."); o endereço pode levar
        # alguns segundos, e o Firefox não consegue exibir o PDF ali
        # ("Este PDF não pode ser exibido aqui / Abrir PDF"), então o robô
        # pega a URL e busca o arquivo direto pela sessão do navegador.
        candidatos: list[str] = []
        limite = time.monotonic() + 30
        while time.monotonic() < limite and not candidatos:
            brutos = page.evaluate(
                """() => {
                    const urls = [];
                    const juntar = (s) => { if (s) urls.push(String(s)); };
                    const varrer = (raiz) => {
                        raiz.querySelectorAll(
                            'iframe, embed, object, a[href]'
                        ).forEach((e) => {
                            if (!e.getAttribute) return;
                            juntar(e.src);
                            juntar(e.getAttribute('src'));
                            juntar(e.data);
                            juntar(e.getAttribute('data'));
                            juntar(e.href);
                            juntar(e.getAttribute('href'));
                        });
                        raiz.querySelectorAll('*').forEach((e) => {
                            if (e.shadowRoot) varrer(e.shadowRoot);
                        });
                    };
                    varrer(document);
                    return urls;
                }"""
            ) or []
            for bruto in brutos:
                url = url_pdf_do_site(bruto)
                if url and url not in candidatos:
                    candidatos.append(url)
            if not candidatos:
                page.wait_for_timeout(500)
        if not candidatos:
            href = page.evaluate(
                """() => {
                    const b = document.querySelector('#baixar');
                    return b ? (b.href || b.getAttribute('onclick') || '') : '';
                }"""
            )
            achado = re.search(r"((?:baixar|emitir)/[^\\s'\"()]+)", href or "")
            if achado:
                candidatos.append(urljoin(page.url, achado.group(1)))
        if not candidatos:
            self.diagnostico(page, "download_pdf")
            raise FalhaPortal(
                f"{self.uf}: a guia validou, mas o site não abriu o PDF."
            )
        ultimo_status = 0
        for url_pdf in candidatos[:6]:
            alvo = urljoin(page.url, url_pdf)
            try:
                resposta = page.request.get(alvo, timeout=60000)
                corpo = resposta.body() if resposta.ok else b""
                if not corpo.startswith(b"%PDF"):
                    # Alguns links do portal só respondem com o Referer da página.
                    resposta = page.request.get(
                        alvo, timeout=60000, headers={"Referer": page.url}
                    )
                    corpo = resposta.body() if resposta.ok else b""
            except PlaywrightError:
                continue
            ultimo_status = resposta.status
            if resposta.ok and corpo.startswith(b"%PDF"):
                return corpo
        self.diagnostico(page, "download_pdf")
        if ultimo_status >= 500:
            raise FalhaPortal(
                "O site do GNRE está fora do ar no download do PDF "
                f"(HTTP {ultimo_status}). Tente de novo em alguns minutos."
            )
        if ultimo_status >= 400:
            raise FalhaPortal(
                f"{self.uf}: o download do PDF falhou (HTTP {ultimo_status})."
            )
        raise FalhaPortal(
            f"{self.uf}: o endereço do PDF no site não devolveu um PDF."
        )

    @staticmethod
    def _numeros_pdf(pdf: bytes) -> tuple[str, str]:
        texto = _extrair_texto(pdf)
        # O Nº de Controle é um token isolado de 16 dígitos; a concatenação
        # de dígitos juntaria a receita (100030) e criaria falso positivo.
        numeros = re.findall(r"(?<!\d)(\d{16})(?!\d)", texto)
        numero = numeros[0] if numeros else ""
        digitos = somente_digitos(texto)
        linha = re.search(r"858\d{45}", digitos)
        return numero, (linha.group(0) if linha else "")

    # ------------------------------------------------------------------ contrato
    def emitir(self, page, guia: Guia) -> Resultado:
        segundos_preenchimento = self._preencher(page, guia)
        self.log(
            f"{self.uf}: formulário do site preenchido em "
            f"{segundos_preenchimento:.1f}s.",
            "passo",
        )
        liberado = self._aguardar_portao(page)
        if not liberado:
            raise LoteConcluido(
                f"{self.uf}: o lote do WS concluiu (ou parou de ser necessário) "
                "enquanto o robô do site era preparado; o navegador foi fechado "
                "sem emitir, sem guia dupla."
            )
        if "/guia/resultado" in (getattr(page, "url", "") or ""):
            # O usuário clicou Emitir na janela do robô (ou o portal navegou
            # sozinho): a guia do site já foi enviada. Nunca validar de novo;
            # só baixar o PDF da página de resultado.
            self.submeteu = True
            self.log(
                f"{self.uf}: o site já está na tela de resultado; pegando o "
                "PDF da guia emitida, sem reenviar nada.",
                "aviso",
            )
            return self._resultado_do_site(page, guia, segundos_preenchimento)
        try:
            self._validar(page)
        except FalhaPortal as erro:
            if "erro ao validar o captcha" not in str(erro).lower():
                raise
            # O portal recusou o token (quase sempre por demora para resolver)
            # e limpou o formulário. Na segunda tentativa o navegador inteiro
            # é forçado na tela, para o usuário ver o formulário e o desafio.
            self.log(
                f"{self.uf}: o portal recusou o captcha; abrindo o navegador "
                "inteiro para a segunda tentativa.",
                "aviso",
            )
            self.mostrar_navegador(page)
            segundos_preenchimento = self._preencher(page, guia)
            self._validar(page)
        return self._resultado_do_site(page, guia, segundos_preenchimento)

    def _resultado_do_site(
        self, page, guia: Guia, segundos_preenchimento: float
    ) -> Resultado:
        self.log(f"{self.uf}: guia emitida e validada no site; baixando o PDF...", "passo")
        pdf = self._baixar(page)
        numero, linha = self._numeros_pdf(pdf)
        if not numero:
            raise FalhaPortal(
                f"{self.uf}: o PDF baixado não trouxe o Nº de Controle."
            )
        self.log(f"{self.uf}: guia {numero} emitida pelo site.", "ok")
        return Resultado(
            pdf=pdf,
            identificador=numero,
            detalhes={
                "linha_digitavel": linha,
                "valor": guia.valor_br,
                "segundos_preenchimento": round(segundos_preenchimento, 1),
                "origem": "site",
            },
        )
