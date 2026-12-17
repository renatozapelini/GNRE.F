"""Orquestração: escolhe o adapter, controla o navegador e entrega o PDF."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from playwright.sync_api import sync_playwright

from .adapters import (
    CaptchaRequerido,
    DivergenciaGuia,
    FalhaPortal,
    LoteConcluido,
    RecusaPortal,
    adapter_para,
)
from .config import carregar
from .models import Guia
from .navegador import NavegadorAusente, instalado
from .paths import DADOS, LOG_DIR, PERFIL_DIR, SAIDA_DIR
from .pdfcheck import carimbar_nao_pague, conferir_pdf
from .xml_reader import ErroXML, ler_xml

INDICE_PATH = DADOS / "emitidas.json"

NAVEGADOR_ESTADUAL_PADRAO = "chromium"


MODO_DISCRETO_JS = """
Object.defineProperty(Navigator.prototype, 'webdriver', {
  get: () => undefined,
  configurable: true,
});
"""

Log = Callable[[str, str], None]


@dataclass
class Entrega:
    estado: str = "falha"
    guia: Guia | None = None
    pdf: Path | None = None
    identificador: str = ""
    mensagem: str = ""
    avisos: list[str] = field(default_factory=list)
    detalhes: dict = field(default_factory=dict)


def _sem_log(mensagem: str, nivel: str = "info") -> None:
    pass


class Runner:
    def __init__(
        self,
        config: dict | None = None,
        log: Log | None = None,
        saida_dir: Path | None = None,
    ):
        self.config = config or carregar()
        self.log: Log = log or _sem_log
        self.saida_dir = Path(saida_dir) if saida_dir else SAIDA_DIR

    def processar(
        self,
        caminho: str | Path,
        modo_visivel: bool | None = None,
    ) -> Entrega:
        caminho = Path(caminho)
        try:
            guia = ler_xml(caminho)
        except (ErroXML, FileNotFoundError, ValueError) as erro:
            return Entrega(estado="falha", mensagem=f"XML recusado: {erro}")

        entrega = Entrega(guia=guia)
        try:
            adapter = adapter_para(guia.uf, self.config, log=self.log)
        except FalhaPortal as erro:
            entrega.mensagem = str(erro)
            return entrega

        visivel = (
            self.config.get("modo_visivel", False)
            if modo_visivel is None
            else modo_visivel
        )

        def tentar(mostrar: bool, somente: bool = False):
            return self._executar(
                adapter, guia, mostrar, entrega, captcha_somente=somente
            )

        resultado = None
        try:
            resultado = self._tentar_com_calma(adapter, lambda: tentar(visivel))
        except CaptchaRequerido as erro:
            if visivel or not self.config.get("tentar_visivel_em_captcha", True):
                entrega.estado = "captcha"
                entrega.mensagem = str(erro)
                return entrega
            somente = bool(self.config.get("exibir_somente_captcha", True))
            self.log(
                "Portal pediu captcha; exibindo somente o reCAPTCHA para confirmação."
                if somente
                else "Portal pediu captcha; abrindo o navegador para confirmação.",
                "aviso",
            )
            try:
                resultado = tentar(True, somente)
            except CaptchaRequerido as novo:
                entrega.estado = "captcha"
                entrega.mensagem = str(novo)
                return entrega
            except (FalhaPortal, DivergenciaGuia) as erro:
                entrega.mensagem = str(erro)
                return entrega
        except DivergenciaGuia as erro:
            entrega.estado = "divergente"
            entrega.mensagem = str(erro)
            return entrega
        except LoteConcluido as erro:
            entrega.mensagem = str(erro)
            self.log(str(erro), "passo" if self._cancelado() else "aviso")
            return entrega
        except (FalhaPortal, Exception) as erro:
            entrega.mensagem = str(erro)
            self.log(f"Falha: {erro}", "erro")
            return entrega

        return self._entregar(entrega, resultado)

    def _cancelado(self) -> bool:
        cancelar = self.config.get("cancelar_emissao")
        try:
            return bool(cancelar()) if callable(cancelar) else False
        except Exception:
            return False

    def _pode_repetir(self, adapter, erro: Exception) -> bool:
        """Só repete a tentativa que falhou antes do envio final da guia.

        Depois de ``submeteu`` o portal já pode ter emitido; repetir abriria
        uma guia em duplicidade. Divergência, captcha pendente e recusa
        anti-robô também não se repetem, e navegador fechado/site fora do ar
        não voltam só por esperar.
        """
        if getattr(adapter, "submeteu", False):
            return False
        if not isinstance(erro, FalhaPortal) or isinstance(
            erro, (DivergenciaGuia, CaptchaRequerido, LoteConcluido, RecusaPortal)
        ):
            return False
        texto = str(erro).lower()
        return not (
            "navegador foi fechado" in texto or "está fora do ar" in texto
        )

    def _tentar_com_calma(self, adapter, tentar):
        """Falha do robô: fecha o navegador e tenta mais uma vez, com calma."""
        try:
            return tentar()
        except FalhaPortal as erro:
            if not self._pode_repetir(adapter, erro):
                raise
            if self._cancelado():
                raise LoteConcluido(
                    "Guia do lote já entregue; o robô do site não será repetido."
                )
            self.log(
                f"O robô do portal falhou ({erro}). Fechando o navegador e "
                "tentando de novo com mais calma...",
                "aviso",
            )
            time.sleep(4)
            adapter.config["modo_calmo"] = True
            return tentar()

    # ------------------------------------------------------------------ internos
    def _executar(
        self,
        adapter,
        guia: Guia,
        visivel: bool,
        entrega: Entrega,
        captcha_somente: bool = False,
    ):
        if self._cancelado():
            raise LoteConcluido(
                "Guia do lote já entregue; o robô do site não foi aberto."
            )
        navegador = self.config.get("navegador_robo_estadual") or NAVEGADOR_ESTADUAL_PADRAO
        if not instalado(navegador):
            raise NavegadorAusente(
                f"O navegador do portal ({navegador}) não está instalado. Use "
                "o menu Portal: instalar navegador."
            )
        exibir_so = bool(self.config.get("exibir_somente_captcha", True))
        # Navegador normal (não headless) já aberto fora da tela: o portal é
        # preenchido sem aparecer e, se pedir captcha, só o desafio é exibido —
        # sem uma segunda passada de preenchimento.
        # Adapters que sobem XML (SP) rodam 100% ocultos em headless; se o
        # portal pedir captcha, a retentativa visível abaixo mostra a janela.
        fora_da_tela = (
            not visivel
            and exibir_so
            and bool(self.config.get("navegador_fora_da_tela", True))
            and not getattr(adapter, "oculto_headless", False)
        )
        captcha_somente = captcha_somente or (fora_da_tela and exibir_so)
        argumentos: list[str] = []
        if fora_da_tela or captcha_somente:
            argumentos.append("--window-position=-32000,-32000")
        if fora_da_tela:
            argumentos += [
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
            ]
        mostrar = visivel or fora_da_tela
        with sync_playwright() as playwright:
            try:
                discreto = bool(self.config.get("modo_discreto", True))
                if discreto:
                    argumentos.append("--disable-blink-features=AutomationControlled")
                contexto = playwright.chromium.launch_persistent_context(
                    str(PERFIL_DIR),
                    channel="chromium",
                    headless=not mostrar,
                    viewport={"width": 1366, "height": 900},
                    locale="pt-BR",
                    accept_downloads=True,
                    args=argumentos,
                    ignore_default_args=(
                        ["--enable-automation"] if discreto else None
                    ),
                )
                if discreto:
                    contexto.add_init_script(MODO_DISCRETO_JS)
            except Exception as erro:
                if "Executable doesn't exist" in str(erro):
                    raise NavegadorAusente(
                        f"O navegador do portal ({navegador}) precisa ser "
                        "instalado. Use Opções → Instalar navegador do portal."
                    ) from erro
                raise
            try:
                adapter.modo_visivel = mostrar
                paginas = contexto.pages
                page = paginas[0] if paginas else contexto.new_page()
                # A janela fica fora da tela (args -32000) durante todo o
                # preenchimento. Minimizar foi testado e NÃO serve: o Chromium
                # estrangula timers e a máscara do portal embaralha a digitação.
                # Na retentativa o adapter precisa saber que o navegador está
                # à vista e se deve mostrar apenas o quadro do captcha.
                adapter.config = {
                    **adapter.config,
                    "modo_visivel": mostrar,
                    "captcha_somente": captcha_somente,
                }
                if fora_da_tela or captcha_somente:
                    from . import janela

                    # Segunda passada: pega janelas que só ficaram visíveis
                    # depois que o contexto terminou de subir.
                    janela.mover_para_fora(espera=2.0)
                if self._cancelado():
                    raise LoteConcluido(
                        "Guia do lote já entregue; robô do site fechado "
                        "antes de emitir."
                    )
                return adapter.emitir(page, guia)
            finally:
                try:
                    contexto.close()
                except Exception:
                    pass

    def _entregar(self, entrega: Entrega, resultado) -> Entrega:
        guia = entrega.guia
        falhas, avisos = conferir_pdf(resultado.pdf, guia, resultado.identificador)
        entrega.avisos = list(dict.fromkeys([*resultado.avisos, *avisos]))
        entrega.identificador = resultado.identificador
        entrega.detalhes = resultado.detalhes

        if falhas:
            pasta = LOG_DIR / "diagnosticos"
            pasta.mkdir(parents=True, exist_ok=True)
            bloqueado = pasta / f"{time.strftime('%Y%m%d_%H%M%S')}_{guia.uf}_NAO_PAGUE.pdf"
            bloqueado.write_bytes(carimbar_nao_pague(resultado.pdf))
            entrega.estado = "divergente"
            entrega.mensagem = (
                "NÃO PAGUE: a guia gerada diverge do XML ("
                + ", ".join(falhas)
                + f"). O arquivo ficou retido em {bloqueado}."
            )
            self.log(entrega.mensagem, "erro")
            return entrega

        SAIDA_DIR.mkdir(parents=True, exist_ok=True)
        self.saida_dir.mkdir(parents=True, exist_ok=True)
        destino = self._nome_livre(self.saida_dir / guia.nome_pdf())
        destino.write_bytes(resultado.pdf)
        entrega.pdf = destino
        entrega.estado = "ok"
        entrega.mensagem = "Guia gerada e conferida."
        self._registrar(entrega)
        self.log(f"PDF salvo em {destino}", "ok")
        return entrega

    def _nome_livre(self, destino: Path) -> Path:
        if not destino.exists():
            return destino
        contador = 2
        while True:
            alternativo = destino.with_name(f"{destino.stem} ({contador}){destino.suffix}")
            if not alternativo.exists():
                return alternativo
            contador += 1

    def _registrar(self, entrega: Entrega) -> None:
        guia = entrega.guia
        registro = {
            "data_hora": datetime.now().isoformat(timespec="seconds"),
            "uf": guia.uf,
            "xml": str(guia.arquivo),
            "pdf": str(entrega.pdf),
            "identificador": entrega.identificador,
            "cte": guia.numero_cte or guia.chave_cte,
            "valor": guia.valor_br,
            "valor_mercadoria": str(guia.valor_mercadoria or ""),
            "valor_cte": str(guia.valor_cte or ""),
            "detalhes": entrega.detalhes,
            "avisos": entrega.avisos,
        }
        dados = []
        if INDICE_PATH.exists():
            try:
                dados = json.loads(INDICE_PATH.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                dados = []
        dados.append(registro)
        try:
            INDICE_PATH.write_text(
                json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as erro:
            self.log(f"Não registrei no índice: {erro}", "aviso")
