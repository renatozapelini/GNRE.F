"""Interface desktop do emissor de GNRE a partir da NF-e."""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from datetime import date, datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import ttkbootstrap as ttkb
from ttkbootstrap.style import ThemeDefinition

from calendario import vencimento_padrao
from certificado import carregar_certificado, limpar_sobras
from gnre_api import (
    ClienteGNRE,
    ConfigGNRE,
    ResultadoEmissao,
    baixar_pdf_recibo,
    carregar_config,
    detalhes_do_recibo,
    disponibilidade_uf,
    emitir_guia,
    ler_indice_guias,
    numero_do_documento,
    resolver_contribuinte,
    salvar_certificado_config,
)
from leitor_nfe import DadosNFe, ler_nfe_xml, somente_digitos
from versao import NOME, VERSAO

import edocs

try:
    import portal_guia
except Exception:  # o app GNRE continua funcionando sem o módulo de portais
    portal_guia = None

try:
    import portal_site
except Exception:  # robô do site nacional do GNRE (fallback do WS)
    portal_site = None

from acompanhamento import Acompanhamento, PainelGuias

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
    RECURSOS = Path(getattr(sys, "_MEIPASS", BASE_DIR))
else:
    BASE_DIR = Path(__file__).resolve().parent
    RECURSOS = BASE_DIR


def _pasta_documentos() -> Path:
    """Documentos do usuário, respeitando a pasta redirecionada (OneDrive etc.)."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer"
                r"\User Shell Folders",
            ) as chave:
                valor, _ = winreg.QueryValueEx(chave, "Personal")
            caminho = Path(os.path.expandvars(str(valor)))
            if caminho.is_dir():
                return caminho
        except OSError:
            pass
    return Path.home() / "Documents"


def _reais(valor: object) -> str:
    try:
        numero = float(valor)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    texto = f"{numero:,.2f}"
    return "R$ " + texto.replace(",", "X").replace(".", ",").replace("X", ".")


def _pasta_utilizavel(pasta: Path) -> bool:
    """Confirma que a pasta aceita arquivos.

    Um junction/reparse point quebrado (OneDrive) passa em is_dir() e no
    mkdir(exist_ok=True), mas toda gravação falha com Errno 2. Só a escrita
    de uma sonda prova que a pasta serve.
    """
    sonda = pasta / ".escrita.tmp"
    try:
        pasta.mkdir(parents=True, exist_ok=True)
        sonda.write_text("ok", encoding="utf-8")
        return True
    except OSError:
        return False
    finally:
        try:
            sonda.unlink()
        except OSError:
            pass


def _pasta_dados() -> Path:
    """ConfGNRE utilizável: Documentos quando possível, senão LOCALAPPDATA.

    Em algumas máquinas a pasta Documentos é um atalho do OneDrive quebrado;
    criar pastas dentro dela falha com WinError 2. Nesse caso usamos a pasta
    local do usuário, que existe em qualquer Windows.
    """
    preferida = os.environ.get("GNRE_CONF_DIR")
    candidatas: list[Path] = []
    if preferida:
        candidatas.append(Path(preferida))
    candidatas.append(_pasta_documentos() / "ConfGNRE-Faturamento")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidatas.append(Path(local) / "ConfGNRE-Faturamento")
    candidatas.append(Path.home() / "ConfGNRE-Faturamento")

    for pasta in candidatas:
        if _pasta_utilizavel(pasta):
            return pasta
    return candidatas[-1]


# Configuração, certificado, cache e guias ficam todos fora da área de trabalho.
DADOS_DIR = _pasta_dados().resolve()
CONFIG_PATH = DADOS_DIR / "config.json"
LOG_PATH = DADOS_DIR / "emissor.log"
UI_STATE_PATH = DADOS_DIR / "ui_state.json"
# A conta do portal Edocs pode já estar salva na pasta do app de transporte.
EDOCS_CONTA_ALTERNATIVA = _pasta_documentos() / "ConfGNRE"
ICONE_PATH = RECURSOS / "assets" / "tottal.ico"
ICONE_PNG = RECURSOS / "assets" / "tottal_icone.png"
LOGO_PATH = RECURSOS / "assets" / "tottal_claro.png"

# Paleta clara seguindo o ERP Senior: branco, cinzas e o teal da marca.
FUNDO = "#EBECED"
CARTAO = "#F5F6F6"
LATERAL = "#F3F4F4"
ALCA = "#D6E4F5"
BORDA = "#DEDFE0"
TEXTO = "#1C1C1C"
TEXTO_SUAVE = "#6E6E6E"
ACENTO = "#1A73D1"
ACENTO_CLARO = "#2B8CF0"
ACENTO_ESCURO = "#0F5AA8"
SUCESSO = "#107C41"
ALERTA = "#9A6700"
PERIGO = "#B3261E"

# Campos de caminho do config.json; todos ficam relativos à pasta ConfGNRE.
CAMPOS_ARQUIVO = {
    "pfx_path": "ESKIMO.pfx",
    "pasta_lotes": "lotes",
    "pasta_guias": "guias",
    "arquivo_regras": "regras_uf.json",
    "cache_config": "cache",
    "schemas_dir": "schemas_gnre",
    "indice_guias": "guias_emitidas.json",
}


def _config_inicial() -> dict:
    return {
        "ambiente": "2",
        "timeout": 180,
        "tentativas": 24,
        "intervalo": 2,
        "verificar_ssl": True,
        "cache_horas": 168,
        "convenios": {},
        "contribuinte": {"papel": "emit"},
        **CAMPOS_ARQUIVO,
    }


def _trazer_para_dados(bruto: dict, config_antigo: Path) -> dict:
    if not bruto.get("pasta_guias") and bruto.get("pasta_saida"):
        bruto["pasta_guias"] = bruto["pasta_saida"]
    for chave, padrao in CAMPOS_ARQUIVO.items():
        valor = str(bruto.get(chave) or "").strip()
        if not valor:
            bruto[chave] = padrao
            continue
        origem = Path(valor)
        if not origem.is_absolute():
            origem = config_antigo.parent / origem
        destino = DADOS_DIR / origem.name
        try:
            if origem.exists() and origem.resolve() != destino.resolve():
                if origem.is_dir():
                    shutil.copytree(origem, destino, dirs_exist_ok=True)
                else:
                    destino.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(origem, destino)
        except OSError:
            pass
        bruto[chave] = destino.name
    return bruto


def _resolver_pasta_dados(valor: object, padrao: str) -> Path:
    texto = str(valor or "").strip() or padrao
    pasta = Path(texto)
    if not pasta.is_absolute():
        pasta = DADOS_DIR / pasta
    return pasta


def _migrar_pastas() -> None:
    """Separa a pasta dos XMLs de lote da pasta escolhida para os PDFs."""
    try:
        bruto = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(bruto, dict):
        return
    mudou = False
    tem_lotes = str(bruto.get("pasta_lotes") or "").strip()
    tem_guias = str(bruto.get("pasta_guias") or "").strip()
    antiga = str(bruto.get("pasta_saida") or "").strip()
    if not tem_guias:
        bruto["pasta_guias"] = antiga or "guias"
        tem_guias = bruto["pasta_guias"]
        mudou = True
    guias = _resolver_pasta_dados(tem_guias, "guias")
    if not tem_lotes:
        # Novos lotes passam a ser gravados em pasta própria; os arquivos
        # antigos continuam onde o usuário os deixou.
        bruto["pasta_lotes"] = "lotes"
        mudou = True
    lotes = _resolver_pasta_dados(bruto.get("pasta_lotes"), "lotes")
    if guias.resolve() == lotes.resolve():
        # As duas pastas não podem ser a mesma: a guia sai da pasta de lotes.
        if lotes.name.lower() == "lotes":
            bruto["pasta_guias"] = "guias"
            guias = _resolver_pasta_dados("guias", "guias")
            if guias.resolve() == lotes.resolve():
                bruto["pasta_lotes"] = "lotes_xml"
        else:
            bruto["pasta_lotes"] = "lotes"
        mudou = True
    if mudou:
        try:
            CONFIG_PATH.write_text(
                json.dumps(bruto, ensure_ascii=False, indent=4) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass


def _preparar_dados() -> None:
    """Garante a pasta ConfGNRE com config, regras e schemas, migrando o layout antigo."""
    DADOS_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        bruto = None
        for legado in (BASE_DIR / "config.json", RECURSOS / "config.json"):
            if legado.exists() and legado.resolve() != CONFIG_PATH:
                try:
                    bruto = _trazer_para_dados(
                        json.loads(legado.read_text(encoding="utf-8")), legado
                    )
                except (OSError, ValueError):
                    bruto = None
                break
        CONFIG_PATH.write_text(
            json.dumps(bruto or _config_inicial(), ensure_ascii=False, indent=4) + "\n",
            encoding="utf-8",
        )
    _migrar_pastas()
    for nome in ("regras_uf.json", "regras_cte.json", "schemas_gnre"):
        origem = RECURSOS / nome
        destino = DADOS_DIR / nome
        if not origem.exists() or origem.resolve() == destino.resolve():
            continue
        if destino.exists():
            atualizavel = nome in ("regras_uf.json", "regras_cte.json")
            if not (atualizavel and _regras_desatualizadas(origem, destino)):
                continue
        try:
            if origem.is_dir():
                shutil.copytree(origem, destino, dirs_exist_ok=True)
            else:
                shutil.copy2(origem, destino)
        except OSError:
            pass


def _versao_regras(caminho: Path) -> int:
    try:
        bruto = json.loads(caminho.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return -1
    try:
        return int(bruto.get("_versao") or 1)
    except (AttributeError, TypeError, ValueError):
        return -1


def _regras_desatualizadas(origem: Path, destino: Path) -> bool:
    """Atualiza as regras do app quando o arquivo embarcado é mais novo."""
    return _versao_regras(origem) > _versao_regras(destino)


class _SemEstilo:
    """Evita que o ttkbootstrap sobrescreva as cores próprias dos widgets tk."""

    # O ttkbootstrap 1.x injeta o parâmetro autostyle nos widgets tk; a série
    # 2.x não injeta mais e o Tk recusaria a opção.
    _AUTOSTYLE = tk.Frame.__init__.__module__.startswith("ttkbootstrap")

    def __init__(self, *args, **kwargs):
        if self._AUTOSTYLE:
            kwargs["autostyle"] = False
        super().__init__(*args, **kwargs)


class Quadro(_SemEstilo, tk.Frame):
    pass


class Rotulo(_SemEstilo, tk.Label):
    pass


class CaixaTexto(_SemEstilo, tk.Text):
    pass


class AreaDesenho(_SemEstilo, tk.Canvas):
    pass


class Janela(_SemEstilo, tk.Toplevel):
    pass


def _fonte_preferida(*nomes: str) -> str:
    disponiveis = set(tkfont.families())
    for nome in nomes:
        if nome in disponiveis:
            return nome
    return "TkDefaultFont"


def _tema_erp(estilo: "ttkb.Style") -> None:
    """Tema ttkbootstrap com a paleta do ERP (teal, branco e cinza)."""
    estilo.register_theme(
        ThemeDefinition(
            "erp",
            {
                "primary": ACENTO,
                "secondary": TEXTO_SUAVE,
                "success": SUCESSO,
                "info": ACENTO_CLARO,
                "warning": ALERTA,
                "danger": PERIGO,
                "light": "#F5F5F5",
                "dark": TEXTO,
                "bg": CARTAO,
                "fg": TEXTO,
                "selectbg": ACENTO,
                "selectfg": "#FFFFFF",
                "border": BORDA,
                "inputfg": TEXTO,
                "inputbg": CARTAO,
                "active": "#E1E1E1",
            },
        )
    )
    estilo.theme_use("erp")


class AppGNRE:
    def __init__(self, root: tk.Tk):
        self.root = root
        # Pastas de trabalho do robô dos portais estaduais antes de qualquer uso.
        try:
            import portal_cte as _portal_cte

            _portal_cte.configurar(DADOS_DIR)
        except Exception:
            pass

        self.config: ConfigGNRE | None = None
        self.certificado = None
        self.dados: DadosNFe | None = None
        self.arquivo_lido: str | None = None
        self.arquivos: list[str] = []
        self.arquivos_lidos: dict[str, DadosNFe] = {}
        self.resultado: ResultadoEmissao | None = None
        self.pdf_path: Path | None = None
        self.em_execucao = False
        self.fila: queue.Queue = queue.Queue()
        self._pdf_retry_id = 0
        self._lote_info: tuple[int, int] | None = None
        self._lateral_aberta = False
        self._portal_visivel = False
        self._buscando_edocs = False
        self._fonte_atual = "edocs"
        self._modo_cte = False
        self._painel_cte = None
        self._itens_menu: dict[str, object] = {}
        self._pagina_atual = "nfe"
        self.painel_guias = None
        self._site_em_curso: dict[str, float] = {}
        self._site_em_curso_lock = threading.Lock()
        self._uf_diagnostico: dict[str, tuple[float, tuple[str, str] | None]] = {}
        self._uf_diagnostico_lock = threading.Lock()

        self.var_arquivo = tk.StringVar()
        self.var_modo = tk.StringVar(value="unica")
        self.var_fonte = tk.StringVar(value="xml")
        self.var_numero_nfe = tk.StringVar()
        self.var_uf = tk.StringVar()
        self.var_vencimento = tk.StringVar(value=vencimento_padrao().strftime("%d/%m/%Y"))
        self.var_pagamento = tk.StringVar(value=date.today().strftime("%d/%m/%Y"))
        self.var_valor_st = tk.StringVar(value="—")
        self.var_valor_fcp = tk.StringVar(value="—")
        self.var_ambiente = tk.StringVar(value="2")
        self.var_status = tk.StringVar(value="Pronto.")

        self._montar_tela()
        self._carregar_contexto()
        self.root.after(120, self._processar_fila)
        self.root.after(5000, self._checagem_inicial)
        self.root.protocol("WM_DELETE_WINDOW", self._fechar)

    # ------------------------------------------------------------------
    # tela
    # ------------------------------------------------------------------

    def _montar_tela(self) -> None:
        self.fonte = _fonte_preferida("Segoe UI Variable Text", "Segoe UI", "Tahoma")
        fonte_titulo = _fonte_preferida("Segoe UI Variable Display", "Segoe UI", "Tahoma")
        self.fonte_titulo = fonte_titulo
        fonte_mono = _fonte_preferida("Cascadia Mono", "Consolas", "Courier New")
        self.fonte_mono = fonte_mono

        self._ajustar_janela()
        estilo = ttkb.Style()
        _tema_erp(estilo)
        self._configurar_estilos(estilo)
        self.root.configure(bg=FUNDO)

        Quadro(self.root, bg=ACENTO, height=2).pack(fill="x", side="top")
        self._barra_topo(fonte_titulo)
        Quadro(self.root, bg=BORDA, height=1).pack(fill="x", side="top")
        self._barra_status()

        corpo = Quadro(self.root, bg=FUNDO)
        corpo.pack(fill="both", expand=True)
        self._barra_lateral(corpo)
        moldura = Quadro(corpo, bg=FUNDO)
        moldura.pack(side="left", fill="both", expand=True, padx=16, pady=(8, 6))

        self._montar_abas(moldura)
        self.area_form = Quadro(moldura, bg=FUNDO)
        self.area_form.pack(fill="x")
        self.frame_nfe = Quadro(self.area_form, bg=FUNDO)
        self.frame_cte = Quadro(self.area_form, bg=FUNDO)
        self.frame_nfe.pack(fill="x")
        self._montar_frente_nfe(self.frame_nfe)
        self.frame_acompanhamento = Quadro(self.area_form, bg=FUNDO)
        borda_guias = Quadro(self.frame_acompanhamento, bg=BORDA)
        borda_guias.pack(fill="both", expand=True)
        miolo_guias = Quadro(borda_guias, bg=CARTAO)
        miolo_guias.pack(fill="both", expand=True, padx=1, pady=1)
        cabecalho_guias = Quadro(miolo_guias, bg=CARTAO)
        cabecalho_guias.pack(fill="x", padx=12, pady=(7, 5))
        Rotulo(
            cabecalho_guias,
            text="Guias em acompanhamento",
            bg=CARTAO,
            fg=TEXTO,
            font=(self.fonte, 9, "bold"),
        ).pack(side="left")
        ttkb.Button(
            cabecalho_guias,
            text="Fechar aba",
            bootstyle="secondary-outline",
            command=self._fechar_aba_monitor,
        ).pack(side="right")
        self._lbl_painel_guias = Rotulo(
            cabecalho_guias,
            text="o portal conclui e o PDF abre sozinho",
            bg=CARTAO,
            fg=TEXTO_SUAVE,
            font=(self.fonte, 8),
        )
        self._lbl_painel_guias.pack(side="right", padx=(0, 10))
        Quadro(miolo_guias, bg="#E7E8E9", height=1).pack(fill="x")
        conteudo_guias = Quadro(miolo_guias, bg=CARTAO)
        conteudo_guias.pack(fill="both", expand=True, padx=12, pady=(6, 7))
        self.painel_guias = PainelGuias(conteudo_guias, self)
        self.painel_guias.pack(fill="both", expand=True)
        self._montar_log(moldura)
        self.var_modo.trace_add("write", lambda *_args: self._mudar_modo())
        self.root.bind("<Control-o>", lambda _evento: self._procurar())

    def _montar_frente_nfe(self, pai: tk.Widget) -> None:
        titulo_area = Quadro(pai, bg=FUNDO)
        titulo_area.pack(fill="x", pady=(0, 5))
        Rotulo(
            titulo_area,
            text="Nova guia",
            bg=FUNDO,
            fg=TEXTO,
            font=(self.fonte_titulo, 15, "bold"),
        ).pack(anchor="w")
        Rotulo(
            titulo_area,
            text="Emita a GNRE a partir da NF-e autorizada.",
            bg=FUNDO,
            fg=TEXTO_SUAVE,
            font=(self.fonte, 8),
        ).pack(anchor="w", pady=(1, 0))

        cartao_nfe = self._cartao(
            pai, "NF-e autorizada", "XML autorizado da NF-e"
        )
        linha_modo = Quadro(cartao_nfe, bg=CARTAO)
        linha_modo.pack(fill="x", pady=(0, 7))
        ttk.Label(linha_modo, text="Modo:", style="Legenda.TLabel").pack(
            side="left", padx=(0, 8)
        )
        ttkb.Radiobutton(
            linha_modo,
            text="Gerar GNRE única",
            value="unica",
            variable=self.var_modo,
            bootstyle="primary",
        ).pack(side="left")
        ttkb.Radiobutton(
            linha_modo,
            text="Gerar várias GNRE",
            value="varias",
            variable=self.var_modo,
            bootstyle="primary",
        ).pack(side="left", padx=(14, 0))

        self.abas_nfe = ttk.Notebook(cartao_nfe, style="NFe.TNotebook")
        self.abas_nfe.pack(fill="x")
        aba_edocs = Quadro(self.abas_nfe, bg=CARTAO)
        aba_xml = Quadro(self.abas_nfe, bg=CARTAO)
        self.abas_nfe.add(aba_edocs, text="Nº da NF-e")
        self.abas_nfe.add(aba_xml, text="XML")
        self.abas_nfe.bind("<<NotebookTabChanged>>", self._mudar_fonte)

        linha_nfe = Quadro(aba_xml, bg=CARTAO)
        linha_nfe.pack(fill="x", pady=(6, 2))
        self.entrada_arquivo = ttkb.Entry(
            linha_nfe, textvariable=self.var_arquivo, style="Campo.TEntry"
        )
        self.entrada_arquivo.pack(side="left", fill="x", expand=True)
        self.entrada_arquivo.bind("<Return>", lambda _evento: self._ler_nfe())
        ttkb.Button(
            linha_nfe,
            text="Procurar",
            bootstyle="secondary",
            command=self._procurar,
        ).pack(side="left", padx=(8, 0))
        ttkb.Button(
            linha_nfe,
            text="Ler e conferir",
            bootstyle="secondary",
            command=self._ler_nfe,
        ).pack(side="left", padx=(8, 0))

        linha_edocs = Quadro(aba_edocs, bg=CARTAO)
        linha_edocs.pack(fill="x", pady=(6, 3))
        ttk.Label(linha_edocs, text="Nº da NF-e:", style="Legenda.TLabel").pack(
            side="left", padx=(0, 6)
        )
        self.entrada_numero_nfe = ttkb.Entry(
            linha_edocs,
            textvariable=self.var_numero_nfe,
            style="Campo.TEntry",
            width=12,
        )
        self.entrada_numero_nfe.pack(side="left")
        self.entrada_numero_nfe.bind("<Return>", lambda _evento: self._buscar_edocs())
        ttk.Label(
            linha_edocs,
            text="Empresa 01 - ESKIMO · só o número, qualquer série",
            style="Valor.TLabel",
        ).pack(side="left", padx=(10, 0))
        self.btn_buscar_edocs = ttkb.Button(
            linha_edocs,
            text="Buscar e baixar",
            bootstyle="secondary",
            command=self._buscar_edocs,
        )
        self.btn_buscar_edocs.pack(side="left", padx=(10, 0))
        self.lbl_edocs = ttk.Label(aba_edocs, text="", style="Valor.TLabel")
        self.lbl_edocs.pack(anchor="w", pady=(3, 0))
        self._atualizar_status_edocs()

        cartao_dados = self._cartao(
            pai, "Dados da guia", "confira antes de emitir"
        )
        grade = Quadro(cartao_dados, bg=CARTAO)
        grade.pack(fill="x")
        self.entrada_uf = self._campo(grade, 0, "UF favorecida", self.var_uf, 8)
        self._campo(grade, 1, "Vencimento", self.var_vencimento, 13)
        self._campo(grade, 2, "Pagamento", self.var_pagamento, 13)
        self._campo(grade, 3, "Valor de ST", self.var_valor_st, 13)
        self._campo(grade, 4, "FCP (se tiver)", self.var_valor_fcp, 13)

        linha_acao = Quadro(cartao_dados, bg=CARTAO)
        linha_acao.pack(fill="x", pady=(9, 0))
        self.btn_emitir = ttk.Button(
            linha_acao,
            text="Emitir guia",
            style="Acao.TButton",
            command=self._emitir,
        )
        self.btn_emitir.pack(side="right")
        ttk.Label(
            linha_acao, text="Ambiente:", style="Valor.TLabel"
        ).pack(side="left", padx=(0, 10))
        ttkb.Radiobutton(
            linha_acao,
            text="Homologação (teste)",
            value="2",
            variable=self.var_ambiente,
            bootstyle="primary",
        ).pack(side="left")
        ttkb.Radiobutton(
            linha_acao,
            text="Produção (guia real)",
            value="1",
            variable=self.var_ambiente,
            bootstyle="primary",
        ).pack(side="left", padx=(14, 0))


    def _montar_log(self, moldura: tk.Widget) -> None:
        cartao_log = self._cartao(
            moldura, "Registro", "cada etapa registrada com horário", expande=True
        )
        caixa_log = Quadro(cartao_log, bg=CARTAO)
        caixa_log.pack(fill="both", expand=True)
        self.txt_log = CaixaTexto(
            caixa_log,
            height=3,
            font=(self.fonte_mono, 9),
            wrap="word",
            state="disabled",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDA,
            highlightcolor=BORDA,
            bg="#F2F3F3",
            fg="#2B2B2B",
            padx=9,
            pady=5,
            spacing1=0,
            spacing3=2,
            cursor="arrow",
            insertbackground=TEXTO,
            selectbackground="#CCEBEB",
            selectforeground=TEXTO,
        )
        recuo = tkfont.Font(root=self.root, family=self.fonte_mono, size=9).measure(
            "00:00   "
        )
        self.txt_log.tag_configure("hora", foreground="#8C8C8C")
        self.txt_log.tag_configure(
            "titulo",
            foreground=ACENTO_ESCURO,
            font=(self.fonte_mono, 9, "bold"),
            lmargin2=recuo,
        )
        self.txt_log.tag_configure(
            "recibo",
            foreground=ACENTO_ESCURO,
            font=(self.fonte_mono, 9, "bold"),
            lmargin2=recuo,
        )
        self.txt_log.tag_configure("aviso", foreground=ALERTA, lmargin2=recuo)
        self.txt_log.tag_configure(
            "erro", foreground=PERIGO, font=(self.fonte_mono, 9, "bold"), lmargin2=recuo
        )
        self.txt_log.tag_configure("ok", foreground=SUCESSO, lmargin2=recuo)
        self.txt_log.tag_configure("info", foreground="#2B2B2B", lmargin2=recuo)
        self.txt_log.tag_configure(
            "espaco", font=(self.fonte_mono, 3), spacing1=0, spacing3=3
        )
        barra = ttkb.Scrollbar(
            caixa_log, command=self.txt_log.yview, bootstyle="secondary-round"
        )
        self.txt_log.configure(yscrollcommand=barra.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        barra.pack(side="right", fill="y", padx=(2, 0))


    def _barra_status(self) -> None:
        Quadro(self.root, bg=BORDA, height=1).pack(fill="x", side="bottom")
        rodape = Quadro(self.root, bg=FUNDO)
        rodape.pack(fill="x", side="bottom")
        self.lbl_status = Rotulo(
            rodape,
            text="●  Pronto.",
            bg=FUNDO,
            fg=TEXTO_SUAVE,
            font=(self.fonte, 8),
            anchor="w",
            justify="left",
        )
        self.lbl_status.pack(side="left", fill="x", expand=True, padx=(14, 6), pady=3)
        Rotulo(
            rodape,
            text=f"v{VERSAO}",
            bg=FUNDO,
            fg="#9A9A9A",
            font=(self.fonte, 8),
        ).pack(side="right", padx=(0, 14), pady=3)
        self.var_status.trace_add("write", lambda *_args: self._pintar_status())
        self._pintar_status()

    def _area_util(self) -> tuple[int, int, int, int]:
        try:
            import ctypes
            from ctypes import wintypes

            retangulo = wintypes.RECT()
            ctypes.windll.user32.SystemParametersInfoW(
                0x0030, 0, ctypes.byref(retangulo), 0
            )
            if retangulo.right > retangulo.left and retangulo.bottom > retangulo.top:
                return (
                    retangulo.left,
                    retangulo.top,
                    retangulo.right - retangulo.left,
                    retangulo.bottom - retangulo.top,
                )
        except Exception:
            pass
        return (
            0,
            0,
            self.root.winfo_screenwidth(),
            self.root.winfo_screenheight(),
        )

    def _ajustar_janela(self) -> None:
        self.root.configure(bg=FUNDO)
        self.root.title(NOME)
        try:
            self.root.iconbitmap(str(ICONE_PATH))
            self.root.iconbitmap(default=str(ICONE_PATH))
        except tk.TclError:
            try:
                self._icone_png = tk.PhotoImage(file=str(ICONE_PNG))
                self.root.iconphoto(True, self._icone_png)
            except tk.TclError:
                pass
        escala = float(self.root.tk.call("tk", "scaling")) / 1.3349
        area_x, area_y, area_largura, area_altura = self._area_util()
        largura = min(int(800 * escala), area_largura - 40)
        altura = min(int(612 * escala), area_altura - 40)
        largura_minima = min(int(748 * escala), largura)
        altura_minima = min(int(560 * escala), altura)
        self.root.minsize(largura_minima, altura_minima)
        x = area_x + max(0, (area_largura - largura) // 2)
        y = area_y + max(0, (area_altura - altura) // 2)

        salva = self._estado_janela()
        if salva is not None:
            largura_salva, altura_salva, x_salvo, y_salvo, zoom = salva
            largura = max(largura_minima, min(largura_salva, area_largura))
            altura = max(altura, min(altura_salva, area_altura))
            x = max(area_x, min(x_salvo, area_x + area_largura - largura))
            y = max(area_y, min(y_salvo, area_y + area_altura - altura))
        else:
            zoom = False

        self.root.geometry(f"{largura}x{altura}+{x}+{y}")
        if zoom:
            self.root.state("zoomed")

    def _estado_janela(self) -> tuple[int, int, int, int, bool] | None:
        try:
            dados = json.loads(UI_STATE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        combinacao = re.fullmatch(
            r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", str(dados.get("geometry", ""))
        )
        if not combinacao:
            return None
        largura, altura, x, y = (int(valor) for valor in combinacao.groups())
        return largura, altura, x, y, bool(dados.get("zoom"))

    def _salvar_estado_janela(self) -> None:
        try:
            dados = {
                "geometry": self.root.geometry(),
                "zoom": self.root.state() == "zoomed",
            }
            UI_STATE_PATH.write_text(json.dumps(dados), encoding="utf-8")
        except (OSError, tk.TclError):
            pass

    def _configurar_estilos(self, estilo: "ttkb.Style") -> None:
        fonte = self.fonte
        estilo.configure(
            ".", font=(fonte, 10), background=CARTAO, foreground=TEXTO, focuscolor=CARTAO
        )
        estilo.configure(
            "Secao.TLabel", background=CARTAO, foreground=TEXTO, font=(fonte, 10, "bold")
        )
        estilo.configure(
            "Legenda.TLabel", background=CARTAO, foreground=TEXTO_SUAVE, font=(fonte, 8)
        )
        estilo.configure(
            "Valor.TLabel", background=CARTAO, foreground=TEXTO, font=(fonte, 9, "bold")
        )

        # Botões e seletores usam os estilos do tema ttkbootstrap; aqui só
        # ajustamos tipografia e espaçamento para o layout compacto do ERP.
        estilo.configure(
            "primary.TButton", font=(fonte, 9, "bold"), padding=(16, 6)
        )
        estilo.configure(
            "secondary.TButton",
            background="#E1E1E1",
            foreground=TEXTO,
            bordercolor="#ADADAD",
            lightcolor="#FBFBFB",
            darkcolor="#C4C4C4",
            relief="flat",
            font=(fonte, 9),
            padding=(10, 4),
        )
        estilo.map(
            "secondary.TButton",
            background=[
                ("disabled", "#F0F0F0"),
                ("pressed", "#D2D2D2"),
                ("active", "#E9E9E9"),
            ],
            foreground=[("disabled", "#A6A6A6")],
            bordercolor=[("disabled", "#C8C8C8"), ("active", "#8C8C8C")],
        )
        estilo.configure(
            "Acao.TButton",
            background="#E1E1E1",
            foreground=TEXTO,
            bordercolor="#A9A9A9",
            lightcolor="#FBFBFB",
            darkcolor="#C4C4C4",
            relief="flat",
            font=(fonte, 9, "bold"),
            padding=(14, 6),
        )
        estilo.map(
            "Acao.TButton",
            background=[
                ("disabled", "#F0F0F0"),
                ("pressed", "#CFCFCF"),
                ("active", "#D8D8D8"),
            ],
            foreground=[("disabled", "#A6A6A6")],
            bordercolor=[("disabled", "#C8C8C8"), ("active", "#8C8C8C")],
        )
        estilo.configure(
            "Campo.TEntry",
            fieldbackground="#F3F4F4",
            foreground=TEXTO,
            bordercolor="#D8D9DA",
            lightcolor="#F3F4F4",
            darkcolor="#F3F4F4",
            padding=(7, 6),
        )
        estilo.map(
            "Campo.TEntry",
            bordercolor=[("focus", ACENTO)],
            lightcolor=[("focus", ACENTO)],
        )
        estilo.configure(
            "Leitura.TEntry",
            fieldbackground="#E9EAEA",
            foreground="#2B2B2B",
            bordercolor="#DBDCDD",
            lightcolor="#E9EAEA",
            darkcolor="#E9EAEA",
            padding=(7, 6),
            relief="flat",
        )
        estilo.configure("primary.TRadiobutton", font=(fonte, 9), padding=(0, 2))
        estilo.configure("primary.TCheckbutton", font=(fonte, 9))
        estilo.configure(
            "NFe.TNotebook",
            background=CARTAO,
            borderwidth=0,
            tabmargins=(0, 2, 0, 0),
        )
        estilo.configure(
            "NFe.TNotebook.Tab",
            background="#ECEDED",
            foreground=TEXTO_SUAVE,
            padding=(12, 3),
            font=(fonte, 8),
        )
        estilo.map(
            "NFe.TNotebook.Tab",
            background=[("selected", CARTAO)],
            foreground=[("selected", ACENTO_ESCURO)],
            expand=[("selected", (0, 0, 0, 0))],
        )

        # Abas segmentadas do cartão do CT-e (modo TRANSREIS).
        estilo.configure(
            "Aba.TButton",
            background="#E7E8E9",
            foreground=TEXTO_SUAVE,
            bordercolor="#CFD0D1",
            lightcolor="#F0F1F1",
            darkcolor="#D6D7D8",
            relief="flat",
            font=(fonte, 9),
            padding=(16, 5),
        )
        estilo.map(
            "Aba.TButton",
            background=[("active", "#EDEEEE"), ("pressed", "#DEDFDF")],
        )
        estilo.configure(
            "AbaAtiva.TButton",
            background=CARTAO,
            foreground=ACENTO,
            bordercolor=ACENTO,
            lightcolor=CARTAO,
            darkcolor=CARTAO,
            relief="flat",
            font=(fonte, 9, "bold"),
            padding=(16, 5),
        )
        estilo.map(
            "AbaAtiva.TButton",
            background=[("active", CARTAO), ("pressed", CARTAO)],
            foreground=[("active", ACENTO_ESCURO)],
        )
        estilo.configure(
            "Chaves.Treeview",
            background=CARTAO,
            fieldbackground=CARTAO,
            foreground=TEXTO,
            bordercolor=BORDA,
            rowheight=19,
            font=(fonte, 8),
        )
        estilo.map(
            "Chaves.Treeview",
            background=[("selected", ACENTO_CLARO)],
            foreground=[("selected", "#FFFFFF")],
        )

    def _barra_topo(self, fonte_titulo: str) -> None:
        topo = Quadro(self.root, bg=FUNDO)
        topo.pack(fill="x", side="top")
        linha = Quadro(topo, bg=FUNDO)
        linha.pack(fill="x", padx=12, pady=7)

        self.btn_menu = AreaDesenho(
            linha,
            width=28,
            height=24,
            bg=FUNDO,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.btn_menu.pack(side="left")
        self._pintar_menu()
        self.btn_menu.bind("<Button-1>", lambda _evento: self._alternar_lateral())
        self.btn_menu.bind("<Enter>", lambda _evento: self._pintar_menu(hover=True))
        self.btn_menu.bind("<Leave>", lambda _evento: self._pintar_menu(hover=False))

        marca = Quadro(linha, bg=FUNDO)
        marca.pack(side="left", padx=(12, 0))
        self._logo_topo = self._carregar_logo(marca, 27)
        if self._logo_topo is not None:
            Rotulo(marca, image=self._logo_topo, bg=FUNDO).pack(anchor="w")
        else:
            Rotulo(
                marca,
                text=NOME,
                bg=FUNDO,
                fg=TEXTO,
                font=(fonte_titulo, 11, "bold"),
            ).pack(anchor="w")

        Rotulo(
            linha,
            text=f"GNRE 2.00 · v{VERSAO}",
            bg=FUNDO,
            fg=TEXTO_SUAVE,
            font=(self.fonte, 7),
        ).pack(side="right")

    def _carregar_logo(self, pai: tk.Widget, altura: int):
        try:
            from PIL import Image, ImageTk

            imagem = Image.open(LOGO_PATH)
            proporcao = altura / imagem.height
            imagem = imagem.resize(
                (max(1, int(imagem.width * proporcao)), altura), Image.LANCZOS
            )
            return ImageTk.PhotoImage(imagem, master=pai)
        except Exception:
            return None

    def _pintar_menu(self, hover: bool = False) -> None:
        fundo = "#E2E3E4" if hover else FUNDO
        if self._lateral_aberta:
            cor = ACENTO_ESCURO
        else:
            cor = TEXTO if hover else TEXTO_SUAVE
        self.btn_menu.configure(bg=fundo)
        self.btn_menu.delete("all")
        for y in (7, 12, 17):
            self.btn_menu.create_line(8, y, 22, y, fill=cor, width=2)

    def _alternar_lateral(self) -> None:
        if self._lateral_aberta:
            self._recolher_lateral()
        else:
            self._abrir_lateral()

    def _barra_lateral(self, pai: tk.Widget) -> None:
        self.alca = Quadro(pai, bg=ALCA, width=4)
        self.alca.pack(side="left", fill="y")
        self.alca.pack_propagate(False)

        self.lateral = Quadro(pai, bg=LATERAL, width=1)
        self.lateral.pack(side="left", fill="y")
        self.lateral.pack_propagate(False)
        self._lateral_aberta = False
        self._lateral_alvo = 1
        self._lateral_largura = 1
        self._lateral_animando = False

        conteudo = Quadro(self.lateral, bg=LATERAL)
        conteudo.pack(side="left", fill="both", expand=True)
        Quadro(self.lateral, bg="#C9CACB", width=1).pack(side="right", fill="y")

        self._grupo_lateral(conteudo, "EMISSÃO")
        self._item_lateral(conteudo, "Nova guia", self._focar_nfe, ativo=True)
        self._item_lateral(conteudo, "Lote de XMLs", self._abrir_lote)
        self._item_lateral(conteudo, "Guia de CT-e", self._abrir_cte)
        self._item_lateral(
            conteudo, "Guias em acompanhamento", self._mostrar_acompanhamento
        )

        self._grupo_lateral(conteudo, "SISTEMA")
        self._item_lateral(
            conteudo, "Certificado digital", self._atualizar_certificado
        )
        self._item_lateral(conteudo, "Conta do Edocs", self._configurar_edocs)
        self._item_lateral(conteudo, "Pasta das guias", self._abrir_pasta_guias)
        self._item_lateral(
            conteudo, "Escolher pasta das guias", self._escolher_pasta_guias
        )
        self._item_lateral(conteudo, "Pasta de configuração", self._abrir_pasta_config)
        self._item_lateral(conteudo, "Verificar atualização", self._verificar_atualizacao)
        if portal_guia is not None:
            self._item_lateral(
                conteudo, "Portal: mostrar navegador", self._alternar_portal_visivel
            )
            self._item_lateral(
                conteudo, "Portal: instalar navegador", self._instalar_navegador_portal
            )
        self._item_lateral(conteudo, "Ajuda", self._abrir_ajuda)

        rodape = Quadro(conteudo, bg=LATERAL)
        rodape.pack(side="bottom", fill="x", padx=10, pady=10)
        cartao = Quadro(
            rodape,
            bg=CARTAO,
            highlightthickness=1,
            highlightbackground=BORDA,
            cursor="hand2",
        )
        cartao.pack(fill="x")
        dentro = Quadro(cartao, bg=CARTAO)
        dentro.pack(fill="x", padx=9, pady=7)
        cabecalho_cert = Quadro(dentro, bg=CARTAO)
        cabecalho_cert.pack(fill="x")
        Rotulo(
            cabecalho_cert,
            text="CERTIFICADO A1",
            bg=CARTAO,
            fg="#9A9A9A",
            font=(self.fonte, 7, "bold"),
        ).pack(side="left")
        self.lbl_cert_ponto = Rotulo(
            cabecalho_cert, text="●", bg=CARTAO, fg=TEXTO_SUAVE, font=(self.fonte, 7)
        )
        self.lbl_cert_ponto.pack(side="right")
        self.lbl_certificado = Rotulo(
            dentro,
            text="Carregando certificado...",
            bg=CARTAO,
            fg=TEXTO_SUAVE,
            font=(self.fonte, 8),
            anchor="w",
            justify="left",
            wraplength=140,
        )
        self.lbl_certificado.pack(fill="x", pady=(3, 0))
        for alvo in (cartao, dentro, cabecalho_cert, self.lbl_certificado, self.lbl_cert_ponto):
            alvo.bind("<Button-1>", lambda _evento: self._atualizar_certificado())

    # A lateral é uma gaveta: abre e fecha apenas pelo clique no menu sanduíche.

    def _abrir_lateral(self) -> None:
        if self._lateral_alvo == 182:
            return
        self._lateral_alvo = 182
        self._lateral_aberta = True
        self._animar_lateral()
        self._pintar_menu()

    def _recolher_lateral(self) -> None:
        if self._lateral_alvo == 1:
            return
        self._lateral_alvo = 1
        self._lateral_aberta = False
        self._animar_lateral()
        self._pintar_menu()

    def _animar_lateral(self) -> None:
        if self._lateral_animando:
            return
        self._lateral_animando = True
        self._passo_lateral()

    def _passo_lateral(self) -> None:
        atual = self._lateral_largura
        alvo = self._lateral_alvo
        if atual == alvo:
            self._lateral_animando = False
            return
        passo = max(18, abs(alvo - atual) // 2)
        novo = min(atual + passo, alvo) if alvo > atual else max(atual - passo, alvo)
        self._lateral_largura = novo
        self.lateral.configure(width=max(novo, 1))
        self.root.after(10, self._passo_lateral)

    def _grupo_lateral(self, pai: tk.Widget, titulo: str) -> None:
        Rotulo(
            pai,
            text=titulo,
            bg=LATERAL,
            fg="#9A9A9A",
            font=(self.fonte, 7, "bold"),
            anchor="w",
        ).pack(fill="x", padx=14, pady=(14, 4))

    def _item_lateral(
        self, pai: tk.Widget, texto: str, comando, ativo: bool = False
    ) -> tk.Frame:
        item = Quadro(pai, bg=LATERAL, cursor="hand2")
        item.pack(fill="x", padx=8, pady=1)
        marca = Quadro(item, bg=LATERAL, width=3)
        marca.pack(side="left", fill="y")
        rotulo = Rotulo(
            item,
            text=texto,
            bg=LATERAL,
            fg="#333333",
            font=(self.fonte, 9, "normal"),
            anchor="w",
            padx=7,
            pady=4,
        )
        rotulo.pack(side="left", fill="x", expand=True)
        estado = {"ativo": ativo, "sobre": False}

        def pintar() -> None:
            if estado["ativo"]:
                fundo, texto_cor = "#EAF5F5", ACENTO_ESCURO
                cor_marca, peso = ACENTO, "bold"
            elif estado["sobre"]:
                fundo, texto_cor = "#E7E8E9", "#333333"
                cor_marca, peso = ACENTO_CLARO, "normal"
            else:
                fundo, texto_cor = LATERAL, "#333333"
                cor_marca, peso = LATERAL, "normal"
            item.configure(bg=fundo)
            marca.configure(bg=cor_marca)
            rotulo.configure(bg=fundo, fg=texto_cor, font=(self.fonte, 9, peso))

        def marcar(valor: bool) -> None:
            estado["ativo"] = valor
            pintar()

        def sobre(entrando: bool) -> None:
            estado["sobre"] = entrando
            pintar()

        for alvo in (item, rotulo):
            alvo.bind("<Button-1>", lambda _evento: comando())
            alvo.bind("<Enter>", lambda _evento: sobre(True))
            alvo.bind("<Leave>", lambda _evento: sobre(False))
        pintar()
        self._itens_menu[texto] = marcar
        return item

    def _marcar_menu(self, texto: str) -> None:
        for nome, marcar in self._itens_menu.items():
            marcar(nome == texto)

    def _focar_nfe(self) -> None:
        self._mostrar_frente(False)
        if not self._modo_cte:
            self.entrada_arquivo.focus_set()

    def _abrir_cte(self) -> None:
        self._mostrar_frente(True)

    def _mostrar_frente(self, cte: bool) -> None:
        alvo = "cte" if cte else "nfe"
        if cte == self._modo_cte and self._pagina_atual == alvo:
            if cte:
                self._painel_cte.focar()
            self._pintar_abas()
            return
        em_execucao = self.em_execucao or (
            self._painel_cte is not None and self._painel_cte.em_execucao
        )
        if em_execucao and cte != self._modo_cte:
            messagebox.showinfo(
                "Emissão em andamento",
                "Aguarde a emissão atual terminar antes de trocar entre NF-e e CT-e.",
            )
            return
        if cte and self._painel_cte is None:
            from cte_painel import PainelCTe

            self._painel_cte = PainelCTe(self.frame_cte, self, DADOS_DIR)
        trocou = cte != self._modo_cte
        self._modo_cte = cte
        self._exibir_frente_atual()
        if cte:
            if trocou:
                self._log("")
                self._log("=== Modo CT-e (TRANSREIS) ===")
            self._painel_cte.focar()
        elif trocou:
            self._log("")
            self._log("=== Modo NF-e (ESKIMO) ===")
        self._pintar_abas()

    def _exibir_frente_atual(self) -> None:
        self.frame_acompanhamento.pack_forget()
        self.area_form.pack_configure(fill="x", expand=False)
        self._aba_atual = "nova"
        self._pagina_atual = "cte" if self._modo_cte else "nfe"
        if self._modo_cte:
            self.frame_nfe.pack_forget()
            self.frame_cte.pack(fill="x")
            self._marcar_menu("Guia de CT-e")
            self.var_status.set(
                "Modo CT-e: informe o número, o XML ou o PDF do CT-e autorizado."
            )
        else:
            self.frame_cte.pack_forget()
            self.frame_nfe.pack(fill="x")
            self._marcar_menu("Nova guia")
            self.var_status.set("Modo NF-e: informe o Nº da NF-e ou selecione o XML.")

    def _mostrar_acompanhamento(self) -> None:
        self._abrir_aba_monitor()

    def _exibir_acompanhamento(self) -> None:
        self.frame_nfe.pack_forget()
        self.frame_cte.pack_forget()
        self.area_form.pack_configure(fill="both", expand=True)
        self.frame_acompanhamento.pack(fill="both", expand=True)
        self._aba_atual = "monitor"
        self._pagina_atual = "acompanhamento"
        self._marcar_menu("Guias em acompanhamento")
        self.var_status.set(
            "Guias em acompanhamento: o painel consulta o portal e entrega o PDF "
            "sozinho quando a guia fica pronta."
        )

    # ------------------------------------------------------------ abas
    def _montar_abas(self, pai: tk.Widget) -> None:
        barra = Quadro(pai, bg=FUNDO)
        # Com só "Nova guia" não há o que escolher: a barra fica oculta e só
        # aparece quando a aba de acompanhamento é aberta.
        self._barra_abas = barra
        self._aba_nova = self._criar_aba(
            barra, "Nova guia", lambda: self._selecionar_aba("nova")
        )
        self._aba_monitor = self._criar_aba(
            barra,
            "Guias em acompanhamento",
            self._abrir_aba_monitor,
            fechavel=True,
        )
        self._aba_monitor.pack_forget()
        self._aba_monitor_aberta = False
        self._aba_atual = "nova"
        Rotulo(
            barra,
            text="Emita a GNRE a partir da NF-e ou do CT-e autorizado.",
            bg=FUNDO,
            fg=TEXTO_SUAVE,
            font=(self.fonte, 8),
        ).pack(side="right", pady=5)
        barra.pack_forget()

    def _criar_aba(
        self, pai: tk.Widget, texto: str, comando, fechavel: bool = False
    ) -> Quadro:
        quadro = Quadro(
            pai,
            bg="#E7E8E9",
            highlightthickness=1,
            highlightbackground="#C9CACB",
            cursor="hand2",
        )
        quadro.pack(side="left", padx=(0, 2))
        quadro.rotulo = Rotulo(
            quadro,
            text=texto,
            bg="#E7E8E9",
            fg=TEXTO_SUAVE,
            font=(self.fonte, 9),
            cursor="hand2",
        )
        quadro.rotulo.pack(side="left", padx=(12, 12 if not fechavel else 6), pady=5)
        for alvo in (quadro, quadro.rotulo):
            alvo.bind("<Button-1>", lambda _evento: comando())
        quadro.fechar = None
        if fechavel:
            quadro.fechar = Rotulo(
                quadro,
                text="×",
                bg="#E7E8E9",
                fg=TEXTO_SUAVE,
                font=(self.fonte, 10),
                cursor="hand2",
            )
            quadro.fechar.pack(side="left", padx=(0, 8), pady=(1, 2))
            quadro.fechar.bind(
                "<Button-1>", lambda _evento: self._fechar_aba_monitor()
            )
        return quadro

    def _pintar_abas(self) -> None:
        for nome, quadro in (("nova", self._aba_nova), ("monitor", self._aba_monitor)):
            ativo = nome == self._aba_atual
            fundo = CARTAO if ativo else "#E7E8E9"
            quadro.configure(
                bg=fundo,
                highlightbackground=ACENTO if ativo else "#C9CACB",
            )
            quadro.rotulo.configure(
                bg=fundo,
                fg=ACENTO_ESCURO if ativo else TEXTO_SUAVE,
                font=(self.fonte, 9, "bold") if ativo else (self.fonte, 9),
            )
            if quadro.fechar is not None:
                quadro.fechar.configure(
                    bg=fundo, fg=ACENTO_ESCURO if ativo else TEXTO_SUAVE
                )

    def _selecionar_aba(self, nome: str) -> None:
        if nome == "monitor" and not self._aba_monitor_aberta:
            return
        if nome == "monitor":
            self._exibir_acompanhamento()
        else:
            self._exibir_frente_atual()
        self._pintar_abas()

    def _abrir_aba_monitor(self) -> None:
        if not self._aba_monitor_aberta:
            self._aba_monitor_aberta = True
            self._aba_monitor.pack(side="left", padx=(0, 2))
            self._barra_abas.pack(fill="x", pady=(0, 6), before=self.area_form)
        self._selecionar_aba("monitor")

    def _fechar_aba_monitor(self) -> None:
        self._aba_monitor_aberta = False
        self._aba_monitor.pack_forget()
        self._barra_abas.pack_forget()
        if self._aba_atual == "monitor":
            self._selecionar_aba("nova")
        self._atualizar_resumo_guias()

    def _atualizar_resumo_guias(self) -> None:
        if self.painel_guias is None:
            return
        total = len(self.painel_guias.acompanhamentos)
        prontas = sum(
            1 for item in self.painel_guias.acompanhamentos.values() if item.pronta
        )
        if total:
            texto = f"{total} guia(s)"
            if prontas:
                texto += f" · {prontas} pronta(s)"
        else:
            texto = "nenhuma guia no momento"
        self._lbl_painel_guias.configure(text=texto)
        titulo_aba = "Guias em acompanhamento"
        if total:
            titulo_aba += f" ({total})"
        self._aba_monitor.rotulo.configure(text=titulo_aba)

    def _abrir_pasta_guias(self) -> None:
        try:
            pasta = self._pasta_guias()
            os.startfile(str(pasta))
        except OSError as erro:
            messagebox.showerror("Erro", f"Não foi possível abrir a pasta: {erro}")

    def _escolher_pasta_guias(self) -> None:
        em_execucao = self.em_execucao or (
            self._painel_cte is not None and self._painel_cte.em_execucao
        )
        if em_execucao:
            messagebox.showinfo(
                "Emissão em andamento",
                "Aguarde a emissão atual terminar antes de trocar a pasta das guias.",
            )
            return
        atual = self._pasta_guias()
        escolhida = filedialog.askdirectory(
            parent=self.root,
            title="Escolher onde salvar os PDFs das guias",
            initialdir=str(atual),
            mustexist=True,
        )
        if not escolhida:
            return
        nova = Path(escolhida).resolve()
        lotes = self._pasta_lotes().resolve()
        if nova == lotes:
            messagebox.showwarning(
                "Escolher pasta das guias",
                "A pasta das guias não pode ser a mesma dos XMLs de lote "
                f"({lotes}).\n\nEscolha outra pasta para os PDFs.",
            )
            return
        try:
            nova.mkdir(parents=True, exist_ok=True)
        except OSError as erro:
            messagebox.showerror(
                "Escolher pasta das guias",
                f"Não foi possível usar a pasta: {erro}",
            )
            return
        try:
            bruto = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if not isinstance(bruto, dict):
                bruto = {}
        except (OSError, ValueError):
            bruto = {}
        bruto["pasta_guias"] = str(nova)
        try:
            CONFIG_PATH.write_text(
                json.dumps(bruto, ensure_ascii=False, indent=4) + "\n",
                encoding="utf-8",
            )
        except OSError as erro:
            messagebox.showerror(
                "Escolher pasta das guias",
                f"Não foi possível gravar a configuração: {erro}",
            )
            return
        if self.config is not None:
            self.config.pasta_guias = nova
        painel = self._painel_cte
        if painel is not None and painel.config is not None:
            painel.config.pasta_guias = nova
        self._log(f"Pasta das guias alterada para: {nova}")
        self.var_status.set(f"Pasta das guias: {nova}")

    def _abrir_pasta_config(self) -> None:
        try:
            DADOS_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(str(DADOS_DIR))
        except OSError as erro:
            messagebox.showerror("Erro", f"Não foi possível abrir a pasta: {erro}")

    # ------------------------------------------------------------------
    # atualização interna pelo GitHub
    # ------------------------------------------------------------------

    def _checagem_inicial(self) -> None:
        # No código-fonte não há troca automática; a checagem é só do .exe.
        if not getattr(sys, "frozen", False):
            return

        def tarefa() -> None:
            try:
                from atualizador import ErroAtualizacao, comparar_versoes, consultar_ultima
            except Exception:
                return
            try:
                info = consultar_ultima()
            except ErroAtualizacao:
                return
            except Exception:
                return
            if comparar_versoes(info.versao, VERSAO) > 0:
                self.fila.put(("atualizacao_disponivel", info))

        threading.Thread(target=tarefa, daemon=True).start()

    def _verificar_atualizacao(self) -> None:
        from atualizador import ErroAtualizacao, consultar_ultima

        self.var_status.set("Consultando a última versão no GitHub...")
        self._log("Atualização: consultando a última versão publicada no GitHub.")

        def tarefa() -> None:
            try:
                info = consultar_ultima()
            except ErroAtualizacao as erro:
                self.fila.put(("atualizacao_erro", str(erro)))
                return
            except Exception as erro:  # rede/proxy inesperados
                self.fila.put(("atualizacao_erro", f"Falha inesperada: {erro}"))
                return
            self.fila.put(("atualizacao_consulta", info))

        threading.Thread(target=tarefa, daemon=True).start()

    def _avaliar_atualizacao(self, info) -> None:
        from atualizador import ErroAtualizacao, baixar, comparar_versoes

        if comparar_versoes(info.versao, VERSAO) <= 0:
            self.var_status.set(f"Atualização: v{VERSAO} é a versão mais recente.")
            self._log(f"Atualização: v{VERSAO} é a versão mais recente publicada.")
            messagebox.showinfo(
                "Atualização", f"Você já está na versão mais recente (v{VERSAO})."
            )
            return

        notas = (info.notas or "").strip()
        if len(notas) > 900:
            notas = notas[:900].rstrip() + "..."
        texto = f"Nova versão disponível: v{info.versao} (instalada: v{VERSAO})."
        if notas:
            texto += f"\n\n{notas}"
        texto += (
            "\n\nBaixar e instalar agora?\n"
            "O programa fecha, aplica a atualização e reabre sozinho. "
            "A configuração em Documentos\\ConfGNRE-Faturamento é mantida."
        )
        self._log(f"Atualização: v{info.versao} disponível (instalada v{VERSAO}).")
        if not messagebox.askyesno("Atualização", texto):
            self.var_status.set("Atualização adiada.")
            self._log(f"Atualização v{info.versao} adiada pelo usuário.")
            return

        self.var_status.set(f"Baixando a versão {info.versao}...")
        self._log(
            f"Atualização: baixando v{info.versao} "
            f"({info.tamanho / 1048576:.0f} MB) do GitHub."
        )
        ultimo = {"porcento": -1}

        def progresso(recebido: int, total: int) -> None:
            porcento = int(recebido * 100 / total) if total else 0
            if porcento != ultimo["porcento"]:
                ultimo["porcento"] = porcento
                self.fila.put(("atualizacao_progresso", porcento))

        def tarefa() -> None:
            try:
                caminho = baixar(info, progresso=progresso)
            except ErroAtualizacao as erro:
                self.fila.put(("atualizacao_erro", str(erro)))
                return
            except Exception as erro:
                self.fila.put(("atualizacao_erro", f"Falha inesperada no download: {erro}"))
                return
            self.fila.put(("atualizacao_baixada", (info, caminho)))

        threading.Thread(target=tarefa, daemon=True).start()

    def _instalar_atualizacao(self, info, caminho) -> None:
        from atualizador import ErroAtualizacao, instalar

        if not getattr(sys, "frozen", False):
            self.var_status.set("Atualização baixada; instalação manual no código-fonte.")
            self._log(f"Atualização v{info.versao} baixada em {caminho}.")
            messagebox.showinfo(
                "Atualização",
                f"A versão {info.versao} foi baixada em:\n{caminho}\n\n"
                "Como o app está rodando do código-fonte, a troca automática não se aplica.",
            )
            return
        if not messagebox.askyesno(
            "Atualização",
            f"A versão {info.versao} foi baixada e conferida.\n\n"
            "Fechar o programa agora para instalar? Ele reabre sozinho.",
        ):
            self.var_status.set("Atualização baixada; aplicada ao fechar.")
            self._log(f"Atualização v{info.versao} baixada; aplicação adiada.")
            return
        try:
            instalador = instalar(caminho, tipo=info.tipo)
        except ErroAtualizacao as erro:
            self.var_status.set("Falha ao preparar a atualização.")
            self._log(f"ERRO na atualização: {erro}")
            messagebox.showerror("Atualização", str(erro))
            return
        self.var_status.set(f"Instalando a versão {info.versao}...")
        self._log(
            f"Atualização: aplicando v{info.versao} ({instalador.name}). "
            "O programa vai fechar e reabrir já atualizado."
        )
        self.root.after(700, self.root.destroy)

    def _abrir_ajuda(self) -> None:
        DialogoAjuda(self.root, self)

    def _alternar_portal_visivel(self) -> None:
        self._portal_visivel = not self._portal_visivel
        estado = "visível" if self._portal_visivel else "oculto"
        self._log(
            f"Portal estadual: navegador {estado}. "
            "Se o portal pedir captcha, o navegador abre sozinho para você resolver."
        )
        self.var_status.set(f"Navegador do portal: {estado}.")

    def _instalar_navegador_portal(self) -> None:
        try:
            from portal_go import instalar_navegador, navegador_instalado
        except Exception as erro:
            messagebox.showerror("Portal", f"O robô do portal não está disponível: {erro}")
            return
        try:
            from bypassguia.navegador import (
                firefox_oficial,
                instalado as bypass_instalado,
                instalar as bypass_instalar,
            )
        except Exception:
            bypass_instalado = None
            bypass_instalar = None
            firefox_oficial = None

        chrom_ok = navegador_instalado()
        fox_ok = bool(
            firefox_oficial() if firefox_oficial is not None else False
        ) or (bypass_instalado("firefox") if bypass_instalado is not None else False)
        if chrom_ok and (fox_ok or bypass_instalar is None):
            messagebox.showinfo(
                "Navegador do portal",
                "Os navegadores do robô já estão instalados nesta máquina "
                "(portais estaduais e site nacional do GNRE).",
            )
            return
        if not messagebox.askyesno(
            "Navegador do portal",
            "Baixar agora os navegadores do robô (portais estaduais GO, SP, ES e PR "
            "e site nacional do GNRE)?\n\n"
            "É feito uma única vez por máquina.",
        ):
            return
        self._log("Portal: baixando o navegador do robô...")

        def _baixar() -> None:
            try:
                if not chrom_ok:
                    instalar_navegador(
                        lambda mensagem: self.fila.put(("log", mensagem))
                    )
                if not fox_ok and bypass_instalar is not None:
                    bypass_instalar(
                        "firefox",
                        log=lambda mensagem: self.fila.put(("log", mensagem)),
                    )
            except Exception as erro:
                self.fila.put(("log", f"ERRO: {erro}"))

        threading.Thread(target=_baixar, daemon=True).start()

    def _cartao(
        self,
        pai: tk.Widget,
        titulo: str = "",
        legenda: str = "",
        expande: bool = False,
    ) -> tk.Frame:
        borda = Quadro(pai, bg=BORDA)
        borda.pack(fill="both" if expande else "x", expand=expande, pady=(0, 6))
        miolo = Quadro(borda, bg=CARTAO)
        miolo.pack(fill="both", expand=True, padx=1, pady=1)
        if titulo:
            cabecalho = Quadro(miolo, bg=CARTAO)
            cabecalho.pack(fill="x", padx=12, pady=(7, 5))
            Rotulo(
                cabecalho,
                text=titulo,
                bg=CARTAO,
                fg=TEXTO,
                font=(self.fonte, 9, "bold"),
            ).pack(side="left")
            if legenda:
                Rotulo(
                    cabecalho,
                    text=legenda,
                    bg=CARTAO,
                    fg=TEXTO_SUAVE,
                    font=(self.fonte, 8),
                ).pack(side="right")
            Quadro(miolo, bg="#E7E8E9", height=1).pack(fill="x")
        conteudo = Quadro(miolo, bg=CARTAO)
        conteudo.pack(fill="both", expand=True, padx=12, pady=(6, 7))
        return conteudo

    def _campo(
        self,
        pai: tk.Widget,
        coluna: int,
        legenda: str,
        variavel: tk.StringVar,
        largura: int,
    ) -> ttk.Entry:
        caixa = Quadro(pai, bg=CARTAO)
        caixa.grid(row=0, column=coluna, sticky="w", padx=(0, 22))
        ttk.Label(caixa, text=legenda, style="Legenda.TLabel").pack(anchor="w")
        entrada = ttk.Entry(
            caixa,
            textvariable=variavel,
            width=largura,
            style="Leitura.TEntry",
            state="readonly",
        )
        entrada.pack(anchor="w", pady=(3, 0))
        return entrada

    def _pintar_status(self) -> None:
        texto = self.var_status.get()
        baixo = texto.lower()
        if any(
            palavra in baixo
            for palavra in (
                "divergen",
                "não pague",
                "reprovad",
                "falha",
                "erro",
                "rejeit",
                "invalid",
            )
        ):
            cor = PERIGO
        elif any(
            palavra in baixo
            for palavra in (
                "aguard",
                "indispon",
                "recebido",
                "processando",
                "consultando",
                "pendênc",
                "pendenc",
            )
        ):
            cor = ALERTA
        elif "conclu" in baixo:
            cor = SUCESSO
        else:
            cor = TEXTO_SUAVE
        self.lbl_status.configure(text=f"●  {texto}", fg=cor)

    # ------------------------------------------------------------------
    # contexto (configuração e certificado)
    # ------------------------------------------------------------------

    def _carregar_contexto(self) -> None:
        try:
            self.config = carregar_config(CONFIG_PATH, tolerar_sem_senha=True)
        except Exception as erro:
            self.config = None
            self._log(f"ERRO na configuração: {erro}")
            self.lbl_certificado.configure(
                text="Configuração inválida (config.json)", fg=PERIGO
            )
            self.lbl_cert_ponto.configure(fg=PERIGO)
            self._bloquear("Corrija o config.json ou atualize o certificado.")
            return
        if self.config.schemas_dir is not None and not Path(
            self.config.schemas_dir
        ).is_dir():
            # No EXE os schemas viajam dentro do pacote (sys._MEIPASS).
            embutidos = RECURSOS / "schemas_gnre"
            if embutidos.is_dir():
                self.config.schemas_dir = embutidos

        self.var_ambiente.set(self.config.ambiente)
        try:
            self.certificado = carregar_certificado(self.config.caminho_pfx, self.config.senha)
        except Exception as erro:
            self.certificado = None
            self._log(f"ERRO no certificado: {erro}")
            self.lbl_certificado.configure(
                text="Não foi possível carregar o certificado "
                "(use 'Certificado digital')",
                fg=PERIGO,
            )
            self.lbl_cert_ponto.configure(fg=PERIGO)
            self._bloquear("Atualize o certificado para começar.")
            return

        cert = self.certificado
        texto = (
            f"{cert.razao_social}\n"
            f"CNPJ {cert.cnpj} · até {cert.validade:%d/%m/%Y}"
        )
        if cert.avisos:
            texto += "\nATENÇÃO: " + " ".join(cert.avisos)
            self.lbl_certificado.configure(text=texto, fg=ALERTA)
            self.lbl_cert_ponto.configure(fg=ALERTA)
        else:
            self.lbl_certificado.configure(text=texto, fg=TEXTO_SUAVE)
            self.lbl_cert_ponto.configure(fg=SUCESSO)
        for aviso in cert.avisos:
            self._log(f"AVISO: {aviso}")
        if not self.em_execucao:
            self.btn_emitir.configure(state="normal")
        self.var_status.set("Pronto. Informe o Nº da NF-e (Edocs) ou selecione o XML.")

    def _atualizar_certificado(self) -> None:
        DialogoCertificado(self.root, self)

    def _bloquear(self, motivo: str) -> None:
        self.btn_emitir.configure(state="disabled")
        self.var_status.set(motivo)

    # ------------------------------------------------------------------
    # ações
    # ------------------------------------------------------------------

    def _caminhos_selecionados(self) -> list[str]:
        if self.arquivos:
            return list(self.arquivos)
        caminho = self.var_arquivo.get().strip().strip('"')
        return [caminho] if caminho else []

    def _resetar_selecao(self) -> None:
        self.entrada_arquivo.configure(state="normal")
        self.arquivos = []
        self.arquivos_lidos = {}
        self.dados = None
        self.arquivo_lido = None
        self.resultado = None
        self.pdf_path = None
        self.var_arquivo.set("")
        self.var_uf.set("")
        self.var_vencimento.set(vencimento_padrao().strftime("%d/%m/%Y"))
        self.var_pagamento.set(date.today().strftime("%d/%m/%Y"))
        self.var_valor_st.set("—")
        self.var_valor_fcp.set("—")
        self.entrada_uf.configure(state="readonly")
        self._atualizar_selecao()

    def _modo_varias(self) -> bool:
        return self.var_modo.get() == "varias"

    def _mudar_modo(self) -> None:
        self._resetar_selecao()
        if self._modo_varias():
            self.var_status.set("Modo várias GNRE: selecione XMLs do mesmo estado.")
        else:
            self.var_status.set("Modo GNRE única: selecione um XML da NF-e.")

    def _fonte_edocs(self) -> bool:
        try:
            return self.abas_nfe.index("current") == 0
        except tk.TclError:
            return False

    def _fonte_aba(self) -> str:
        return "edocs" if self._fonte_edocs() else "xml"

    def _mudar_fonte(self, _evento=None) -> None:
        fonte = self._fonte_aba()
        if fonte == self._fonte_atual:
            return
        self._fonte_atual = fonte
        self.arquivos = []
        self.arquivos_lidos = {}
        self.dados = None
        self.arquivo_lido = None
        self.var_arquivo.set("")
        self.var_uf.set("")
        self.entrada_arquivo.configure(state="normal")
        self._atualizar_selecao()
        if fonte == "edocs":
            self.var_status.set(
                "Informe o Nº da NF-e e clique em 'Buscar e baixar' "
                "(Edocs, empresa 01 - ESKIMO)."
            )
        else:
            self.var_status.set("Selecione o XML da NF-e.")

    # ------------------------------------------------------------------
    # Edocs (NF-e pelo portal Senior)
    # ------------------------------------------------------------------

    def _conta_edocs(self) -> dict | None:
        return edocs.carregar_conta(DADOS_DIR, (EDOCS_CONTA_ALTERNATIVA,))

    def _atualizar_status_edocs(self) -> None:
        conta = self._conta_edocs()
        if conta is None:
            self.lbl_edocs.configure(
                text="Conta do Edocs não encontrada — menu → Conta do Edocs.",
                foreground=ALERTA,
            )
            return
        externa = Path(conta["arquivo"]).parent != DADOS_DIR
        origem = " (conta do app de transporte)" if externa else ""
        self.lbl_edocs.configure(
            text=f"Empresa {edocs.EMPRESA_PADRAO} · conta {conta['usuario']}{origem}",
            foreground=TEXTO_SUAVE,
        )

    def _configurar_edocs(self) -> None:
        DialogoEdocs(self.root, self)

    def _buscar_edocs(self) -> None:
        if self._buscando_edocs:
            return
        numero = somente_digitos(self.var_numero_nfe.get())
        if not numero:
            messagebox.showwarning("Aviso", "Informe o Nº da NF-e.")
            self.entrada_numero_nfe.focus_set()
            return
        conta = self._conta_edocs()
        if conta is None:
            messagebox.showerror(
                "Edocs",
                "Conta do portal Edocs não encontrada.\n"
                "Salve o usuário e a senha no menu → Conta do Edocs.",
            )
            return
        self._buscando_edocs = True
        self.btn_buscar_edocs.configure(state="disabled")
        self.var_status.set("Consultando o Edocs...")
        self._log("")
        self._log(f"=== Buscando a NF-e {numero} no Edocs ===")
        threading.Thread(
            target=self._executar_busca_edocs,
            args=(conta, numero),
            daemon=True,
        ).start()

    def _executar_busca_edocs(self, conta: dict, numero: str) -> None:
        try:
            with edocs.PortalEdocs(
                conta, log=lambda mensagem: self.fila.put(("log", mensagem))
            ) as portal:
                _, caminho = portal.obter(numero, DADOS_DIR / "xmls")
            self.fila.put(("edocs_fim", ([str(caminho)], "")))
        except Exception as erro:
            self.fila.put(("edocs_fim", ([], f"NF-e {numero}: {erro}")))

    def _edocs_baixado(self, resultado: tuple[list[str], str]) -> None:
        caminhos, falhas = resultado
        self._buscando_edocs = False
        self.btn_buscar_edocs.configure(state="normal")
        if falhas:
            messagebox.showwarning("Edocs", falhas)
        if not caminhos:
            self.var_status.set("Nenhum XML foi baixado do Edocs.")
            return
        self.arquivos = caminhos
        self.var_arquivo.set("XML baixado do Edocs")
        self.entrada_arquivo.configure(state="readonly")
        self._ler_nfe(caminhos=caminhos)

    def _atualizar_selecao(self) -> None:
        self.btn_emitir.configure(
            text="Emitir guias" if self._modo_varias() else "Emitir guia"
        )

    def _abrir_lote(self) -> None:
        self.var_modo.set("varias")
        self._procurar()

    def _procurar(self) -> None:
        if self._modo_cte or self._aba_atual == "monitor":
            self._mostrar_frente(False)
            if self._modo_cte:
                return
        if self._modo_varias():
            arquivos = filedialog.askopenfilenames(
                title="Selecionar XMLs da NF-e (mesmo estado)",
                filetypes=[("Arquivos XML", "*.xml"), ("Todos os arquivos", "*.*")],
            )
        else:
            escolhido = filedialog.askopenfilename(
                title="Selecionar XML da NF-e",
                filetypes=[("Arquivos XML", "*.xml"), ("Todos os arquivos", "*.*")],
            )
            arquivos = (escolhido,) if escolhido else ()
        if not arquivos:
            return
        self._resetar_selecao()
        caminhos = [str(Path(arquivo).resolve()) for arquivo in arquivos]
        if len(caminhos) == 1:
            self.var_arquivo.set(caminhos[0])
            self._log(f"Arquivo selecionado: {caminhos[0]}")
            if self._modo_varias():
                self.var_status.set("Lendo a NF-e...")
                self._ler_nfe()
            else:
                self.var_status.set("Clique em 'Ler e conferir'.")
            return

        self.arquivos = caminhos
        self.var_arquivo.set(f"{len(caminhos)} XMLs selecionados")
        self.entrada_arquivo.configure(state="readonly")
        self._log(f"{len(caminhos)} arquivos selecionados:")
        for caminho in caminhos:
            self._log(f"- {caminho}")
        self.var_status.set("Lendo as NF-es...")
        self._ler_nfe()

    def _ler_nfe(self, caminhos: list[str] | None = None) -> None:
        if caminhos is None:
            caminhos = self._caminhos_selecionados()
        if not caminhos:
            if self._fonte_edocs():
                messagebox.showwarning(
                    "Aviso",
                    "Informe o Nº da NF-e e clique em 'Buscar e baixar'.",
                )
            else:
                messagebox.showwarning(
                    "Aviso", "Selecione um arquivo XML de NF-e válido."
                )
            return
        if self.config is None:
            messagebox.showerror("Erro", "Configuração inválida. Corrija o config.json.")
            return

        for caminho in caminhos:
            if not Path(caminho).exists():
                self.var_status.set("Arquivo não encontrado.")
                messagebox.showwarning(
                    "Aviso", f"Arquivo não encontrado:\n{caminho}"
                )
                return

        self.arquivos_lidos = {}
        self.dados = None
        self.arquivo_lido = None
        self.var_uf.set("")
        self._atualizar_selecao()

        lidos: dict[str, DadosNFe] = {}
        for caminho in caminhos:
            try:
                lidos[str(Path(caminho).resolve())] = ler_nfe_xml(caminho)
            except Exception as erro:
                self.var_status.set("Erro ao ler a NF-e.")
                messagebox.showerror(
                    "Erro ao ler a NF-e",
                    f"{Path(caminho).name}\n\n{erro}",
                )
                self._log(f"ERRO ao ler a NF-e {caminho}: {erro}")
                return

        lote = self._modo_varias() or len(lidos) > 1
        ufs = {dados.uf_favorecida for dados in lidos.values() if dados.uf_favorecida}
        sem_uf = [caminho for caminho, dados in lidos.items() if not dados.uf_favorecida]

        if len(ufs) > 1:
            lista = ", ".join(sorted(ufs))
            self.var_status.set(f"XMLs de UFs diferentes ({lista}) — lote não carregado.")
            messagebox.showerror(
                "UFs diferentes",
                f"Os XMLs selecionados são de UFs diferentes ({lista}).\n"
                "Selecione apenas arquivos do mesmo estado para gerar o lote.",
            )
            self._log(f"ERRO: os XMLs do lote têm UFs diferentes: {lista}.")
            return
        if lote and sem_uf:
            nomes = "\n".join(f"- {Path(caminho).name}" for caminho in sem_uf)
            self.var_status.set("XML sem UF favorecida — lote não carregado.")
            messagebox.showerror(
                "UF não informada",
                "Estes XMLs não trazem a UF favorecida (ICMSOutraUF):\n"
                f"{nomes}\n\nO lote exige a UF definida em todos os arquivos. "
                "Emita esses arquivos individualmente e informe a UF.",
            )
            self._log("ERRO: o lote contém XML sem UF favorecida:")
            for caminho in sem_uf:
                self._log(f"- {Path(caminho).name}")
            return

        self.arquivos_lidos = lidos
        self.arquivo_lido, self.dados = next(iter(lidos.items()))
        uf_comum = next(iter(ufs), "")
        self.var_uf.set(uf_comum)
        venc = vencimento_padrao(uf_comum or None)
        self.var_vencimento.set(venc.strftime("%d/%m/%Y"))
        self.var_pagamento.set(date.today().strftime("%d/%m/%Y"))
        if lote:
            total_st = sum(getattr(d, "valor_st", 0) or 0 for d in lidos.values())
            total_fcp = sum(getattr(d, "valor_fcp", 0) or 0 for d in lidos.values())
            self.var_valor_st.set(_reais(total_st))
            self.var_valor_fcp.set(_reais(total_fcp) if total_fcp else "—")
        else:
            self.var_valor_st.set(_reais(getattr(self.dados, "valor_st", None)))
            fcp = getattr(self.dados, "valor_fcp", None)
            self.var_valor_fcp.set(_reais(fcp) if fcp else "—")
        if uf_comum:
            self.entrada_uf.configure(state="readonly")
        else:
            self.entrada_uf.configure(state="normal")
            self.entrada_uf.focus_set()

        self._log("")
        if lote:
            if len(lidos) > 1:
                self._log(f"=== Lote de {len(lidos)} NF-es lidas (UF {uf_comum}) ===")
            else:
                self._log(f"=== NF-e lida (UF {uf_comum}) — modo lote ===")
            for caminho, dados in lidos.items():
                valor = f"{dados.valor_st_fcp:,.2f}".replace(",", "X")
                valor = valor.replace(".", ",").replace("X", ".")
                self._log(
                    f"- NF-e {dados.numero} (série {dados.serie}) | "
                    f"{Path(caminho).name} | R$ {valor} | "
                    f"{dados.uf_emitente} -> {dados.uf_destino}"
                )
                for aviso in dados.avisos:
                    self._log(f"  AVISO: {aviso}")
            self._log("Cada XML gera uma guia separada; a conferência é individual.")
        else:
            self._log("=== NF-e lida ===")
            for linha in self.dados.resumo().splitlines():
                self._log(linha)
            for aviso in self.dados.avisos:
                self._log(f"AVISO: {aviso}")

        if (
            not lote
            and self.certificado is not None
            and self.config is not None
            and not (
                portal_guia is not None
                and portal_guia.usa_portal(self.dados.uf_favorecida)
            )
        ):
            try:
                contribuinte = resolver_contribuinte(self.dados, self.certificado, self.config)
                self._log(
                    f"Contribuinte: {contribuinte.nome} | CNPJ {contribuinte.cnpj} | "
                    "CNPJ + endereço (sem IE na UF favorecida)"
                )
            except Exception as erro:
                self._log(f"AVISO: {erro}")

        if not lote and not self.dados.uf_favorecida:
            self._log(
                "AVISO: esta NF-e não trouxe ICMS-ST nem FCP. "
                "O campo UF favorecida foi liberado para preenchimento manual."
            )

        self._atualizar_selecao()
        if lote:
            if len(lidos) > 1:
                self.var_status.set(
                    f"{len(lidos)} NF-es lidas. Uma guia será gerada para cada XML."
                )
            else:
                self.var_status.set("NF-e lida. O modo lote gera uma guia para o XML.")
        else:
            self.var_status.set("NF-e lida. Confira os dados e escolha a ação.")

    def _emitir(self) -> None:
        if self.em_execucao:
            return
        caminhos = self._caminhos_selecionados()
        if not caminhos:
            if self._fonte_edocs():
                messagebox.showwarning(
                    "Aviso",
                    "Baixe o XML antes de emitir: informe o Nº da NF-e e clique "
                    "em 'Buscar e baixar'.",
                )
            else:
                messagebox.showwarning("Aviso", "Selecione o XML da NF-e.")
            return
        if self.config is None:
            messagebox.showerror("Erro", "Configuração inválida. Corrija o config.json.")
            return
        if self._modo_varias() or len(caminhos) > 1:
            self._emitir_lote(caminhos)
            return

        caminho = caminhos[0]
        if not Path(caminho).exists():
            messagebox.showwarning("Aviso", "Selecione o XML da NF-e.")
            return
        lido = (
            self.dados is not None
            and self.arquivo_lido == str(Path(caminho).resolve())
        )
        if not lido:
            # A rota (portal x GNRE) sai da UF do XML, nunca do que está na tela.
            try:
                self.dados = ler_nfe_xml(caminho)
                self.arquivo_lido = str(Path(caminho).resolve())
                lido = True
            except Exception as erro:
                self._log(
                    f"AVISO: a NF-e não pôde ser lida antes da emissão ({erro})."
                )
        uf: str | None = None
        if lido and not self.dados.uf_favorecida:
            uf = self.var_uf.get().strip().upper() or None
            if not uf:
                messagebox.showwarning(
                    "Aviso",
                    "Esta NF-e não informa a UF do destinatário.\n"
                    "Informe a UF no campo 'UF favorecida'.",
                )
                return
        elif lido:
            self.var_uf.set(self.dados.uf_favorecida)

        uf_efetiva = (self.dados.uf_favorecida if lido else None) or uf
        via_portal = bool(portal_guia and portal_guia.usa_portal(uf_efetiva))
        if self.certificado is None and not via_portal:
            messagebox.showerror(
                "Erro",
                "Certificado digital inválido. Carregue o A1 para emitir pela GNRE.",
            )
            return

        vencimento: str | None = None
        if lido or uf:
            uf_calendario = (self.dados.uf_favorecida if lido else None) or uf
            venc = vencimento_padrao(uf_calendario)
            vencimento = venc.isoformat()
            self.var_vencimento.set(venc.strftime("%d/%m/%Y"))
        hoje = date.today()
        pagamento = hoje.isoformat()
        self.var_pagamento.set(hoje.strftime("%d/%m/%Y"))
        ambiente = self.var_ambiente.get()

        if ambiente == "1":
            if not messagebox.askyesno(
                "Emitir em produção",
                "A guia será emitida de verdade em PRODUÇÃO e gerará um débito fiscal.\n\n"
                "Confirma a emissão?",
            ):
                return
        elif via_portal:
            if not messagebox.askyesno(
                "Emitir no portal do estado",
                f"{uf_efetiva} não usa a GNRE. O DARE será gerado no portal do "
                "estado (emissão real, sem ambiente de teste).\n\n"
                "Confirma a emissão?",
            ):
                return

        self.em_execucao = True
        self.resultado = None
        self.pdf_path = None
        self._pdf_retry_id += 1
        self.btn_emitir.configure(state="disabled")
        self._limpar_log()
        self.var_status.set("Emitindo guia...")

        self._log(
            f"NF-e: {caminho}\n"
            f"UF favorecida: {uf_efetiva or 'automática'} | "
            f"Via: {'portal do estado (GO)' if via_portal else 'GNRE'} | Ambiente: "
            f"{'portal do estado (produção)' if via_portal else ('produção' if ambiente == '1' else 'homologação')}"
        )

        thread = threading.Thread(
            target=self._executar,
            args=(
                caminho,
                True,
                uf_efetiva or None,
                vencimento or None,
                pagamento or None,
                ambiente,
            ),
            daemon=True,
        )
        thread.start()

    def _executar(
        self,
        caminho: str,
        emitir: bool,
        uf: str | None,
        vencimento: str | None,
        pagamento: str | None,
        ambiente: str,
    ) -> None:
        inicio = time.monotonic()
        try:
            dados = self.dados
            if dados is None or self.arquivo_lido != str(Path(caminho).resolve()):
                try:
                    dados = ler_nfe_xml(caminho)
                except Exception:
                    dados = self.dados
            uf_efetiva = (dados.uf_favorecida if dados is not None else None) or uf
            if portal_guia is not None and portal_guia.usa_portal(uf_efetiva):
                resultado = portal_guia.emitir(
                    caminho,
                    dados=dados,
                    log=lambda mensagem: self.fila.put(("log", mensagem)),
                    visivel=self._portal_visivel,
                    saida_dir=self._pasta_guias(),
                )
            elif (uf_efetiva or "").strip().upper() in ("SP", "ES", "GO"):
                raise RuntimeError(
                    f"A UF {uf_efetiva} só pode ser emitida pelo portal e o robô "
                    "do portal não carregou nesta execução. Nada foi enviado à GNRE."
                )
            else:
                resultado = emitir_guia(
                    caminho,
                    config=self.config,
                    ambiente=ambiente,
                    emitir=emitir,
                    gerar_pdf=True,
                    consultar_regras=True,
                    uf_favorecida=uf,
                    data_vencimento=vencimento,
                    data_pagamento=pagamento,
                    aguardar_segundos=30,
                    entregar_ao_painel=bool(emitir),
                    log=lambda mensagem: self.fila.put(("log", mensagem)),
                    ao_receber=lambda recibo: self.fila.put(("recibo", recibo)),
                )
        except Exception as erro:
            self.fila.put(("erro", f"{type(erro).__name__}: {erro}"))
        else:
            if ambiente == "1" and emitir:
                resultado = self._tentar_site_em_falha(
                    caminho, dados, resultado, origem="nfe"
                )
            setattr(resultado, "_inicio_emissao", inicio)
            self.fila.put(("fim", resultado))

    def _emitir_lote(self, caminhos: list[str]) -> None:
        faltando = [caminho for caminho in caminhos if caminho not in self.arquivos_lidos]
        if faltando:
            messagebox.showinfo(
                "Leia os XMLs",
                "Clique em 'Ler e conferir' para validar o lote antes de emitir.",
            )
            return
        dados = [self.arquivos_lidos[caminho] for caminho in caminhos]
        ufs = {item.uf_favorecida for item in dados}
        if len(ufs) != 1 or not next(iter(ufs)):
            messagebox.showerror(
                "UFs diferentes",
                "O lote precisa de XMLs do mesmo estado, todos com UF definida.",
            )
            return
        uf = next(iter(ufs))
        venc = vencimento_padrao(uf)
        hoje = date.today()
        self.var_uf.set(uf)
        self.var_vencimento.set(venc.strftime("%d/%m/%Y"))
        self.var_pagamento.set(hoje.strftime("%d/%m/%Y"))
        ambiente = self.var_ambiente.get()
        total_guias = len(caminhos)
        plural = "s" if total_guias > 1 else ""

        if ambiente == "1":
            if not messagebox.askyesno(
                "Emitir lote em produção",
                f"{total_guias} guia{plural} {'serão emitidas' if plural else 'será emitida'} "
                "de verdade em PRODUÇÃO e gerará débitos fiscais.\n\nConfirma a emissão?",
            ):
                return

        self.em_execucao = True
        self.resultado = None
        self.pdf_path = None
        self._pdf_retry_id += 1
        self.btn_emitir.configure(state="disabled")
        self._limpar_log()
        self.var_status.set(
            f"Emitindo {total_guias} guia{plural}..."
        )
        self._log(
            f"Lote: {total_guias} NF-e{plural} | UF {uf} | Ambiente "
            f"{'produção' if ambiente == '1' else 'homologação'}\n"
            "Ao final da emissão você escolhe onde salvar os PDFs."
        )

        thread = threading.Thread(
            target=self._executar_lote,
            args=(
                caminhos,
                dict(self.arquivos_lidos),
                uf,
                venc.isoformat(),
                hoje.isoformat(),
                ambiente,
            ),
            daemon=True,
        )
        thread.start()

    def _executar_lote(
        self,
        caminhos: list[str],
        lidos: dict[str, DadosNFe],
        uf: str,
        vencimento: str,
        pagamento: str,
        ambiente: str,
    ) -> None:
        total = len(caminhos)
        resumo: list[dict] = []
        via_portal = portal_guia is not None and portal_guia.usa_portal(uf)
        try:
            if via_portal:
                for indice, caminho in enumerate(caminhos, 1):
                    item = self._item_do_lote(indice, caminho, lidos)
                    self.fila.put(("log", ""))
                    self.fila.put(
                        ("log", f"=== NF-e {indice}/{total}: {Path(caminho).name} ===")
                    )
                    self.fila.put(("lote_etapa", (indice, total)))
                    try:
                        resultado = portal_guia.emitir(
                            caminho,
                            dados=lidos.get(caminho),
                            log=lambda mensagem: self.fila.put(("log", mensagem)),
                            visivel=self._portal_visivel,
                            saida_dir=self._pasta_guias(),
                        )
                        item["resultado"] = resultado
                        self._classificar_item(item, resultado)
                    except Exception as erro:
                        item["tipo"] = "falha"
                        item["mensagem"] = f"{type(erro).__name__}: {erro}"
                        self.fila.put(("log", f"ERRO: {item['mensagem']}"))
                    resumo.append(item)
                return
            try:
                certificado = carregar_certificado(
                    self.config.caminho_pfx, self.config.senha
                )
            except Exception as erro:
                mensagem = f"{type(erro).__name__}: {erro}"
                self.fila.put(("log", f"ERRO: {mensagem}"))
                for indice, caminho in enumerate(caminhos, 1):
                    item = self._item_do_lote(indice, caminho, lidos)
                    item["mensagem"] = mensagem
                    resumo.append(item)
                return
            for aviso in certificado.avisos:
                self.fila.put(("log", f"AVISO: {aviso}"))
            # Um único cliente para o lote inteiro: o certificado é carregado
            # uma vez e o TLS fica aquecido entre uma NF-e e outra.
            with ClienteGNRE(
                certificado,
                ambiente=ambiente,
                timeout=self.config.timeout,
                verificar_ssl=self.config.verificar_ssl,
                log=lambda mensagem: self.fila.put(("log", mensagem)),
            ) as cliente:
                for indice, caminho in enumerate(caminhos, 1):
                    item = self._item_do_lote(indice, caminho, lidos)
                    self.fila.put(("log", ""))
                    self.fila.put(
                        ("log", f"=== NF-e {indice}/{total}: {Path(caminho).name} ===")
                    )
                    self.fila.put(("lote_etapa", (indice, total)))
                    inicio_item = time.monotonic()
                    try:
                        resultado = emitir_guia(
                            caminho,
                            config=self.config,
                            ambiente=ambiente,
                            emitir=True,
                            gerar_pdf=True,
                            consultar_regras=True,
                            uf_favorecida=uf,
                            data_vencimento=vencimento,
                            data_pagamento=pagamento,
                            aguardar_segundos=30,
                            entregar_ao_painel=True,
                            log=lambda mensagem: self.fila.put(("log", mensagem)),
                            ao_receber=lambda recibo, i=indice: self.fila.put(
                                ("recibo_lote", (i, total, recibo))
                            ),
                            cert=certificado,
                            cliente=cliente,
                        )
                        if ambiente == "1":
                            resultado = self._tentar_site_em_falha(
                                caminho,
                                lidos.get(caminho),
                                resultado,
                                origem="nfe",
                            )
                        setattr(resultado, "_inicio_emissao", inicio_item)
                        item["resultado"] = resultado
                        self._classificar_item(item, resultado)
                    except Exception as erro:
                        item["tipo"] = "falha"
                        item["mensagem"] = f"{type(erro).__name__}: {erro}"
                        self.fila.put(("log", f"ERRO: {item['mensagem']}"))
                    resumo.append(item)
        finally:
            self.fila.put(("lote_fim", resumo))

    def _item_do_lote(
        self, indice: int, caminho: str, lidos: dict[str, DadosNFe]
    ) -> dict:
        dados = lidos.get(caminho)
        return {
            "indice": indice,
            "caminho": caminho,
            "numero": (dados.numero if dados else "") or Path(caminho).stem,
            "tipo": "falha",
            "resultado": None,
            "destino": None,
            "mensagem": "",
        }

    def _classificar_item(self, item: dict, resultado: ResultadoEmissao) -> None:
        if resultado.guia_divergente:
            item["tipo"] = "divergente"
            item["mensagem"] = "; ".join(resultado.divergencias)
            self.fila.put(
                ("log", "ERRO: guia divergente — NÃO PAGUE. Nenhum PDF foi gerado.")
            )
            return
        if resultado.pdf_path:
            item["tipo"] = "ok"
            item["pdf_origem"] = str(resultado.pdf_path)
            self.fila.put(
                ("log", f"Guia {item['numero']} emitida; PDF pronto para salvar.")
            )
            return
        guias = self._guias_processadas(resultado)
        if guias:
            item["tipo"] = "sem_pdf"
            item["mensagem"] = self._detalhe_guias(guias).replace("\n", " | ")
            self.fila.put(
                (
                    "log",
                    f"AVISO: guia {item['numero']} emitida sem PDF do portal; "
                    "pague pela linha digitável.",
                )
            )
            return
        if resultado.uf_indisponivel:
            item["tipo"] = "uf"
            item["mensagem"] = " ".join(resultado.mensagens) or "UF indisponível."
            self.fila.put(("log", f"ERRO: guia {item['numero']} — UF indisponível."))
            return
        if resultado.numero_recibo:
            codigo_lote = str((resultado.situacao or {}).get("codigo") or "")
            if codigo_lote in {"402", "403"}:
                item["tipo"] = "falha"
                item["mensagem"] = (
                    " ".join(resultado.mensagens) or "Guia rejeitada pelo portal."
                )
                self.fila.put(
                    (
                        "log",
                        f"ERRO: guia {item['numero']} não emitida — rejeitada pelo "
                        f"portal (recibo {resultado.numero_recibo}).",
                    )
                )
                return
            item["tipo"] = "pendente"
            item["mensagem"] = f"recibo {resultado.numero_recibo}"
            self.fila.put(
                (
                    "log",
                    f"AVISO: guia {item['numero']} ainda em processamento "
                    f"(recibo {resultado.numero_recibo}).",
                )
            )
            return
        item["tipo"] = "falha"
        item["mensagem"] = " ".join(resultado.mensagens) or "Falha não detalhada."
        self.fila.put(("log", f"ERRO: {item['mensagem']}"))

    def _salvar_pdf_no_lote(
        self, resultado: ResultadoEmissao, pasta: Path
    ) -> tuple[Path | None, str]:
        origem = Path(resultado.pdf_path) if resultado.pdf_path else None
        if origem is None or not origem.exists():
            return None, "PDF não encontrado"
        destino = self._destino_livre(pasta, self._nome_pdf(resultado))
        try:
            shutil.copy2(origem, destino)
        except OSError as erro:
            return None, str(erro)
        return destino, ""

    def _destino_livre(self, pasta: Path, nome: str) -> Path:
        destino = pasta / nome
        contador = 2
        while destino.exists():
            destino = pasta / f"{Path(nome).stem} ({contador}){Path(nome).suffix}"
            contador += 1
        return destino

    def _salvar_pdfs_do_lote(self, itens: list[dict]) -> None:
        total = len(itens)
        plural = "s" if total > 1 else ""
        inicial = self._pasta_guias()
        pasta = filedialog.askdirectory(
            parent=self.root,
            title=f"Salvar {'as' if plural else 'a'} guia{plural} em PDF",
            initialdir=str(inicial),
            mustexist=True,
        )
        if not pasta:
            for item in itens:
                item["destino"] = item.get("pdf_origem") or ""
                self._log(
                    f"Salvamento cancelado; o PDF da NF-e {item['numero']} continua em "
                    f"{item['destino']}."
                )
            return
        for item in itens:
            resultado = item.get("resultado")
            if resultado is None:
                item["destino"] = item.get("pdf_origem") or ""
                continue
            destino, erro = self._salvar_pdf_no_lote(resultado, Path(pasta))
            item["destino"] = str(destino) if destino else (item.get("pdf_origem") or "")
            if destino:
                self._log(f"Guia {item['numero']}: PDF salvo em {destino}.")
            else:
                item["mensagem"] = erro
                self._log(
                    f"AVISO: guia {item['numero']} emitida, mas o PDF não foi copiado "
                    f"({erro}). Original em {item['destino']}."
                )

    # ------------------------------------------------------------------
    # fila e finalização
    # ------------------------------------------------------------------

    def _processar_fila(self) -> None:
        try:
            while True:
                tipo, dado = self.fila.get_nowait()
                if tipo == "log":
                    self._log(dado)
                elif tipo == "recibo":
                    self.var_status.set(
                        f"Lote recebido — recibo {dado}. Consultando o processamento..."
                    )
                    self._log(
                        f">>> Recibo {dado} — guarde este número. "
                        "Se precisar retomar depois, clique de novo em 'Emitir guia' "
                        "com a mesma NF-e: o app consulta esse recibo no portal e não reenvia o lote."
                    )
                elif tipo == "lote_etapa":
                    indice, total = dado
                    self._lote_info = (indice, total)
                    self.var_status.set(f"Emitindo guia {indice} de {total}...")
                elif tipo == "recibo_lote":
                    indice, total, recibo = dado
                    self.var_status.set(
                        f"Guia {indice}/{total}: lote recebido (recibo {recibo}). "
                        "Consultando..."
                    )
                    self._log(f">>> Recibo {recibo} — guia {indice} de {total}.")
                elif tipo == "lote_fim":
                    self._finalizar_lote(dado)
                elif tipo == "edocs_fim":
                    self._edocs_baixado(dado)
                elif tipo == "erro":
                    self._finalizar_erro(dado)
                elif tipo == "fim":
                    self._finalizar(dado)
                elif tipo == "pdf_preparado":
                    self._pdf_preparado(*dado)
                elif tipo == "atualizacao_consulta":
                    self._avaliar_atualizacao(dado)
                elif tipo == "atualizacao_disponivel":
                    self.var_status.set(f"Nova versão v{dado.versao} disponível.")
                    self._log(
                        f"Atualização: versão v{dado.versao} publicada no GitHub."
                    )
                    self._avaliar_atualizacao(dado)
                elif tipo == "atualizacao_progresso":
                    self.var_status.set(f"Baixando a atualização: {dado}%")
                elif tipo == "atualizacao_baixada":
                    self._instalar_atualizacao(*dado)
                elif tipo == "atualizacao_erro":
                    self.var_status.set("Atualização: falha na consulta ou no download.")
                    self._log(f"ERRO na atualização: {dado}")
                    messagebox.showerror("Atualização", dado)
        except queue.Empty:
            pass
        self.root.after(120, self._processar_fila)

    def _guias_processadas(self, resultado: ResultadoEmissao) -> list[dict]:
        return [
            guia
            for guia in resultado.guias
            if str(guia.get("codigo") or "") == "0"
        ]

    def _detalhe_guias(self, guias: list[dict]) -> str:
        linhas = []
        for guia in guias:
            numero = guia.get("numero") or ""
            linha = guia.get("linha_digitavel") or ""
            if numero:
                linhas.append(f"Guia: {numero}")
            if linha:
                linhas.append(f"Linha digitável: {linha}")
        return "\n".join(linhas)

    def _finalizar(self, resultado: ResultadoEmissao) -> None:
        self.resultado = resultado
        self._log("")
        self._log("=== Resultado ===")
        for linha in resultado.resumo().splitlines():
            self._log(linha)
        for aviso in resultado.avisos:
            self._log(f"AVISO: {aviso}")
        for mensagem in resultado.mensagens:
            self._log(f"- {mensagem}")
        if resultado.validacao:
            self._log("")
            for linha in resultado.validacao.get("linhas", [])[1:]:
                self._log(linha)

        guias = self._guias_processadas(resultado)
        if resultado.guia_divergente:
            self._quarentenar_pdf(resultado, "a guia divergiu da NF-e;")
            self.var_status.set("CONFERÊNCIA REPROVADA — não pague esta guia.")
            detalhe = [
                "A guia devolvida pelo portal NÃO confere com a NF-e e não deve ser paga.",
                "",
                *[f"- {linha}" for linha in resultado.divergencias],
            ]
            if resultado.numero_recibo:
                detalhe.append(f"\nRecibo do lote: {resultado.numero_recibo}")
            if resultado.retorno_path:
                detalhe.append(f"Retorno oficial: {resultado.retorno_path}")
            detalhe.append(
                "\nConfira o lote no portal GNRE antes de qualquer pagamento. "
                "Nenhum PDF foi gerado."
            )
            messagebox.showerror("Guia divergente — NÃO PAGUE", "\n".join(detalhe))
        elif resultado.sucesso and resultado.pdf_path:
            destino = self._entregar_pdf(resultado)
            if destino is None:
                self.var_status.set("Guia emitida, mas o PDF não foi encontrado.")
                self._log("AVISO: o PDF da guia não foi encontrado para entrega.")
            else:
                self.var_status.set(f"Guia pronta para pagamento: {destino.name}")
                self._abrir_pdf(destino)
                if resultado.pdf_local and resultado.numero_recibo:
                    self._retomar_pdf(resultado, silencioso=True)
        elif guias:
            self.var_status.set(
                "Guia emitida; o portal não entregou o PDF. Use a linha digitável."
            )
            detalhe = [
                "A guia foi processada pelo portal, mas o PDF não foi entregue agora.",
                "",
                self._detalhe_guias(guias),
            ]
            if resultado.numero_recibo:
                detalhe.append(f"\nRecibo do lote: {resultado.numero_recibo}")
            detalhe.append(
                "\nVocê já pode pagar com a linha digitável. O app gera o PDF com esses "
                "dados na hora e continua tentando o PDF oficial em segundo plano; a "
                "guia é entregue e aberta automaticamente."
            )
            faltantes = [m for m in resultado.mensagens if m]
            if faltantes:
                detalhe.append("\n" + "\n".join(faltantes))
            self._retomar_pdf(resultado)
            messagebox.showwarning(
                "Guia emitida — PDF indisponível no portal", "\n".join(detalhe)
            )
        elif resultado.uf_indisponivel:
            self.var_status.set("UF indisponível no portal; o lote pode ser reenviado.")
            detalhe = list(resultado.mensagens) or ["UF indisponível no portal GNRE."]
            if resultado.numero_recibo:
                detalhe.append(f"Recibo do lote: {resultado.numero_recibo}.")
            messagebox.showwarning(
                "GNRE não emitida — UF indisponível", "\n".join(detalhe)
            )
        elif (
            resultado.numero_recibo
            and resultado.situacao
            and str(resultado.situacao.get("codigo") or "") in {"402", "403"}
        ):
            codigo_rejeicao = str(resultado.situacao.get("codigo") or "")
            self.var_status.set(
                f"Guia não emitida — portal/UF rejeitou (recibo {resultado.numero_recibo})."
            )
            detalhe = [
                "Origem: PORTAL/UF — a guia foi rejeitada no processamento; "
                "não é problema de certificado."
            ]
            detalhe += list(resultado.mensagens) or ["O portal não emitiu a guia."]
            detalhe.append(f"\nRecibo do lote: {resultado.numero_recibo}.")
            if codigo_rejeicao == "403":
                self._log(
                    f">>> O portal rejeitou o lote (403, recibo {resultado.numero_recibo}). "
                    "O painel Guias em acompanhamento segue o recibo por até 4 horas "
                    "e emite pelo site do GNRE agora."
                )
                self._acompanhar_recibo(resultado)
                detalhe.append(
                    "O app segue acompanhando esse recibo por até 4 horas e emite "
                    "pelo site do GNRE agora, entregando o PDF sozinho. Se o erro "
                    "persistir, peça a liberação do lote ao portal."
                )
            else:
                detalhe.append(
                    "Esse recibo não gerou guia válida: não há guia para pagar nem para "
                    "baixar. Se os dados estiverem corretos, pode ser instabilidade do "
                    "portal — tente de novo mais tarde."
                )
            messagebox.showerror(
                "Guia não emitida — portal/UF rejeitou", "\n".join(detalhe)
            )
        elif (
            resultado.numero_recibo
            and resultado.situacao
            and str(resultado.situacao.get("codigo") or "") in {"100", "400", "401"}
        ):
            recibo = resultado.numero_recibo
            self.var_status.set(
                f"Lote recebido — recibo {recibo}. Acompanhe em Guias em acompanhamento."
            )
            self._log(
                f">>> Lote recebido (recibo {recibo}) e ainda em processamento. "
                "O painel Guias em acompanhamento segue o portal e entrega o PDF "
                "sozinho; você já pode emitir outra guia agora."
            )
            self._acompanhar_recibo(resultado)
        elif (
            resultado.numero_recibo
            and resultado.situacao
            and str(resultado.situacao.get("codigo") or "") == "404"
        ):
            recibo = resultado.numero_recibo
            self.var_status.set(
                f"Lote com erro no portal (recibo {recibo}). Emitindo pelo site do GNRE..."
            )
            self._log(
                f">>> O portal manteve o recibo {recibo} com erro de processamento "
                "(404 — é do portal, não do certificado). Nenhuma guia foi gerada "
                "ainda; o painel Guias em acompanhamento emite pelo site do GNRE "
                "agora e entrega o PDF sozinho."
            )
            self._acompanhar_recibo(resultado)
            detalhe = list(resultado.mensagens) or [
                "O portal não processou o lote (404)."
            ]
            detalhe.append(f"\nRecibo do lote: {recibo}.")
            detalhe.append(
                "Nenhuma guia foi gerada ainda. O app segue no painel Guias em "
                "acompanhamento: emite pelo site do GNRE agora e entrega o PDF "
                "sozinho. Se o site também não liberar, peça a liberação desse "
                "lote ao portal GNRE."
            )
            messagebox.showwarning("GNRE — lote com erro no portal", "\n".join(detalhe))
        elif resultado.numero_recibo and not (resultado.situacao or {}).get("codigo"):
            # Portal sem resposta (host HTML/fora): nenhum lote foi reenviado,
            # mas o recibo existe — o painel tenta de novo sozinho.
            recibo = resultado.numero_recibo
            self.var_status.set(
                f"Portal sem resposta — recibo {recibo} em acompanhamento."
            )
            self._log(
                f">>> O portal não respondeu sobre o recibo {recibo}; nada foi "
                "reenviado. O painel Guias em acompanhamento tenta de novo "
                "sozinho e entrega o PDF quando o portal voltar."
            )
            self._acompanhar_recibo(resultado)
        elif resultado.ambiente == "portal":
            self.var_status.set("O portal estadual não concluiu a emissão.")
            detalhe = list(resultado.mensagens) or ["Falha não detalhada no portal."]
            mensagem = "\n".join(detalhe)
            messagebox.showerror(
                "Emissão pelo portal estadual",
                mensagem
                + "\n\nO navegador do robô é oculto por padrão; se o portal pedir "
                "captcha, ele abre sozinho só com o quadro do desafio para você "
                "resolver.",
            )
        else:
            self.var_status.set("Falha na emissão. Veja o andamento.")
            detalhe = list(resultado.mensagens) or ["Falha não detalhada."]
            origem = resultado.falha_origem
            rotulos = {
                "portal": (
                    "PORTAL GNRE — instabilidade ou erro de processamento do portal "
                    "(não é o certificado)"
                ),
                "certificado": (
                    "CERTIFICADO — recibo de outro certificado ou certificado sem "
                    "habilitação"
                ),
                "dados": "DADOS DA NF-E/UF — confira os dados da NF-e e as regras da UF",
            }
            titulo = {
                "portal": "Falha na GNRE — portal",
                "certificado": "Falha na GNRE — certificado",
                "dados": "Falha na GNRE — dados",
            }.get(origem, "Falha na GNRE")
            if origem in rotulos:
                detalhe.insert(0, f"Origem: {rotulos[origem]}.\n")
            if resultado.numero_recibo:
                detalhe.append(
                    f"O lote já foi recebido pelo portal (recibo {resultado.numero_recibo}). "
                    "O app segue acompanhando o recibo no painel Guias em acompanhamento."
                )
                if origem == "portal":
                    # Falha do portal com recibo existente: nada a reenviar agora;
                    # o painel consulta sozinho e entrega o PDF quando liberar.
                    self._acompanhar_recibo(resultado)
            messagebox.showerror(titulo, "\n".join(detalhe))

        self.em_execucao = False
        self.btn_emitir.configure(state="normal")

    def _finalizar_lote(self, resumo: list[dict]) -> None:
        self.em_execucao = False
        self._lote_info = None
        self.btn_emitir.configure(state="normal")

        total = len(resumo)
        emitidas = [item for item in resumo if item["tipo"] == "ok"]
        if emitidas:
            self._salvar_pdfs_do_lote(emitidas)
        com_pdf = [item for item in emitidas if item["destino"]]
        sem_pdf = [
            item
            for item in resumo
            if item["tipo"] == "sem_pdf"
            or (item["tipo"] == "ok" and not item["destino"])
        ]
        divergentes = [item for item in resumo if item["tipo"] == "divergente"]
        pendentes = [item for item in resumo if item["tipo"] == "pendente"]
        indisponiveis = [item for item in resumo if item["tipo"] == "uf"]
        falhas = [item for item in resumo if item["tipo"] == "falha"]

        self._log("")
        self._log("=== Resumo do lote ===")
        rotulos = {
            "ok": "guia pronta",
            "sem_pdf": "emitida sem PDF",
            "divergente": "DIVERGENTE — NÃO PAGUE",
            "pendente": "em processamento",
            "uf": "UF indisponível",
            "falha": "falha",
        }
        for item in resumo:
            linha = f"NF-e {item['numero']}: {rotulos.get(item['tipo'], item['tipo'])}"
            if item["destino"]:
                linha += f" — {item['destino']}"
            elif item["mensagem"]:
                linha += f" — {item['mensagem']}"
            self._log(linha)

        plural_lote = "s" if total > 1 else ""
        plural_pdf = "s" if len(com_pdf) != 1 else ""
        linhas = [
            f"Lote de {total} NF-e{plural_lote}: "
            f"{len(com_pdf)} guia{plural_pdf} com PDF salvo."
        ]
        if com_pdf:
            linhas.append("")
            linhas.append("Guias geradas:")
            for item in com_pdf:
                linhas.append(f"- NF-e {item['numero']}: {item['destino']}")
        if sem_pdf:
            linhas.append("")
            linhas.append("Emitidas sem PDF salvo (pague pela linha digitável):")
            for item in sem_pdf:
                detalhe = item["mensagem"] or "PDF não copiado"
                linhas.append(f"- NF-e {item['numero']}: {detalhe}")
        if pendentes:
            linhas.append("")
            linhas.append("Ainda em processamento no portal:")
            for item in pendentes:
                linhas.append(f"- NF-e {item['numero']}: {item['mensagem']}")
                if item.get("resultado") is not None:
                    self._acompanhar_recibo(item["resultado"])
            linhas.append(
                "O painel Guias em acompanhamento segue esses recibos sozinho e "
                "salva/abre o PDF automaticamente quando o portal concluir."
            )
        if indisponiveis:
            linhas.append("")
            linhas.append("UF indisponível no portal:")
            for item in indisponiveis:
                linhas.append(f"- NF-e {item['numero']}: {item['mensagem']}")
        if falhas:
            linhas.append("")
            linhas.append("Falhas:")
            for item in falhas:
                linhas.append(f"- NF-e {item['numero']}: {item['mensagem']}")
        if divergentes:
            linhas.append("")
            linhas.append("DIVERGENTES — NÃO PAGUE:")
            for item in divergentes:
                linhas.append(f"- NF-e {item['numero']}: {item['mensagem']}")
            linhas.append(
                "Confira esses lotes no portal GNRE antes de qualquer pagamento. "
                "Nenhum PDF foi gerado para eles."
            )
        detalhe = "\n".join(linhas)

        if divergentes:
            self.var_status.set(
                f"Lote concluído: {len(divergentes)} guia(s) divergente(s) — NÃO PAGUE."
            )
            messagebox.showerror("Lote — guias divergentes: NÃO PAGUE", detalhe)
        elif falhas or indisponiveis:
            self.var_status.set(
                f"Lote com pendências: {len(com_pdf)} de {total} guia{plural_lote} com PDF."
            )
            messagebox.showerror("Lote concluído com pendências", detalhe)
        elif pendentes or sem_pdf:
            self.var_status.set(
                f"Lote com pendências: {len(com_pdf)} de {total} guia{plural_lote} com PDF."
            )
            messagebox.showwarning("Lote concluído com pendências", detalhe)
        else:
            self.var_status.set(
                f"Lote concluído: {len(com_pdf)} guia{plural_pdf} com PDF."
            )
            messagebox.showinfo("Lote concluído", detalhe)

    def _finalizar_erro(self, mensagem: str) -> None:
        self._log(f"ERRO: {mensagem}")
        self.var_status.set("Erro inesperado. Veja o andamento.")
        self.em_execucao = False
        self.btn_emitir.configure(state="normal")
        messagebox.showerror("Erro", mensagem)

    def _retomar_pdf(
        self, resultado: ResultadoEmissao, silencioso: bool = False
    ) -> None:
        """Tenta o PDF oficial em segundo plano quando o lote já está processado."""
        if not resultado.numero_recibo or self.config is None:
            return
        self._pdf_retry_id += 1
        meu_id = self._pdf_retry_id
        recibo = resultado.numero_recibo
        ambiente = resultado.ambiente
        ja_impressa = resultado.pdf_path is not None

        def trabalhar() -> None:
            for tentativa in range(1, 4):
                espera = 0 if (tentativa == 1 and not ja_impressa) else (
                    20 if silencioso else 45
                )
                if espera:
                    time.sleep(espera)
                if self._pdf_retry_id != meu_id:
                    return
                self.fila.put(
                    (
                        "log",
                        f"Buscando o PDF do recibo {recibo} em segundo plano "
                        f"(tentativa {tentativa}/3)...",
                    )
                )
                recuperacao = baixar_pdf_recibo(
                    recibo,
                    config=self.config,
                    ambiente=ambiente,
                    log=lambda mensagem: self.fila.put(("log", mensagem)),
                    municipio_nome=(
                        resultado.dados.emitente.municipio_nome
                        if resultado.dados and resultado.dados.emitente
                        else ""
                    ),
                    gerar_local=not silencioso,
                    cnpj_destino=(
                        resultado.dados.destinatario.cnpj
                        if resultado.dados and resultado.dados.destinatario
                        else ""
                    ),
                )
                if recuperacao.pdf_path and (
                    not recuperacao.pdf_local or not ja_impressa
                ):
                    self.fila.put(
                        (
                            "pdf_preparado",
                            (
                                meu_id,
                                resultado,
                                recuperacao.pdf_path,
                                recuperacao.validacao,
                                silencioso,
                            ),
                        )
                    )
                    return
            self.fila.put(
                (
                    "log",
                    "O portal continua sem entregar o PDF; a guia pode ser paga "
                    "pela linha digitável e o PDF pode ser buscado depois.",
                )
            )

        self._log("Tentando baixar o PDF em segundo plano (3 tentativas).")
        threading.Thread(target=trabalhar, daemon=True).start()

    def _pdf_preparado(
        self,
        meu_id: int,
        resultado: ResultadoEmissao,
        caminho: Path,
        validacao: dict | None = None,
        silencioso: bool = False,
    ) -> None:
        if meu_id != self._pdf_retry_id:
            return
        self._log(f"PDF obtido: {caminho}.")
        if validacao:
            resultado.validacao = validacao
            for linha in validacao.get("linhas", []):
                self._log(linha)
            if not validacao.get("ok", True):
                self._quarentenar_pdf(resultado, "a guia divergiu da NF-e;")
                self.var_status.set("CONFERÊNCIA REPROVADA — não pague esta guia.")
                messagebox.showerror(
                    "Guia divergente — NÃO PAGUE",
                    "\n".join(validacao.get("linhas", []))
                    + "\n\nRelatório: "
                    + str(validacao.get("relatorio") or "")
                    + (
                        f"\n\nO PDF foi retido como: {resultado.pdf_path}"
                        if resultado.pdf_path
                        else ""
                    ),
                )
                return
        if silencioso:
            alvo = Path(resultado.pdf_path) if resultado.pdf_path else None
            if (
                alvo
                and alvo.exists()
                and alvo.resolve() != Path(caminho).resolve()
            ):
                try:
                    shutil.copy2(caminho, alvo)
                    self._log(f"PDF oficial aplicado na guia entregue: {alvo}.")
                except OSError as erro:
                    self._log(
                        f"AVISO: PDF oficial disponível em {caminho}; não substituí "
                        f"{alvo} ({erro})."
                    )
            else:
                self._log(f"PDF oficial confirmado em {caminho}.")
            return
        resultado.pdf_path = caminho
        destino = self._entregar_pdf(resultado)
        if destino is None:
            return
        self.var_status.set(f"Guia pronta para pagamento: {destino.name}")
        self._abrir_pdf(destino)

    def _pasta_lotes(self) -> Path:
        pasta = (
            Path(self.config.pasta_saida)
            if self.config
            else DADOS_DIR / "lotes"
        )
        if not pasta.is_absolute():
            pasta = DADOS_DIR / pasta
        pasta.mkdir(parents=True, exist_ok=True)
        return pasta

    def _pasta_guias(self) -> Path:
        pasta = (
            Path(self.config.pasta_pdf)
            if self.config
            else DADOS_DIR / "guias"
        )
        if not pasta.is_absolute():
            pasta = DADOS_DIR / pasta
        pasta.mkdir(parents=True, exist_ok=True)
        return pasta

    # ------------------------------------------------------------------
    # site nacional do GNRE (fallback do WS) e acompanhamento
    # ------------------------------------------------------------------

    def _item_do_indice(self, chave: str, tolerante: bool = True) -> dict | None:
        if self.config is None or self.config.indice_guias is None or not chave:
            return None
        try:
            bruto = ler_indice_guias(self.config, tolerante=tolerante)
        except Exception:
            return None
        for ambiente in ("1", "2"):
            item = bruto.get(f"{ambiente}:{chave}")
            if isinstance(item, dict):
                return item
        return None

    def _site_em_curso_ativo(self, chave: str) -> bool:
        if not chave:
            return False
        with self._site_em_curso_lock:
            return chave in self._site_em_curso

    def _falha_transitoria(self, resultado: ResultadoEmissao) -> bool:
        """Falha que pode se resolver repetindo depois, sem emitir pelo site.

        O 429 nem chega ao serviço (o lote não existe), e um derrubamento do
        portal ou timeout deixa dúvida se o lote foi aceito — nos dois casos,
        acionar o robô do site agora pode criar uma guia dupla.
        """
        texto = " ".join(resultado.mensagens or [])
        if not texto:
            return False
        marcas = (
            "429",
            "limitou as requisições",
            "site do GNRE está fora do ar",
            "Falha de comunicação",
            "HTTP 502",
            "HTTP 503",
            "HTTP 504",
        )
        return any(marca in texto for marca in marcas)

    def _uf_diagnostico_valor(self, uf: str) -> tuple[str, str] | None:
        agora = time.monotonic()
        with self._uf_diagnostico_lock:
            guardado = self._uf_diagnostico.get(uf)
            if guardado is not None and guardado[0] > agora:
                return guardado[1]
        valor = None
        try:
            valor = disponibilidade_uf(uf, config=self.config, ambiente="1")
        except Exception:
            valor = None
        with self._uf_diagnostico_lock:
            self._uf_diagnostico[uf] = (agora + 90.0, valor)
        return valor

    def _registrar_diagnostico_uf(self, uf: str, registrar) -> None:
        """Status rápido da UF no portal, só para apontar onde está o problema."""
        if not uf:
            return
        valor = self._uf_diagnostico_valor(uf)
        if valor is None:
            registrar(
                f"Diagnóstico: a UF {uf} não informou disponibilidade no portal."
            )
            return
        comunicacao, requisicao = valor
        if comunicacao == "A" and requisicao == "A":
            registrar(
                f"Diagnóstico: UF {uf} comunicação A, requisição A — a UF está "
                "ok; o problema está no processamento do lote (WS) ou na geração."
            )
        else:
            registrar(
                f"Diagnóstico: UF {uf} comunicação {comunicacao or '?'}, "
                f"requisição {requisicao or '?'} — o problema está na UF; o "
                "site pode não gerar a guia enquanto ela estiver indisponível."
            )

    def _ac_caminho_site(self, resultado, origem: str = "nfe") -> str:
        """XML que o robô do site nacional usa: lote (NF-e) ou CT-e."""
        if resultado is None:
            return ""
        lote = getattr(resultado, "lote_path", None)
        dados = getattr(resultado, "dados", None)
        caminho = getattr(dados, "caminho", "") if dados is not None else ""
        if origem == "nfe":
            if lote and Path(str(lote)).exists():
                return str(lote)
            if caminho and Path(str(caminho)).exists():
                return str(caminho)
            return ""
        if caminho and Path(str(caminho)).exists():
            return str(caminho)
        if lote and Path(str(lote)).exists():
            return str(lote)
        return ""

    def _tentar_site_em_falha(
        self,
        caminho: str,
        dados,
        resultado: ResultadoEmissao,
        origem: str = "nfe",
    ) -> ResultadoEmissao:
        """Lote do WS morreu sem guia: emite pelo site nacional do GNRE."""
        if (
            resultado is None
            or resultado.ambiente == "portal"
            or resultado.sucesso
            or resultado.guia_divergente
        ):
            return resultado
        if getattr(resultado, "_site_tentado", False):
            return resultado
        if resultado.pdf_path or self._guias_processadas(resultado):
            return resultado
        if resultado.uf_indisponivel:
            return resultado
        registrar = lambda mensagem: self.fila.put(("log", mensagem))
        codigo = str((resultado.situacao or {}).get("codigo") or "")
        if codigo in {"100", "400", "401", "403", "603"}:
            # Pendente (100/400/401), guia invalidada no processamento (403)
            # ou recibo de outro certificado (603): o painel trata e aciona o
            # robô do site na hora. Emitir aqui poderia duplicar a guia.
            return resultado
        if codigo == "404":
            return resultado
        if self._falha_transitoria(resultado):
            # 429/portal fora do ar/queda de comunicação: repetir depois é
            # seguro e barato; emitir pelo site agora pode duplicar a guia.
            setattr(resultado, "_site_tentado", True)
            uf = str(getattr(dados, "uf_favorecida", "") or "")
            if not uf and resultado.dados is not None:
                uf = str(getattr(resultado.dados, "uf_favorecida", "") or "")
            self._registrar_diagnostico_uf(uf, registrar)
            registrar(
                "AVISO: o portal limitou ou não respondeu; nada foi emitido. "
                "Aguarde alguns segundos e clique em Emitir de novo — o app "
                "reaproveita o recibo, se o lote tiver sido aceito."
            )
            return resultado
        resumo = resultado.resumo_lote or {}
        if getattr(resultado, "numero_recibo", "") and not codigo:
            # O recibo existe, mas o portal não disse a situação (host fora,
            # página HTML de erro): o lote pode estar vivo; emitir pelo site
            # agora duplicaria a guia.
            setattr(resultado, "_site_tentado", True)
            registrar(
                f"AVISO: o recibo {resultado.numero_recibo} não respondeu; nada "
                "foi emitido. Aguarde alguns instantes e clique em Emitir de "
                "novo — o app consulta o mesmo recibo antes de reenviar."
            )
            return resultado
        caminho_site = self._ac_caminho_site(resultado, origem)
        if not caminho_site:
            registrar(
                "AVISO: não há XML de lote para o robô do site nacional; "
                "nada foi emitido pelo site."
            )
            return resultado
        detalhamento = resumo.get("detalhamento")
        if not detalhamento:
            itens_resumo = resumo.get("itens") or []
            if itens_resumo and isinstance(itens_resumo[0], dict):
                detalhamento = itens_resumo[0].get("detalhamento")
        site = self._emitir_pelo_site(
            caminho_site,
            dados,
            origem=origem,
            vencimento=resumo.get("data_vencimento"),
            pagamento=resumo.get("data_pagamento"),
            tipo_doc_origem=resumo.get("documento_tipo"),
            detalhamento=detalhamento,
        )
        setattr(resultado, "_site_tentado", True)
        if site is not None and site.sucesso and site.pdf_path:
            return site
        return resultado

    def _emitir_pelo_site(
        self,
        caminho: str,
        dados=None,
        origem: str = "nfe",
        vencimento=None,
        pagamento=None,
        liberar=None,
        tipo_doc_origem: str | None = None,
        detalhamento: str | None = None,
        cancelar=None,
    ) -> ResultadoEmissao | None:
        """Fallback do WS travado: site nacional do GNRE, válido para toda UF."""
        if portal_site is None:
            return None
        registrar = lambda mensagem: self.fila.put(("log", mensagem))
        doc = "NF-e" if origem == "nfe" else "CT-e"
        chave = str(getattr(dados, "chave", "") or "")
        if origem == "nfe" and chave:
            item = self._item_do_indice(chave)
            if item is not None:
                registrar(
                    "AVISO: esta NF-e já consta como emitida no histórico; "
                    "não vou emitir outra guia pelo site."
                )
                return None
        uf = (getattr(dados, "uf_favorecida", "") if dados is not None else "") or ""
        self._registrar_diagnostico_uf(uf, registrar)
        if liberar is not None:
            registrar(
                ">>> Robô do site iniciado em paralelo com o lote"
                + (f" (UF {uf})" if uf else "")
                + f" ({doc}); ele só emite se o lote travar ou falhar."
            )
        else:
            registrar(
                ">>> O lote do WS não devolveu o PDF"
                + (f" (UF {uf})" if uf else "")
                + f"; emitindo pelo site do GNRE agora ({doc})."
            )
        if chave:
            with self._site_em_curso_lock:
                self._site_em_curso[chave] = time.monotonic()
        try:
            resultado = portal_site.emitir(
                caminho,
                dados=dados,
                log=registrar,
                visivel=self._portal_visivel,
                saida_dir=self._pasta_guias(),
                vencimento=vencimento,
                pagamento=pagamento,
                liberar=liberar,
                tipo_doc_origem=tipo_doc_origem,
                detalhamento=detalhamento,
                cancelar=cancelar,
            )
        finally:
            if chave:
                with self._site_em_curso_lock:
                    self._site_em_curso.pop(chave, None)
        if resultado.sucesso and resultado.pdf_path:
            resultado.ambiente = "1"
            resultado.falha_origem = ""
            setattr(resultado, "origem_site", True)
            resultado.avisos.append(
                "Guia emitida pelo site do GNRE; o lote do WS foi abandonado "
                "(sem reenvio) para não duplicar a guia."
            )
            registrar(">>> Guia emitida pelo site; entregando o PDF.")
        elif callable(cancelar) and cancelar():
            registrar(">>> Guia do lote já entregue; robô do site encerrado sem emitir.")
        else:
            detalhe = " | ".join(resultado.mensagens) or "sem detalhe"
            registrar(f"AVISO: o site do GNRE não concluiu ({detalhe}).")
        return resultado

    def _acompanhar_recibo(
        self, resultado: ResultadoEmissao, origem: str = "nfe", host=None
    ) -> None:
        """Coloca o recibo no painel de acompanhamento (ou reaproveita o existente)."""
        recibo = resultado.numero_recibo or ""
        if not recibo:
            return
        existente = Acompanhamento._por_recibo.get(recibo)
        if existente is not None:
            self._mostrar_acompanhamento()
            self.painel_guias.selecionar(recibo)
            self._log(
                f"A guia do recibo {recibo} já está sendo acompanhada no painel."
            )
            return
        try:
            acompanhamento = Acompanhamento(host or self, resultado, origem)
        except Exception as erro:
            self._log(
                f"AVISO: não consegui criar o acompanhamento ({erro}); "
                "acompanhe o recibo pelo portal."
            )
            return
        try:
            self.painel_guias.adicionar(acompanhamento)
            self._mostrar_acompanhamento()
        except Exception as erro:
            # O acompanhamento já foi criado (thread ativa): não pode nascer um
            # segundo monitor para o mesmo recibo.
            self._log(
                f"AVISO: o painel não aceitou a linha ({erro}); a guia segue "
                "sendo acompanhada em segundo plano."
            )

    def _painel_guias_atualizado(self) -> None:
        self._atualizar_resumo_guias()

    def _notificar_guia(self, acompanhamento: Acompanhamento) -> None:
        """Abinha que sobe do rodapé quando a guia fica pronta."""
        antigo = getattr(self, "_aviso_guia", None)
        if antigo is not None and antigo.winfo_exists():
            antigo.destroy()
        caixa = Quadro(self.root, bg=SUCESSO)
        dentro = Quadro(caixa, bg="#FFFFFF")
        dentro.pack(fill="both", expand=True, padx=1, pady=1)
        texto = Quadro(dentro, bg="#FFFFFF")
        texto.pack(side="left", padx=(12, 10), pady=8)
        Rotulo(
            texto,
            text=f"Guia pronta — {acompanhamento.rotulo}",
            bg="#FFFFFF",
            fg=TEXTO,
            font=(self.fonte, 9, "bold"),
        ).pack(anchor="w")
        Rotulo(
            texto,
            text="PDF salvo na pasta das guias e aberto na tela.",
            bg="#FFFFFF",
            fg=TEXTO_SUAVE,
            font=(self.fonte, 8),
        ).pack(anchor="w")
        acoes = Quadro(dentro, bg="#FFFFFF")
        acoes.pack(side="right", padx=8)
        ttkb.Button(
            acoes,
            text="Abrir PDF",
            bootstyle="secondary-outline",
            command=lambda: self._abrir_pdf(acompanhamento.destino)
            if acompanhamento.destino is not None
            else None,
        ).pack(side="left", padx=(0, 6), pady=8)
        self._aviso_guia = caixa
        caixa.place(relx=1.0, rely=1.0, anchor="se", x=-16, y=96)

        def subir(passo: int = 0) -> None:
            if not caixa.winfo_exists():
                return
            valores = (64, 44, 28, 16, 6, -4, -12)
            caixa.place_configure(y=valores[passo])
            if passo + 1 < len(valores):
                caixa.after(30, lambda: subir(passo + 1))

        def sair(passo: int = 0) -> None:
            if not caixa.winfo_exists():
                return
            valores = (-12, 8, 32, 62, 96)
            caixa.place_configure(y=valores[passo])
            if passo + 1 < len(valores):
                caixa.after(25, lambda: sair(passo + 1))
            else:
                caixa.destroy()

        ttkb.Button(
            acoes,
            text="Fechar",
            bootstyle="secondary-outline",
            command=sair,
        ).pack(side="left", pady=8)
        caixa.after(120, subir)
        caixa.after(9000, sair)

    def _notificar_duplicada(
        self, rotulo: str, recibo: str, numeros: list[str]
    ) -> None:
        """Abinha vermelha: o WS concluiu o lote depois da guia do site."""
        antigo = getattr(self, "_aviso_duplicada", None)
        if antigo is not None and antigo.winfo_exists():
            antigo.destroy()
        caixa = Quadro(self.root, bg=PERIGO)
        dentro = Quadro(caixa, bg="#FFFFFF")
        dentro.pack(fill="both", expand=True, padx=1, pady=1)
        texto = Quadro(dentro, bg="#FFFFFF")
        texto.pack(side="left", padx=(12, 10), pady=8)
        Rotulo(
            texto,
            text=f"Guia duplicada no WS — {rotulo} — NÃO PAGUE",
            bg="#FFFFFF",
            fg=PERIGO,
            font=(self.fonte, 9, "bold"),
        ).pack(anchor="w")
        Rotulo(
            texto,
            text=(
                f"O WS concluiu o lote (recibo {recibo}) depois da guia do site "
                f"e criou {', '.join(numeros)}. Peça o cancelamento na SEFAZ."
            ),
            bg="#FFFFFF",
            fg=TEXTO_SUAVE,
            font=(self.fonte, 8),
        ).pack(anchor="w")
        acoes = Quadro(dentro, bg="#FFFFFF")
        acoes.pack(side="right", padx=8)
        self._aviso_duplicada = caixa
        caixa.place(relx=1.0, rely=1.0, anchor="se", x=-16, y=96)

        def subir(passo: int = 0) -> None:
            if not caixa.winfo_exists():
                return
            valores = (64, 44, 28, 16, 6, -4, -12)
            caixa.place_configure(y=valores[passo])
            if passo + 1 < len(valores):
                caixa.after(30, lambda: subir(passo + 1))

        def sair(passo: int = 0) -> None:
            if not caixa.winfo_exists():
                return
            valores = (-12, 8, 32, 62, 96)
            caixa.place_configure(y=valores[passo])
            if passo + 1 < len(valores):
                caixa.after(25, lambda: sair(passo + 1))
            else:
                caixa.destroy()

        ttkb.Button(
            acoes,
            text="Fechar",
            bootstyle="secondary-outline",
            command=sair,
        ).pack(pady=8)
        caixa.after(120, subir)
        caixa.after(20000, sair)

    # interface do host para o acompanhamento (NF-e e CT-e)

    def _ac_config(self):
        return self.config

    def _ac_config_path(self) -> Path:
        return CONFIG_PATH

    def _ac_emitir_pelo_site(self, origem, caminho, dados=None, **kwargs):
        return self._emitir_pelo_site(caminho, dados=dados, origem=origem, **kwargs)

    def _ac_entregar_pdf(self, resultado):
        return self._entregar_pdf(resultado)

    def _ac_retomar_pdf(self, resultado) -> None:
        self._retomar_pdf(resultado, silencioso=True)

    def _ac_abrir_pdf(self, caminho) -> None:
        self._abrir_pdf(caminho)

    def _ac_status(self, texto: str) -> None:
        self.var_status.set(texto)

    def _ac_log(self, mensagem: str) -> None:
        self._log(mensagem)

    def _ac_notificar_guia(self, acompanhamento) -> None:
        self._notificar_guia(acompanhamento)

    def _ac_notificar_duplicada(self, rotulo, recibo, numeros) -> None:
        self._notificar_duplicada(rotulo, recibo, numeros)

    def _ac_pdf_do_historico(self, origem: str, chave: str):
        if origem != "nfe":
            return None
        item = self._item_do_indice(chave)
        pdf = item.get("pdf") if item else None
        if pdf and Path(str(pdf)).exists():
            return Path(str(pdf))
        return None


    def _quarentenar_pdf(self, resultado: ResultadoEmissao, motivo: str) -> None:
        """Tira de circulação um PDF que não confere com a NF-e."""
        origem = Path(resultado.pdf_path) if resultado.pdf_path else None
        if origem is None or not origem.exists():
            return
        pasta = origem.parent / "diagnosticos"
        try:
            pasta.mkdir(parents=True, exist_ok=True)
            destino = (
                pasta
                / f"{time.strftime('%Y%m%d_%H%M%S')}_{origem.stem}_NAO_PAGUE.pdf"
            )
            shutil.move(str(origem), destino)
        except OSError as erro:
            self._log(f"AVISO: não consegui reter o PDF divergente ({erro}).")
            return
        resultado.pdf_path = destino
        self.pdf_path = destino
        self._log(f"ERRO: {motivo} PDF retido como NÃO PAGUE em {destino}.")

    def _entregar_pdf(self, resultado: ResultadoEmissao) -> Path | None:
        origem = Path(resultado.pdf_path) if resultado.pdf_path else None
        if origem is None or not origem.exists():
            self._log("AVISO: o PDF da guia não foi encontrado para entrega.")
            return None
        pasta = self._pasta_guias()
        nome = self._nome_pdf(resultado)
        candidato = pasta / nome
        if origem.resolve().parent == pasta.resolve() and origem.name == nome:
            destino = origem
        elif candidato.exists():
            destino = candidato
            try:
                shutil.copy2(origem, candidato)
            except OSError as erro:
                self._log(
                    f"AVISO: não foi possível atualizar {candidato} ({erro}); "
                    f"entregando {origem}."
                )
                destino = origem
        else:
            destino = self._destino_livre(pasta, nome)
            try:
                shutil.copy2(origem, destino)
            except OSError as erro:
                self._log(
                    f"AVISO: não foi possível copiar o PDF ({erro}); entregando {origem}."
                )
                destino = origem
        resultado.pdf_path = destino
        self.pdf_path = destino
        self._log(f"Guia pronta para pagamento: {destino}")
        return destino

    def _abrir_pdf(self, caminho: Path) -> None:
        try:
            os.startfile(str(caminho))
        except OSError as erro:
            self._log(f"AVISO: não foi possível abrir o PDF automaticamente ({erro}).")

    def _nome_pdf(self, resultado: ResultadoEmissao) -> str:
        uf = ""
        numero = ""
        if resultado.resumo_lote:
            uf = str(resultado.resumo_lote.get("uf_favorecida") or "")
        if resultado.dados:
            numero = resultado.dados.numero or ""
            uf = uf or (resultado.dados.uf_favorecida or "")
        if (not uf or not numero) and resultado.numero_recibo and self.config:
            uf_lote, numero_lote = detalhes_do_recibo(
                self.config.pasta_saida, resultado.numero_recibo
            )
            uf = uf or uf_lote
            numero = numero or numero_lote
        numero = numero_do_documento(numero)
        partes = ["Guia"]
        if uf:
            partes.append(uf)
        if numero:
            partes.append(f"NFE {numero}")
        if len(partes) == 1:
            partes.append(resultado.numero_recibo or "GNRE")
        nome = re.sub(r'[\\/:*?"<>|]', "", " - ".join(partes))
        return nome + ".pdf"

    def _fechar(self) -> None:
        if self.em_execucao and not messagebox.askyesno(
            "Sair", "Há uma emissão em andamento. Deseja fechar mesmo assim?"
        ):
            return
        self._salvar_estado_janela()
        self.root.destroy()

    # ------------------------------------------------------------------
    # log
    # ------------------------------------------------------------------

    def _tag_do_log(self, mensagem: str) -> str:
        texto = mensagem.strip()
        baixo = texto.lower()
        if texto.startswith(">>>"):
            return "recibo"
        if texto.startswith("="):
            return "titulo"
        if texto.startswith("ERRO") or "falha" in baixo:
            return "erro"
        if texto.startswith("AVISO"):
            return "aviso"
        if baixo.startswith("pdf:") or any(
            chave in baixo
            for chave in (
                "pdf salvo",
                "pdf obtido",
                "pdf da guia gravado",
                "processamento concluído",
                "certificado atualizado",
            )
        ):
            return "ok"
        return "info"

    def _log(self, mensagem: str) -> None:
        self.txt_log.configure(state="normal")
        if mensagem.strip():
            tag = self._tag_do_log(mensagem)
            for indice, parte in enumerate(mensagem.splitlines()):
                if indice == 0:
                    self.txt_log.insert("end", f"{datetime.now():%H:%M}", "hora")
                    self.txt_log.insert("end", "   ")
                else:
                    self.txt_log.insert("end", " " * 8)
                self.txt_log.insert("end", parte + "\n", tag)
        else:
            self.txt_log.insert("end", "\n", "espaco")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")
        try:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 5_000_000:
                os.replace(LOG_PATH, LOG_PATH.with_name(LOG_PATH.name + ".1"))
            with LOG_PATH.open("a", encoding="utf-8") as arquivo:
                arquivo.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {mensagem}\n")
        except OSError:
            pass

    def _limpar_log(self) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")


class DialogoCertificado(Janela):
    """Atualiza o PFX e grava a senha protegida pelo Windows (DPAPI)."""

    def __init__(self, master: tk.Tk, app: "AppGNRE"):
        super().__init__(master)
        self.app = app
        self.title("Atualizar certificado digital")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        self.var_pfx = tk.StringVar(
            value=str(app.config.caminho_pfx) if app.config else ""
        )
        self.var_senha = tk.StringVar()
        self.var_mostrar = tk.BooleanVar(value=False)

        self.configure(bg=CARTAO)
        Quadro(self, bg=ACENTO, height=3).pack(fill="x", side="top")
        moldura = ttk.Frame(self, padding=18)
        moldura.pack(fill="both", expand=True)

        ttk.Label(
            moldura,
            text="Atualizar certificado digital",
            style="Secao.TLabel",
            font=(app.fonte, 13, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            moldura,
            text="Selecione o novo e-CNPJ (A1) e informe a senha.",
            style="Legenda.TLabel",
        ).pack(anchor="w", pady=(2, 12))

        ttk.Label(moldura, text="ARQUIVO .PFX / .P12", style="Legenda.TLabel").pack(
            anchor="w"
        )
        frame_pfx = ttk.Frame(moldura)
        frame_pfx.pack(fill="x", pady=(3, 0))
        ttk.Entry(
            frame_pfx, textvariable=self.var_pfx, width=62, style="Campo.TEntry"
        ).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttkb.Button(
            frame_pfx,
            text="Procurar",
            bootstyle="secondary",
            command=self._escolher,
        ).pack(side="left")

        ttk.Label(moldura, text="SENHA DO CERTIFICADO", style="Legenda.TLabel").pack(
            anchor="w", pady=(12, 0)
        )
        frame_senha = ttk.Frame(moldura)
        frame_senha.pack(fill="x", pady=(3, 0))
        self.entrada_senha = ttk.Entry(
            frame_senha,
            textvariable=self.var_senha,
            show="*",
            width=32,
            style="Campo.TEntry",
        )
        self.entrada_senha.pack(side="left")
        ttkb.Checkbutton(
            frame_senha,
            text="Mostrar",
            variable=self.var_mostrar,
            bootstyle="primary",
            command=self._alternar_senha,
        ).pack(side="left", padx=(10, 0))

        ttk.Label(
            moldura,
            text="A senha fica protegida pelo Windows (DPAPI), nunca em texto puro.",
            style="Legenda.TLabel",
        ).pack(anchor="w", pady=(10, 0))

        botoes = ttk.Frame(moldura)
        botoes.pack(fill="x", pady=(16, 0))
        ttkb.Button(
            botoes,
            text="Cancelar",
            bootstyle="secondary",
            command=self.destroy,
        ).pack(side="right")
        ttk.Button(
            botoes,
            text="Validar e salvar",
            style="Acao.TButton",
            command=self._salvar,
        ).pack(side="right", padx=(0, 8))

        self.bind("<Return>", lambda _evento: self._salvar())
        self.bind("<Escape>", lambda _evento: self.destroy())
        self.entrada_senha.focus_set()

        self.update_idletasks()
        largura = self.winfo_width()
        altura = self.winfo_height()
        x = master.winfo_rootx() + max(0, (master.winfo_width() - largura) // 2)
        y = master.winfo_rooty() + max(0, (master.winfo_height() - altura) // 3)
        self.geometry(f"+{x}+{y}")

    def _alternar_senha(self) -> None:
        self.entrada_senha.configure(show="" if self.var_mostrar.get() else "*")

    def _escolher(self) -> None:
        arquivo = filedialog.askopenfilename(
            parent=self,
            title="Selecionar certificado e-CNPJ",
            filetypes=[
                ("Certificado digital", "*.pfx *.p12"),
                ("Todos os arquivos", "*.*"),
            ],
        )
        if arquivo:
            self.var_pfx.set(arquivo)

    def _salvar(self) -> None:
        caminho = self.var_pfx.get().strip().strip('"')
        senha = self.var_senha.get()
        if not caminho or not Path(caminho).exists():
            messagebox.showwarning(
                "Aviso", "Selecione um arquivo .pfx/.p12 válido.", parent=self
            )
            return
        if not senha:
            messagebox.showwarning(
                "Aviso", "Informe a senha do certificado.", parent=self
            )
            self.entrada_senha.focus_set()
            return

        try:
            cert = carregar_certificado(caminho, senha)
        except Exception as erro:
            messagebox.showerror("Certificado inválido", str(erro), parent=self)
            return

        origem = Path(caminho).resolve()
        destino = (DADOS_DIR / origem.name).resolve()
        if origem != destino:
            try:
                shutil.copy2(origem, destino)
                caminho = str(destino)
            except OSError as erro:
                messagebox.showerror(
                    "Erro ao copiar",
                    f"Não foi possível guardar o certificado em {DADOS_DIR}: {erro}",
                    parent=self,
                )
                return

        try:
            salvar_certificado_config(CONFIG_PATH, caminho, senha)
        except Exception as erro:
            messagebox.showerror("Erro ao salvar", str(erro), parent=self)
            return

        self.destroy()
        self.app._carregar_contexto()
        self.app._log(
            f"Certificado atualizado: {cert.razao_social} | CNPJ {cert.cnpj} | "
            f"válido até {cert.validade:%d/%m/%Y}"
        )
        detalhe = (
            "Certificado salvo com sucesso.\n\n"
            f"{cert.razao_social}\nCNPJ {cert.cnpj}\n"
            f"Válido até {cert.validade:%d/%m/%Y}"
        )
        if cert.avisos:
            detalhe += "\n\nATENÇÃO:\n" + "\n".join(cert.avisos)
        messagebox.showinfo("Certificado atualizado", detalhe, parent=self.app.root)


class DialogoEdocs(Janela):
    """Conta do portal Edocs usada para baixar o XML da NF-e pelo número."""

    def __init__(self, master: tk.Tk, app: "AppGNRE"):
        super().__init__(master)
        self.app = app
        self.title("Conta do portal Edocs")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        conta = app._conta_edocs() or {}
        self.var_url = tk.StringVar(value=conta.get("url") or edocs.URL_PADRAO)
        self.var_usuario = tk.StringVar(value=conta.get("usuario") or "")
        self.var_senha = tk.StringVar()
        self.var_mostrar = tk.BooleanVar(value=False)

        self.configure(bg=CARTAO)
        Quadro(self, bg=ACENTO, height=3).pack(fill="x", side="top")
        moldura = ttk.Frame(self, padding=18)
        moldura.pack(fill="both", expand=True)

        ttk.Label(
            moldura,
            text="Conta do portal Edocs",
            style="Secao.TLabel",
            font=(app.fonte, 13, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            moldura,
            text="Usada para buscar a NF-e pelo número e baixar o XML.",
            style="Legenda.TLabel",
        ).pack(anchor="w", pady=(2, 12))

        ttk.Label(moldura, text="ENDEREÇO DO PORTAL", style="Legenda.TLabel").pack(
            anchor="w"
        )
        ttk.Entry(
            moldura, textvariable=self.var_url, width=48, style="Campo.TEntry"
        ).pack(anchor="w", pady=(3, 0), fill="x")

        ttk.Label(moldura, text="USUÁRIO", style="Legenda.TLabel").pack(
            anchor="w", pady=(10, 0)
        )
        self.entrada_usuario = ttk.Entry(
            moldura, textvariable=self.var_usuario, width=32, style="Campo.TEntry"
        )
        self.entrada_usuario.pack(anchor="w", pady=(3, 0))

        ttk.Label(moldura, text="SENHA", style="Legenda.TLabel").pack(
            anchor="w", pady=(10, 0)
        )
        frame_senha = ttk.Frame(moldura)
        frame_senha.pack(anchor="w", pady=(3, 0), fill="x")
        self.entrada_senha = ttk.Entry(
            frame_senha,
            textvariable=self.var_senha,
            show="*",
            width=32,
            style="Campo.TEntry",
        )
        self.entrada_senha.pack(side="left")
        ttkb.Checkbutton(
            frame_senha,
            text="Mostrar",
            variable=self.var_mostrar,
            bootstyle="primary",
            command=self._alternar_senha,
        ).pack(side="left", padx=(10, 0))

        ttk.Label(
            moldura,
            text=(
                "A senha fica protegida pelo Windows (DPAPI).\n"
                f"A busca usa sempre a empresa {edocs.EMPRESA_PADRAO} (01)."
            ),
            style="Legenda.TLabel",
        ).pack(anchor="w", pady=(10, 0))

        botoes = ttk.Frame(moldura)
        botoes.pack(fill="x", pady=(16, 0))
        ttkb.Button(
            botoes,
            text="Cancelar",
            bootstyle="secondary",
            command=self.destroy,
        ).pack(side="right")
        ttk.Button(
            botoes,
            text="Testar e salvar",
            style="Acao.TButton",
            command=self._salvar,
        ).pack(side="right", padx=(0, 8))

        self.bind("<Return>", lambda _evento: self._salvar())
        self.bind("<Escape>", lambda _evento: self.destroy())
        (self.entrada_senha if self.var_usuario.get() else self.entrada_usuario).focus_set()

        self.update_idletasks()
        largura = self.winfo_width()
        altura = self.winfo_height()
        x = master.winfo_rootx() + max(0, (master.winfo_width() - largura) // 2)
        y = master.winfo_rooty() + max(0, (master.winfo_height() - altura) // 3)
        self.geometry(f"+{x}+{y}")

    def _alternar_senha(self) -> None:
        self.entrada_senha.configure(show="" if self.var_mostrar.get() else "*")

    def _salvar(self) -> None:
        usuario = self.var_usuario.get().strip()
        senha = self.var_senha.get()
        url = self.var_url.get().strip() or edocs.URL_PADRAO
        if not usuario:
            messagebox.showwarning("Aviso", "Informe o usuário do Edocs.", parent=self)
            self.entrada_usuario.focus_set()
            return
        if not senha:
            messagebox.showwarning("Aviso", "Informe a senha do Edocs.", parent=self)
            self.entrada_senha.focus_set()
            return

        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            with edocs.PortalEdocs({"url": url, "usuario": usuario, "senha": senha}) as portal:
                empresa = portal.empresa
        except Exception as erro:
            self.configure(cursor="")
            messagebox.showerror("Edocs", f"Não foi possível entrar:\n\n{erro}", parent=self)
            return
        self.configure(cursor="")

        try:
            edocs.salvar_conta(DADOS_DIR, usuario, senha, url)
        except Exception as erro:
            messagebox.showerror("Erro ao salvar", str(erro), parent=self)
            return

        self.destroy()
        self.app._atualizar_status_edocs()
        self.app._log(f"Edocs: conta {usuario} salva (empresa {empresa}).")
        messagebox.showinfo(
            "Edocs",
            f"Conta validada e salva.\n\nEmpresa: {empresa}",
            parent=self.app.root,
        )


class DialogoAjuda(Janela):
    """Explica o que é necessário e como emitir cada guia."""

    CONTEUDO: tuple[tuple[str, str], ...] = (
        ("h", "Antes de começar"),
        ("b", "1. Certificado digital (menu Certificado digital)"),
        (
            "i",
            "Tenha o e-CNPJ A1 no formato .pfx ou .p12 e a senha. O app valida o "
            "certificado e guarda a senha protegida pelo Windows (DPAPI), nunca em "
            "texto puro. Sem certificado não é possível emitir pela GNRE.",
        ),
        ("b", "2. Conta do portal Edocs (menu Conta do Edocs)"),
        (
            "i",
            "Usuário e senha do portal Senior Edocs. É por essa conta que o app "
            "busca a NF-e pelo número (empresa 01 - ESKIMO) e o CT-e da TRANSREIS. "
            "A conta é testada antes de salvar.",
        ),
        ("b", "3. Pasta de configuração"),
        (
            "i",
            "O app usa a pasta Documentos\\ConfGNRE-Faturamento (menu Pasta de "
            "configuração), onde ficam config.json, regras, XMLs baixados e as guias. "
            "Não apague nem mova essa pasta: o instalador e as atualizações usam "
            "sempre o mesmo lugar.",
        ),
        ("h", "NF-e — ICMS-ST e FCP"),
        (
            "i",
            "Aba Nº da NF-e (padrão): digite só o número da nota, sem série, e "
            "clique em Buscar e baixar. O XML autorizado é baixado do Edocs.",
        ),
        (
            "i",
            "Aba XML: selecione o XML autorizado salvo no computador e clique em "
            "Ler e conferir.",
        ),
        (
            "i",
            "Confira UF favorecida, Valor de ST, FCP e vencimento. Em Goiás a guia "
            "sai no portal ARR (ICMS-ST e FCP separados); nas demais UFs sai pela GNRE.",
        ),
        (
            "i",
            "Gerar várias GNRE ou Lote de XMLs: selecione vários XMLs do mesmo "
            "estado; cada nota gera uma guia.",
        ),
        ("h", "CT-e — TRANSREIS (menu Guia de CT-e)"),
        (
            "i",
            "A frente muda para o modo do transportador. Informe o número do CT-e "
            "(busca no Edocs TRANSREIS), o XML autorizado ou o PDF do DACTE.",
        ),
        (
            "i",
            "O XML é buscado primeiro na distribuição da SEFAZ e, quando não está "
            "disponível, no portal Edocs.",
        ),
        (
            "i",
            "Gerar GNRE única emite a guia do CT-e da lista; Gerar várias GNRE "
            "emite uma guia por CT-e do mesmo estado.",
        ),
        (
            "i",
            "SP, ES e PR são emitidos no portal do estado pelo robô do próprio app. "
            "O navegador do robô fica oculto; se o portal pedir captcha, ele abre "
            "sozinho só com o quadro do desafio para você resolver e a emissão segue.",
        ),
        (
            "i",
            "A guia do portal só é entregue com o código de barras legível e os "
            "dados fiscais conferidos com o CT-e (valor, CNPJ, número). O layout "
            "do portal não é critério de aprovação.",
        ),
        ("h", "Homologação e produção"),
        (
            "i",
            "Homologação (teste) não gera débito e serve para conferir o "
            "preenchimento. Produção emite a guia real e gera o débito fiscal — o "
            "app sempre pede confirmação antes.",
        ),
        (
            "i",
            "Em homologação é comum a UF responder 703 (indisponível). O lote fica "
            "com recibo e pode ser reenviado quando a UF voltar.",
        ),
        (
            "i",
            "Guia divergente nunca vira PDF pagável: o app bloqueia, avisa "
            "NÃO PAGUE e retém o PDF na subpasta diagnosticos.",
        ),
        (
            "i",
            "Se o portal não entregar o PDF, a linha digitável aparece no Registro "
            "para pagamento e o app continua tentando o PDF oficial em segundo plano.",
        ),
        ("h", "Arquivos e registro"),
        (
            "i",
            "Guias em PDF: menu Pasta das guias "
            "(Documentos\\ConfGNRE-Faturamento\\guias).",
        ),
        (
            "i",
            "Configuração e XMLs baixados: menu Pasta de configuração "
            "(Documentos\\ConfGNRE-Faturamento).",
        ),
        (
            "i",
            "Cada etapa fica registrada na janela Registro, com horário, e também "
            "no arquivo emissor.log.",
        ),
        ("h", "Problemas comuns"),
        ("i", "Certificado inválido ou expirado: atualize em Certificado digital."),
        ("i", "O Edocs recusou usuário ou senha: confira em Conta do Edocs."),
        (
            "i",
            "Portal GNRE indisponível (703): tente novamente mais tarde; o recibo "
            "do lote é mantido.",
        ),
        (
            "i",
            "Portal de Goiás pediu captcha: use Portal: mostrar navegador e repita "
            "a emissão.",
        ),
        (
            "i",
            "Para um erro específico, copie a linha do Registro e envie ao "
            "responsável.",
        ),
        ("p", ""),
        ("p", f"GNRE 2.00 · v{VERSAO} — Emissor de GNRE do faturamento TOTTAL."),
    )

    def __init__(self, master: tk.Tk, app: "AppGNRE"):
        super().__init__(master)
        self.app = app
        self.title("Ajuda — como usar o emissor")
        self.transient(master)
        self.grab_set()

        self.configure(bg=CARTAO)
        Quadro(self, bg=ACENTO, height=3).pack(fill="x", side="top")
        moldura = ttk.Frame(self, padding=18)
        moldura.pack(fill="both", expand=True)

        ttk.Label(
            moldura,
            text="Ajuda",
            style="Secao.TLabel",
            font=(app.fonte, 13, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            moldura,
            text="O que é necessário e como emitir cada guia.",
            style="Legenda.TLabel",
        ).pack(anchor="w", pady=(2, 10))

        area = ttk.Frame(moldura)
        area.pack(fill="both", expand=True)
        self.texto = tk.Text(
            area,
            wrap="word",
            width=88,
            height=26,
            bg=CARTAO,
            fg=TEXTO,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDA,
            padx=10,
            pady=8,
            font=(app.fonte, 9),
            cursor="arrow",
        )
        barra = ttk.Scrollbar(area, orient="vertical", command=self.texto.yview)
        self.texto.configure(yscrollcommand=barra.set)
        self.texto.pack(side="left", fill="both", expand=True)
        barra.pack(side="left", fill="y")

        self.texto.tag_configure(
            "h",
            font=(app.fonte, 10, "bold"),
            foreground=ACENTO_ESCURO,
            spacing1=10,
            spacing3=4,
        )
        self.texto.tag_configure("b", font=(app.fonte, 9, "bold"), spacing1=6)
        self.texto.tag_configure(
            "i", lmargin1=12, lmargin2=24, spacing3=3, font=(app.fonte, 9)
        )
        self.texto.tag_configure("p", font=(app.fonte, 8))

        for tag, linha in self.CONTEUDO:
            if tag == "i":
                self.texto.insert("end", f"•  {linha}\n", ("i",))
            else:
                self.texto.insert("end", f"{linha}\n", (tag,))
        self.texto.configure(state="disabled")

        botoes = ttk.Frame(moldura)
        botoes.pack(fill="x", pady=(12, 0))
        ttk.Button(
            botoes, text="Fechar", style="Acao.TButton", command=self.destroy
        ).pack(side="right")

        self.bind("<Escape>", lambda _evento: self.destroy())
        self.bind("<Return>", lambda _evento: self.destroy())

        self.update_idletasks()
        largura = self.winfo_width()
        altura = self.winfo_height()
        x = master.winfo_rootx() + max(0, (master.winfo_width() - largura) // 2)
        y = master.winfo_rooty() + max(0, (master.winfo_height() - altura) // 6)
        self.geometry(f"+{x}+{y}")
        self.focus_set()


def main() -> None:
    # Sem isso o Windows estica a janela em telas com escala > 100% e o texto fica borrado.
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    # Identidade própria para a barra de tarefas usar o ícone do app,
    # e não o logo do pythonw.exe.
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "Eskimo.EmissorGNREFaturamento"
        )
    except Exception:
        pass
    try:
        _preparar_dados()
    except OSError as erro:
        from tkinter import messagebox

        messagebox.showerror(
            "Pasta de dados inacessível",
            "Não foi possível criar nem gravar na pasta de configuração "
            f"do programa.\n\nPasta: {DADOS_DIR}\n\n{erro}",
        )
        return
    try:
        limpar_sobras()
    except Exception:
        pass
    root = tk.Tk()
    AppGNRE(root)
    root.mainloop()


if __name__ == "__main__":
    main()
