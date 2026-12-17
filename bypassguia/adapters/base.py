"""Base dos adapters de portal."""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeout

from ..models import Guia
from ..paths import LOG_DIR


class FalhaPortal(RuntimeError):
    """Falha controlada ao preencher/gerar a guia."""


class CaptchaRequerido(FalhaPortal):
    """O portal pediu captcha e o modo invisível não conseguiu passar."""


class DivergenciaGuia(FalhaPortal):
    """A guia gerada não confere com o XML."""


class LoteConcluido(FalhaPortal):
    """O lote do WS resolveu enquanto o robô do site era preparado.

    Nada foi emitido pelo site; o navegador é fechado e a guia do lote prevalece.
    """


class RecusaPortal(FalhaPortal):
    """O portal recusou a emissão automática (bloqueio anti-robô).

    Repetir só piora a reputação do navegador; a guia deve ser emitida à mão.
    """


@dataclass
class Resultado:
    pdf: bytes
    identificador: str = ""
    detalhes: dict = field(default_factory=dict)
    avisos: list[str] = field(default_factory=list)


def normalizar(texto: str | None) -> str:
    texto = unicodedata.normalize("NFKD", texto or "")
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", texto).strip().upper()


CORTINA_CAPTCHA_JS = r"""
() => {
  if (window.__gnreCortina) return true;
  const painel = (id) => {
    const d = document.createElement('div');
    d.id = 'gnre-cortina-' + id;
    d.style.cssText = 'position:fixed;margin:0;padding:0;border:0;'
      + 'z-index:2147483646;background:#101010;pointer-events:auto;';
    d.addEventListener('wheel', (e) => e.preventDefault(), {passive: false});
    document.documentElement.appendChild(d);
    return d;
  };
  const topo = painel('topo'), baixo = painel('baixo');
  const esq = painel('esq'), dir = painel('dir');
  const dica = document.createElement('div');
  dica.textContent = 'Resolva o reCAPTCHA para continuar';
  dica.style.cssText = 'position:fixed;z-index:2147483647;color:#F2F2F2;'
    + 'font:600 14px Segoe UI,Arial;pointer-events:none;';
  document.documentElement.appendChild(dica);
  const marca = document.createElement('div');
  marca.id = 'gnre-cortina';
  marca.style.cssText = 'position:fixed;left:0;top:0;width:1px;height:1px;'
    + 'z-index:2147483645;pointer-events:none;';
  document.documentElement.appendChild(marca);

  const visivel = (el) => {
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 30 && r.height > 30 && r.bottom > 0 && r.right > 0;
  };
  const alvo = () => {
    let r = null;
    for (const f of document.querySelectorAll('iframe')) {
      const s = (f.src || '') + ' ' + (f.getAttribute('title') || '');
      if (!/recaptcha|hcaptcha/i.test(s) || !visivel(f)) continue;
      const b = f.getBoundingClientRect();
      if (!r) r = {left: b.left, top: b.top, right: b.right, bottom: b.bottom};
      else {
        r.left = Math.min(r.left, b.left); r.top = Math.min(r.top, b.top);
        r.right = Math.max(r.right, b.right); r.bottom = Math.max(r.bottom, b.bottom);
      }
    }
    if (r) return r;
    for (const c of document.querySelectorAll('.g-recaptcha, .h-captcha')) {
      if (c.closest('.grecaptcha-badge') || !visivel(c)) continue;
      const b = c.getBoundingClientRect();
      return {left: b.left, top: b.top, right: b.right, bottom: b.bottom};
    }
    return null;
  };

  const ajustar = () => {
    const r = alvo();
    if (!r) {
      // Desafio saiu da tela: cobre tudo até o fluxo encerrar ou recolher.
      topo.style.display = 'block';
      baixo.style.display = 'none';
      esq.style.display = 'none';
      dir.style.display = 'none';
      topo.style.left = '0px'; topo.style.top = '0px';
      topo.style.width = '100vw'; topo.style.height = '100vh';
      dica.style.display = 'none';
      return;
    }
    const m = 8;
    const L = Math.max(0, r.left - m), T = Math.max(0, r.top - m);
    const R = Math.min(window.innerWidth, r.right + m);
    const B = Math.min(window.innerHeight, r.bottom + m);
    topo.style.display = baixo.style.display = 'block';
    esq.style.display = dir.style.display = 'block';
    topo.style.left = '0px'; topo.style.top = '0px';
    topo.style.width = '100vw'; topo.style.height = Math.max(0, T) + 'px';
    baixo.style.left = '0px'; baixo.style.top = B + 'px';
    baixo.style.width = '100vw';
    baixo.style.height = Math.max(0, window.innerHeight - B) + 'px';
    esq.style.left = '0px'; esq.style.top = T + 'px';
    esq.style.width = Math.max(0, L) + 'px';
    esq.style.height = Math.max(0, B - T) + 'px';
    dir.style.left = R + 'px'; dir.style.top = T + 'px';
    dir.style.width = Math.max(0, window.innerWidth - R) + 'px';
    dir.style.height = Math.max(0, B - T) + 'px';
    dica.style.display = 'block';
    dica.style.left = Math.max(8, L) + 'px';
    dica.style.top = Math.max(6, T - 26) + 'px';
  };
  window.__gnreCortina = setInterval(ajustar, 300);
  ajustar();
  return true;
}
"""

REMOVER_CORTINA_JS = r"""
() => {
  if (window.__gnreCortina) {
    clearInterval(window.__gnreCortina);
    window.__gnreCortina = null;
  }
  for (const el of document.querySelectorAll('[id^="gnre-cortina"]')) el.remove();
  return true;
}
"""


class BaseAdapter:
    uf = ""
    nome = ""
    # Adapter que sobe XML/arquivo não precisa de janela: roda headless e só
    # abre o navegador se o portal pedir captcha (retentativa do runner).
    oculto_headless = False

    def __init__(self, config: dict, log: Callable[[str, str], None] | None = None):
        self.config = config
        self.log = log or (lambda mensagem, nivel="info": None)
        self.modo_visivel: bool = bool(config.get("modo_visivel", False))
        # Marcado pelo adapter imediatamente antes do envio final (emitir/
        # validar/processar): depois disso uma nova tentativa duplicaria a guia.
        self.submeteu: bool = False

    @property
    def calmo(self) -> bool:
        """Segunda tentativa, mais lenta: digitação e cliques com pausas."""
        return bool(self.config.get("modo_calmo"))

    # ------------------------------------------------------------------ helpers
    def _cfg(self, chave: str, padrao=None):
        return self.config.get("ufs", {}).get(self.uf, {}).get(chave, padrao)

    def esperar(self, page: Page, seletor: str, estado: str = "visible", timeout: int | None = None):
        timeout = timeout or self._cfg("timeout_ms", self.config.get("timeout_ms", 45000))
        try:
            page.locator(seletor).first.wait_for(state=estado, timeout=timeout)
        except PlaywrightTimeout as erro:
            raise FalhaPortal(f"Elemento não apareceu: {seletor}") from erro

    def preencher(self, page: Page, seletor: str, valor: str, blur: bool = False):
        loc = page.locator(seletor).first
        try:
            loc.fill(str(valor), timeout=15000)
        except Exception:
            page.evaluate(
                """([sel, val]) => {
                    const el = document.querySelector(sel);
                    if (!el) throw new Error('campo ausente: ' + sel);
                    el.value = val;
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                }""",
                [seletor, str(valor)],
            )
        if blur:
            loc.press("Tab")
            page.wait_for_timeout(250)
        if self.calmo:
            page.wait_for_timeout(700)

    def clicar(self, page: Page, seletor: str):
        loc = page.locator(seletor).first
        loc.scroll_into_view_if_needed()
        if self.calmo:
            page.wait_for_timeout(400)
        loc.click(timeout=20000)
        if self.calmo:
            page.wait_for_timeout(700)

    def clicar_texto(self, page: Page, texto: str, tag: str = "button"):
        alvo = normalizar(texto)
        candidatos = page.locator(tag)
        for i in range(candidatos.count()):
            item = candidatos.nth(i)
            try:
                if alvo in normalizar(item.inner_text()):
                    item.scroll_into_view_if_needed()
                    if self.calmo:
                        page.wait_for_timeout(400)
                    item.click(timeout=15000)
                    if self.calmo:
                        page.wait_for_timeout(700)
                    return
            except Exception:
                continue
        raise FalhaPortal(f"Botão não encontrado: {texto}")

    def selecionar_texto(self, page: Page, seletor: str, texto: str, uf: str = "") -> str:
        alvo = normalizar(texto)
        opcoes = page.eval_on_selector_all(
            f"{seletor} option",
            "els => els.map(e => ({value: e.value, text: e.textContent}))",
        )
        melhor = None
        for opcao in opcoes:
            rotulo = normalizar(opcao["text"])
            if rotulo == alvo:
                melhor = opcao
                break
            if alvo and alvo in rotulo and melhor is None:
                melhor = opcao
        if melhor is None:
            amostra = ", ".join(o["text"].strip() for o in opcoes[:12])
            raise FalhaPortal(
                f"Opção '{texto}' não encontrada em {seletor}. Opções: {amostra}"
            )
        page.select_option(seletor, value=melhor["value"])
        return melhor["value"]

    def texto(self, page: Page, seletor: str) -> str:
        try:
            return (page.locator(seletor).first.inner_text(timeout=5000) or "").strip()
        except Exception:
            return ""

    def visivel(self, page: Page, seletor: str) -> bool:
        try:
            return page.locator(seletor).first.is_visible(timeout=1000)
        except Exception:
            return False

    def ativo(self, page: Page, seletor: str) -> bool:
        """Visível E habilitado: o portal mostra botões desabilitados enquanto
        carrega os dados da guia, e clicar num deles não faz nada."""
        try:
            return bool(
                page.evaluate(
                    """(s) => {
                        const el = document.querySelector(s);
                        if (!el) return false;
                        const st = getComputedStyle(el);
                        if (st.display === 'none' || st.visibility === 'hidden')
                            return false;
                        if (el.disabled) return false;
                        return el.getBoundingClientRect().width > 0;
                    }""",
                    seletor,
                )
            )
        except Exception:
            return False

    def esperar_texto(self, page: Page, texto: str, timeout: int | None = None) -> None:
        timeout = timeout or self._cfg("espera_portal_ms", 25000)
        try:
            page.get_by_text(texto, exact=False).first.wait_for(state="visible", timeout=timeout)
        except PlaywrightTimeout as erro:
            raise FalhaPortal(f"Texto não apareceu na página: {texto}") from erro

    def diagnostico(self, page: Page | None, nome: str) -> Path:
        pasta = LOG_DIR / "diagnosticos"
        pasta.mkdir(parents=True, exist_ok=True)
        base = pasta / f"{time.strftime('%Y%m%d_%H%M%S')}_{self.uf}_{nome}"
        if page is not None:
            try:
                base.with_suffix(".png").write_bytes(page.screenshot(full_page=True))
            except Exception:
                pass
            try:
                base.with_suffix(".html").write_text(page.content(), encoding="utf-8")
            except Exception:
                pass
        return base

    def erro_na_pagina(self, page: Page) -> str:
        textos = []
        for seletor in (
            ".alert-danger", ".alert-warning", ".invalid-feedback",
            "[role=alert]", ".mensagem-erro", ".erro",
        ):
            try:
                for item in page.locator(seletor).all():
                    if item.is_visible():
                        conteudo = (item.inner_text() or "").strip()
                        if conteudo and conteudo not in textos:
                            textos.append(conteudo)
            except Exception:
                continue
        return " | ".join(textos)[:800]

    def aguardar_estabilidade(self, page: Page, ms: int = 800) -> None:
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(ms * (2 if self.calmo else 1))

    def pagina_fechada(self, page: Page) -> bool:
        try:
            return page.is_closed()
        except Exception:
            return True

    def tem_captcha(self, page: Page) -> bool:
        """Detecta desafio de captcha visível na página (sem confundir com selo passivo)."""
        if self.pagina_fechada(page):
            return False
        if self.visivel(page, "#opcaoCaptcha2"):
            return True
        try:
            widget = page.evaluate(
                """() => {
                    const visivel = (el) => {
                        let cur = el;
                        while (cur && cur.nodeType === 1) {
                            const st = getComputedStyle(cur);
                            if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') {
                                return false;
                            }
                            cur = cur.parentElement;
                        }
                        const r = el.getBoundingClientRect();
                        return r.width > 40 && r.height > 40 && r.bottom > 0 && r.right > 0;
                    };
                    const iframes = document.querySelectorAll(
                        'iframe[src*="recaptcha"][src*="bframe"], ' +
                        'iframe[src*="hcaptcha.com"][src*="challenge"], ' +
                        'iframe[title*="desafio recaptcha" i], ' +
                        'iframe[title*="recaptcha challenge" i]'
                    );
                    for (const f of iframes) {
                        const r = f.getBoundingClientRect();
                        if (r.width > 100 && r.height > 100 && visivel(f)) return true;
                    }
                    const caixas = document.querySelectorAll('.g-recaptcha, .h-captcha');
                    for (const c of caixas) {
                        if (!c.closest('.grecaptcha-badge') && visivel(c)) return true;
                    }
                    return false;
                }"""
            )
            if widget:
                return True
        except Exception:
            pass
        try:
            corpo = normalizar(page.inner_text("body"))[:5000]
        except Exception:
            return False
        return any(
            termo in corpo
            for termo in (
                "NAO FOI POSSIVEL CONTINUAR",
                "SCORE (0",
                "REQUER VALIDACAO ADICIONAL",
                "DIGITE OS CARACTERES",
                "CODIGO DE VERIFICACAO",
                "NAO SOU UM ROBO",
            )
        )

    def _centralizar_janela(self, page: Page) -> None:
        """Traz a janela do navegador para o centro da tela, em tamanho normal."""
        try:
            tela = page.evaluate(
                "() => ({w: screen.availWidth, h: screen.availHeight})"
            )
        except Exception:
            tela = {"w": 1366, "h": 768}
        try:
            sessao = page.context.new_cdp_session(page)
            janela = sessao.send("Browser.getWindowForTarget")
            limites = janela.get("bounds") or {}
            largura = min(
                int(limites.get("width") or 1200), max(640, int(tela["w"]) - 80)
            )
            altura = min(
                int(limites.get("height") or 820), max(480, int(tela["h"]) - 80)
            )
            esquerda = max(0, (int(tela["w"]) - largura) // 2)
            topo = max(0, (int(tela["h"]) - altura) // 2)
            # A janela está fora da tela (-32000) e normal: centralizar (com ou
            # sem a cortina do captcha, conforme o momento).
            sessao.send(
                "Browser.setWindowBounds",
                {"windowId": janela["windowId"], "bounds": {"windowState": "normal"}},
            )
            sessao.send(
                "Browser.setWindowBounds",
                {
                    "windowId": janela["windowId"],
                    "bounds": {
                        "left": esquerda,
                        "top": topo,
                        "width": largura,
                        "height": altura,
                        "windowState": "normal",
                    },
                },
            )
            sessao.detach()
        except Exception:
            # Firefox não tem CDP: centraliza pela API do Windows.
            try:
                from ..janela import centralizar

                centralizar(trazer_frente=False)
            except Exception:
                pass
        try:
            page.bring_to_front()
        except Exception:
            pass
        try:
            import winsound

            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass

    def _exibir_somente_captcha(self, page: Page) -> None:
        """Mostra a janela já com o portal mascarado, deixando ver só o captcha.

        A tentativa automática roda fora da tela (o usuário não vê o formulário
        sendo preenchido). Quando o desafio aparece, a máscara cobre a página,
        a janela é centralizada e o usuário interage apenas com o reCAPTCHA.
        """
        try:
            page.evaluate(CORTINA_CAPTCHA_JS)
        except Exception:
            pass
        self._centralizar_janela(page)

    def mostrar_navegador(self, page: Page) -> None:
        """Força o navegador INTEIRO na tela, sem cortina.

        Usado quando o portal recusa o captcha: a segunda tentativa precisa do
        formulário à vista, e não só do quadro do desafio.
        """
        self.config["captcha_somente"] = False
        try:
            page.evaluate(REMOVER_CORTINA_JS)
        except Exception:
            pass
        self._centralizar_janela(page)

    def _recolher_captcha(self, page: Page) -> None:
        try:
            page.evaluate(REMOVER_CORTINA_JS)
        except Exception:
            pass
        # Terminado o desafio, a janela volta para fora da tela (sem minimizar:
        # minimizada o Chromium estrangula timers e a máscara do portal passa a
        # embaralhar a digitação dos campos seguintes).
        try:
            sessao = page.context.new_cdp_session(page)
            janela = sessao.send("Browser.getWindowForTarget")
            sessao.send(
                "Browser.setWindowBounds",
                {
                    "windowId": janela["windowId"],
                    "bounds": {
                        "left": -32000,
                        "top": -32000,
                        "windowState": "normal",
                    },
                },
            )
            sessao.detach()
        except Exception:
            # Firefox não tem CDP: devolve a janela para fora da tela.
            try:
                from ..janela import mover_para_fora

                mover_para_fora(espera=1.0)
            except Exception:
                pass

    def aguardar_captcha(
        self,
        page: Page,
        concluido: Callable[[], bool],
        etapa: str,
        mensagem_usuario: str,
        abortar: Callable[[], bool] | None = None,
    ) -> bool:
        """No navegador visível, pausa até o usuário resolver o captcha e avançar.

        Retorna True se ``concluido()`` passar antes do tempo limite; False se
        estiver em modo oculto, se ``abortar()`` disparar ou se o tempo esgotar.
        """
        if not self.modo_visivel:
            return False

        somente = bool(self.config.get("captcha_somente"))
        if somente:
            self._exibir_somente_captcha(page)
        else:
            try:
                page.bring_to_front()
            except Exception:
                pass

        timeout_ms = int(self.config.get("captcha_timeout_ms", 300000))
        segundos = max(1, timeout_ms // 1000)
        self.log(
            f"{self.uf}: {mensagem_usuario} (aguardando até {segundos}s).",
            "aviso",
        )

        try:
            limite = time.monotonic() + timeout_ms / 1000.0
            while time.monotonic() < limite:
                if self.pagina_fechada(page):
                    raise FalhaPortal(
                        f"{self.uf}: o navegador foi fechado antes de concluir o captcha ({etapa})."
                    )
                try:
                    if concluido():
                        self.log(
                            f"{self.uf}: captcha concluído; continuando emissão.",
                            "passo",
                        )
                        return True
                except Exception as erro:
                    if self.pagina_fechada(page) or "closed" in str(erro).lower():
                        raise FalhaPortal(
                            f"{self.uf}: o navegador foi fechado antes de concluir o captcha ({etapa})."
                        ) from erro
                if abortar is not None:
                    try:
                        if abortar():
                            return False
                    except Exception:
                        pass
                try:
                    page.wait_for_timeout(400)
                except Exception as erro:
                    if self.pagina_fechada(page) or "closed" in str(erro).lower():
                        raise FalhaPortal(
                            f"{self.uf}: o navegador foi fechado antes de concluir o captcha ({etapa})."
                        ) from erro
            return False
        finally:
            if somente and not self.pagina_fechada(page):
                self._recolher_captcha(page)

    def falhar_captcha(
        self,
        page: Page,
        etapa: str,
        msg_oculto: str,
        msg_tempo: str | None = None,
    ) -> None:
        self.diagnostico(page, f"captcha_{etapa}")
        if self.modo_visivel:
            raise CaptchaRequerido(
                msg_tempo
                or f"{self.uf}: tempo esgotado aguardando a resolução do captcha ({etapa})."
            )
        raise CaptchaRequerido(msg_oculto)

    # ------------------------------------------------------------------- contrato
    def emitir(self, page: Page, guia: Guia) -> Resultado:
        raise NotImplementedError
