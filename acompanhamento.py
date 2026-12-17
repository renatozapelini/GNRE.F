"""Acompanhamento de guias no portal GNRE (NF-e e CT-e).

Segue um recibo no portal até a guia sair, salva o PDF sozinho e, se o lote
travar ou falhar no WS, aciona o robô do site nacional do GNRE em paralelo.
A interface é o painel "Guias em acompanhamento".
"""

from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import ttkbootstrap as ttkb

import cte_gnre
import gnre_api
from certificado import carregar_certificado

MODULOS = {"nfe": gnre_api, "cte": cte_gnre}

CARTAO = "#F5F6F6"
TEXTO_SUAVE = "#6E6E6E"
PERIGO = "#B3261E"


class _SemEstilo:
    """Evita que o ttkbootstrap sobrescreva as cores próprias dos widgets tk."""

    _AUTOSTYLE = tk.Frame.__init__.__module__.startswith("ttkbootstrap")

    def __init__(self, *args, **kwargs):
        if self._AUTOSTYLE:
            kwargs["autostyle"] = False
        super().__init__(*args, **kwargs)


class Quadro(_SemEstilo, tk.Frame):
    pass


class Rotulo(_SemEstilo, tk.Label):
    pass


class Acompanhamento:
    """Segue um recibo no portal até a guia sair; a interface é o PainelGuias."""

    _por_recibo: dict[str, "Acompanhamento"] = {}
    # O robô do site usa um perfil único: só um robô do site por vez.
    _site_lock = threading.Lock()
    # Consultas ao recibo não rodam em paralelo (cliente SOAP não é thread-safe).
    _consulta_lock = threading.Lock()

    def __init__(self, host, resultado, origem: str = "nfe"):
        self.host = host
        self.origem = origem if origem in MODULOS else "nfe"
        self.modulo = MODULOS[self.origem]
        self.resultado = resultado
        self.recibo = resultado.numero_recibo or ""
        self.ambiente = resultado.ambiente
        self.ativo = True
        self.pronta = False
        self.falhou = False
        self.destino: Path | None = None
        # O prazo do robô do site (45 s) conta desde o clique em Emitir, não
        # desde a criação do painel: a emissão já gastou aguardar_segundos.
        self.inicio = float(
            getattr(resultado, "_inicio_emissao", 0) or time.monotonic()
        )
        self.fila: queue.Queue = queue.Queue()
        self.rotulo = self._rotulo_documento()
        self.status = "Lote recebido. Consultando o portal..."
        self._aviso_404 = False
        self._codigo_portal = "404"
        # Último código visto no portal; o robô em paralelo usa este estado.
        self._codigo_lote = ""
        # Momento da última resposta real do WS: o robô só assume quando o
        # WS para de responder (não apenas porque o lote está processando).
        self._ultima_resposta_ws = time.monotonic()
        self._site_liberado = False
        self._site_encerrado = False
        self._robot_cooldown = 0.0
        self._robot_rodando = False
        # Se a emissão já tentou o site antes de cair no painel, não repete.
        self._fallback_feito = bool(getattr(resultado, "_site_tentado", False))
        self._cliente = None
        self._cliente_cert_path = ""
        self._cliente_alt = None
        self._cliente_alt_path = ""
        self.uf = (
            resultado.dados.uf_favorecida if resultado.dados is not None else ""
        ) or ""
        self._uf_indisponivel = False
        self._proxima_checagem_uf = 0.0
        Acompanhamento._por_recibo[self.recibo] = self
        threading.Thread(target=self._trabalhar, daemon=True).start()
        # O robô do site começa JUNTO com o clique: preenche o formulário em
        # paralelo e só valida quando o lote falha ou não conclui em 45 s.
        if (
            self.ambiente == "1"
            and self.host is not None
            and not self._fallback_feito
            and self.host._ac_caminho_site(self.resultado, self.origem)
        ):
            threading.Thread(target=self._robot_do_site, daemon=True).start()

    def encerrar(self) -> None:
        self.ativo = False
        if Acompanhamento._por_recibo.get(self.recibo) is self:
            Acompanhamento._por_recibo.pop(self.recibo, None)

    def tempo(self) -> str:
        decorrido = int(time.monotonic() - self.inicio)
        return f"{decorrido // 60:02d}:{decorrido % 60:02d}"

    def _rotulo_documento(self) -> str:
        doc = "NF-e" if self.origem == "nfe" else "CT-e"
        if self.resultado.dados is not None:
            numero = self.modulo.numero_do_documento(
                self.resultado.dados.numero or ""
            )
            if numero:
                return f"{doc} {numero}"
        if self.recibo:
            return f"recibo {self.recibo}"
        return "GNRE"

    def _uf_travada(self, config) -> bool:
        """True quando a UF está indisponível no GNRE (melhor só monitorar)."""
        if not self.uf:
            return False
        if time.monotonic() < self._proxima_checagem_uf:
            return self._uf_indisponivel
        self._proxima_checagem_uf = time.monotonic() + 120
        try:
            estado = self.modulo.disponibilidade_uf(
                self.uf, config=config, ambiente=self.ambiente
            )
        except Exception as erro:
            self.fila.put(
                ("aviso", f"Checagem da UF {self.uf} no portal falhou ({erro}).")
            )
            return self._uf_indisponivel
        if estado is None:
            if self._uf_indisponivel:
                self._uf_indisponivel = False
                self.fila.put(
                    (
                        "aviso",
                        f"UF {self.uf}: o portal não informou mais indisponibilidade; "
                        "retomando a consulta.",
                    )
                )
            return False
        comunicacao, requisicao = estado
        travada = comunicacao in {"I", "M"} or requisicao == "I"
        if travada:
            if not self._uf_indisponivel:
                self.fila.put(
                    (
                        "aviso",
                        f"UF {self.uf} indisponível no GNRE (comunicação "
                        f"{comunicacao or '?'}, requisição {requisicao or '?'}). "
                        "O app aguarda a UF voltar, sem reenviar o lote.",
                    )
                )
            self._uf_indisponivel = True
        else:
            if self._uf_indisponivel:
                self.fila.put(
                    (
                        "aviso",
                        f"A UF {self.uf} voltou a responder no GNRE; retomando a "
                        "consulta.",
                    )
                )
            self._uf_indisponivel = False
        return travada

    def _fallback_site(self, codigo: str) -> bool:
        """Emite pelo site nacional do GNRE quando o lote do WS não sai."""
        if self._fallback_feito or self.ambiente != "1":
            return False
        if time.monotonic() < self._robot_cooldown:
            return False
        if not Acompanhamento._site_lock.acquire(blocking=False):
            # Outro recibo já está no robô; tenta de novo no próximo ciclo.
            return False
        try:
            return self._fallback_site_agora(codigo)
        finally:
            Acompanhamento._site_lock.release()

    def _fallback_site_agora(self, codigo: str) -> bool:
        if self._fallback_feito or self.ambiente != "1":
            return False
        dados = self.resultado.dados
        caminho = self.host._ac_caminho_site(self.resultado, self.origem)
        if not caminho or self.host is None:
            self.fila.put(
                (
                    "aviso",
                    "O site do GNRE não pôde ser acionado: falta o XML do "
                    f"{'NF-e' if self.origem == 'nfe' else 'CT-e'}; sigo monitorando o lote.",
                )
            )
            return False
        self._fallback_feito = True
        resumo = self.resultado.resumo_lote or {}
        config = self.host._ac_config()
        # Antes de emitir no site, confere o recibo de novo: se o lote do WS
        # concluiu nesse meio-tempo, a guia já existe e o site duplicaria.
        try:
            with Acompanhamento._consulta_lock:
                ultima = self.modulo.baixar_pdf_recibo(
                    self.recibo,
                    config=config,
                    ambiente=self.ambiente,
                    gerar_local=False,
                    conferir=False,
                    cliente=self._cliente_alt,
                )
        except Exception:
            ultima = None
        if ultima is not None and ultima.pdf_path:
            self._fallback_feito = False
            self.fila.put(
                (
                    "aviso",
                    "O lote concluiu enquanto o site era preparado; usando a "
                    "guia do portal, sem emitir de novo pelo site.",
                )
            )
            return False
        vencimento = resumo.get("data_vencimento") or (
            getattr(dados, "data_vencimento", None) if dados is not None else None
        )
        self.fila.put(
            (
                "aviso",
                f"Lote travado no portal ({codigo or 'sem retorno'}); emitindo "
                "pelo site do GNRE agora para entregar a guia o quanto antes.",
            )
        )
        try:
            site = self.host._ac_emitir_pelo_site(
                self.origem,
                caminho,
                dados,
                vencimento=vencimento,
                pagamento=resumo.get("data_pagamento"),
                tipo_doc_origem=resumo.get("documento_tipo"),
                detalhamento=resumo.get("detalhamento"),
                cancelar=self._robot_cancelado,
            )
        except Exception as erro:
            self.fila.put(
                (
                    "aviso",
                    f"O site do GNRE falhou ({erro}); sigo monitorando o lote.",
                )
            )
            return False
        if site is not None and site.sucesso and site.pdf_path:
            self._aceitar_site(site)
            return True
        detalhe = (
            " | ".join(site.mensagens) if site is not None else "robô indisponível"
        )
        self.fila.put(
            (
                "aviso",
                f"O site do GNRE não concluiu ({detalhe}); sigo monitorando o lote.",
            )
        )
        return False

    def _aceitar_site(self, site) -> None:
        """A guia do site substitui o lote pendente; o WS é abandonado."""
        recibo, guia_site = self.recibo, str(site.numero_controle or "")
        site.pdf_local = False
        site.numero_recibo = None
        self.resultado = site
        self.ativo = False
        self.encerrar()
        self.fila.put(("pdf", site.pdf_path))
        if recibo and guia_site and self.ambiente == "1" and self.host is not None:
            threading.Thread(
                target=self._vigiar_lote_abandonado,
                args=(recibo, guia_site),
                daemon=True,
            ).start()

    # O lote do WS não é cancelado quando o site emite: ele continua no portal
    # e pode concluir depois, gerando uma segunda guia para o mesmo documento.
    VIGIA_POR = 4 * 3600

    def _vigiar_lote_abandonado(self, recibo: str, guia_site: str) -> None:
        limite = time.monotonic() + self.VIGIA_POR
        while time.monotonic() < limite:
            time.sleep(60)
            try:
                achado = self._conferir_lote_abandonado(recibo, guia_site)
            except Exception:
                # 429, portal lento ou certificado: tenta no próximo ciclo.
                continue
            if achado is None:
                continue
            estado, detalhe = achado
            if estado == "duplicada":
                self.fila.put(("duplicada", (recibo, detalhe, guia_site)))
            elif detalhe:
                self.fila.put(
                    (
                        "aviso",
                        f"Lote do WS do {self.rotulo} encerrou sem guia "
                        f"({detalhe}); a guia do site segue valendo.",
                    )
                )
            return
        self.fila.put(
            (
                "aviso",
                f"Lote do WS do {self.rotulo} (recibo {recibo}) ainda estava em "
                "processamento após 4 h; se ele concluir depois, confira antes "
                "de pagar — pode gerar guia duplicada.",
            )
        )

    def _sessao_de_consulta(self, config, caminho_pfx: str, senha: str):
        certificado = carregar_certificado(caminho_pfx, senha)
        return self.modulo.ClienteGNRE(
            certificado,
            ambiente=self.ambiente,
            timeout=45,
            verificar_ssl=config.verificar_ssl,
        )

    def _consultar_abandonado(self, config, recibo: str) -> tuple[str, list[dict]]:
        with Acompanhamento._consulta_lock:
            with self._sessao_de_consulta(
                config, config.caminho_pfx, config.senha
            ) as cliente:
                consulta = cliente.consultar_lote(
                    recibo, incluir_pdf=False, timeout=40
                )
        situacao = consulta.get("situacao") or {}
        return str(situacao.get("codigo") or ""), list(consulta.get("guias") or [])

    def _consultar_com_outro_certificado(
        self, config, recibo: str
    ) -> tuple[str, list[dict]]:
        """603: o recibo pertence ao outro certificado guardado."""
        caminho_config = self.host._ac_config_path()
        try:
            guardados = self.modulo.certificados_guardados(caminho_config)
        except Exception:
            return "603", []
        atual = str(config.caminho_pfx or "").lower()
        for item in guardados:
            caminho = str(item.get("pfx_path") or "")
            if not caminho or caminho.lower() == atual:
                continue
            try:
                with Acompanhamento._consulta_lock:
                    with self._sessao_de_consulta(
                        config,
                        caminho,
                        self.modulo.senha_guardada(caminho_config, item["indice"]),
                    ) as cliente:
                        consulta = cliente.consultar_lote(
                            recibo, incluir_pdf=False, timeout=40
                        )
            except Exception:
                continue
            situacao = consulta.get("situacao") or {}
            codigo = str(situacao.get("codigo") or "")
            if codigo != "603":
                return codigo, list(consulta.get("guias") or [])
        return "603", []

    def _conferir_lote_abandonado(
        self, recibo: str, guia_site: str
    ) -> tuple[str, list[str]] | tuple[str, str] | None:
        """Uma consulta do lote abandonado; None = seguir vigiando."""
        config = self.host._ac_config()
        if config is None:
            return ("fim", "")
        codigo, guias_no_ws = self._consultar_abandonado(config, recibo)
        if codigo == "603":
            codigo, guias_no_ws = self._consultar_com_outro_certificado(
                config, recibo
            )
        if codigo in {"402", "403"}:
            numeros = [str(guia.get("numero") or "") for guia in guias_no_ws]
            novas = [numero for numero in numeros if numero and numero != guia_site]
            if novas:
                return ("duplicada", novas)
            return ("fim", codigo)
        if codigo and codigo not in {"100", "400", "401"}:
            return ("fim", codigo)
        return None

    def _robot_do_site(self) -> None:
        """Robô do site iniciado no clique: emite se o lote não resolver."""
        if self.ambiente != "1" or self.host is None:
            return
        if not Acompanhamento._site_lock.acquire(blocking=False):
            # Outro robô está no portal; o painel assume pelo caminho normal.
            return
        self._fallback_feito = True
        self._robot_rodando = True
        try:
            dados = self.resultado.dados
            caminho = self.host._ac_caminho_site(self.resultado, self.origem)
            if not caminho:
                self._fallback_feito = False
                return
            self.fila.put(
                (
                    "aviso",
                    "Robô do site do GNRE iniciado junto com o lote: preenchendo "
                    "o formulário em paralelo. Ele só emite se o lote falhar ou "
                    "não concluir em 45 s; aí assume a emissão pelo site.",
                )
            )
            resumo = self.resultado.resumo_lote or {}
            vencimento = resumo.get("data_vencimento") or (
                getattr(dados, "data_vencimento", None) if dados is not None else None
            )
            site = self.host._ac_emitir_pelo_site(
                self.origem,
                caminho,
                dados,
                vencimento=vencimento,
                pagamento=resumo.get("data_pagamento"),
                liberar=self._liberar_robot,
                tipo_doc_origem=resumo.get("documento_tipo"),
                detalhamento=resumo.get("detalhamento"),
                cancelar=self._robot_cancelado,
            )
            if site is not None and site.sucesso and site.pdf_path:
                self._aceitar_site(site)
            elif site is not None and not (
                self._site_encerrado and not self._site_liberado
            ):
                detalhe = " | ".join(site.mensagens) or "sem detalhe"
                self.fila.put(
                    (
                        "aviso",
                        f"O site do GNRE não concluiu ({detalhe}); "
                        "sigo monitorando o lote.",
                    )
                )
        except Exception as erro:
            self.fila.put(
                ("aviso", f"O robô do site falhou ({erro}); sigo monitorando o lote.")
            )
        finally:
            self._robot_rodando = False
            if not self._site_liberado and self.ativo and not self.resultado.pdf_path:
                # O robô terminou sem emitir e o lote segue pendente: permite
                # um novo robô depois da pausa (não repete o captcha em série).
                self._fallback_feito = False
                self._robot_cooldown = time.monotonic() + 180
            Acompanhamento._site_lock.release()

    def _robot_cancelado(self) -> bool:
        """True quando a guia do lote já saiu (ou o painel parou): robô encerra."""
        if self._site_encerrado or not self.ativo or self.resultado.pdf_path:
            self._site_encerrado = True
            return True
        return False

    def _liberar_robot(self):
        """Portão do robô paralelo: None espera, True emite, False descarta."""
        if self._site_liberado:
            return True
        if self._robot_cancelado():
            return False
        travado = self._codigo_lote in {"402", "403", "404"}
        # Lote sem concluir 45 s depois do clique (mesmo respondendo 400):
        # o site assume, para o usuário não ficar esperando o WS indefinidamente.
        preso = time.monotonic() - self.inicio >= 45
        if not (travado or preso):
            return None
        # Última conferência antes de emitir: o lote pode ter soltado a guia.
        ultima = None
        with Acompanhamento._consulta_lock:
            try:
                ultima = self.modulo.baixar_pdf_recibo(
                    self.recibo,
                    config=self.host._ac_config(),
                    ambiente=self.ambiente,
                    gerar_local=False,
                    conferir=False,
                    cliente=self._cliente_alt,
                )
            except Exception:
                ultima = None
        if ultima is not None and ultima.pdf_path:
            self.fila.put(
                (
                    "aviso",
                    "O lote concluiu enquanto o robô do site era preparado; usando "
                    "a guia do portal, sem emitir de novo pelo site.",
                )
            )
            self._site_encerrado = True
            return False
        self._site_liberado = True
        motivo = "falhou" if travado else "não concluiu em 45 s"
        self.fila.put(
            (
                "aviso",
                f"Lote {motivo} ({self._codigo_lote or 'sem retorno'}); "
                "concluindo a emissão pelo site do GNRE.",
            )
        )
        return True

    def _pdf_do_historico(self) -> Path | None:
        """PDF já registrado no histórico para este documento, se existir."""
        dados = self.resultado.dados
        chave = getattr(dados, "chave", "") if dados is not None else ""
        if not chave or self.host is None:
            return None
        return self.host._ac_pdf_do_historico(self.origem, chave)

    def _cliente_para(self, config):
        """Sessão mTLS reaproveitada nas consultas do painel."""
        if (
            self._cliente is not None
            and self._cliente_cert_path == str(config.caminho_pfx)
        ):
            return self._cliente
        self._fechar_cliente()
        try:
            certificado = carregar_certificado(config.caminho_pfx, config.senha)
            cliente = self.modulo.ClienteGNRE(
                certificado,
                ambiente=self.ambiente,
                timeout=config.timeout,
                verificar_ssl=config.verificar_ssl,
                log=lambda mensagem: self.fila.put(("log", mensagem)),
            ).__enter__()
        except Exception as erro:
            self.fila.put(
                (
                    "aviso",
                    f"Não foi possível reaproveitar a sessão segura ({erro}); "
                    "consultando com uma sessão nova.",
                )
            )
            self._cliente = None
            self._cliente_cert_path = ""
            return None
        self._cliente = cliente
        self._cliente_cert_path = str(config.caminho_pfx)
        return cliente

    def _fechar_cliente(self) -> None:
        cliente, self._cliente = self._cliente, None
        self._cliente_cert_path = ""
        alternativo, self._cliente_alt = self._cliente_alt, None
        self._cliente_alt_path = ""
        for sessao in (cliente, alternativo):
            if sessao is not None:
                sessao.__exit__(None, None, None)

    def _trocar_certificado_do_recibo(self, config, municipio):
        """603: consulta o recibo com os outros certificados, sem reenviar lote."""
        caminho_config = self.host._ac_config_path()
        try:
            guardados = self.modulo.certificados_guardados(caminho_config)
        except Exception:
            return None
        atual = str(getattr(config, "caminho_pfx", "") or "").lower()
        for item in guardados:
            caminho = str(item.get("pfx_path") or "")
            if (
                not caminho
                or caminho.lower() == atual
                or caminho == self._cliente_alt_path
            ):
                continue
            try:
                certificado = carregar_certificado(
                    caminho,
                    self.modulo.senha_guardada(caminho_config, item["indice"]),
                )
                cliente = self.modulo.ClienteGNRE(
                    certificado,
                    ambiente=self.ambiente,
                    timeout=config.timeout,
                    verificar_ssl=config.verificar_ssl,
                    log=lambda mensagem: self.fila.put(("log", mensagem)),
                ).__enter__()
            except Exception as erro:
                self.fila.put(
                    (
                        "aviso",
                        f"Certificado {item.get('nome')} indisponível para "
                        f"consultar o recibo ({erro}).",
                    )
                )
                continue
            try:
                alternativa = self.modulo.baixar_pdf_recibo(
                    self.recibo,
                    config=config,
                    ambiente=self.ambiente,
                    municipio_nome=municipio,
                    gerar_local=True,
                    cliente=cliente,
                )
            except Exception:
                cliente.__exit__(None, None, None)
                continue
            codigo = str((alternativa.situacao or {}).get("codigo") or "")
            if codigo == "603":
                cliente.__exit__(None, None, None)
                continue
            self._cliente_alt = cliente
            self._cliente_alt_path = caminho
            self.fila.put(
                (
                    "aviso",
                    f"O recibo {self.recibo} pertence ao certificado "
                    f"{item.get('nome')}; consultando por ele, sem reenviar nada.",
                )
            )
            return alternativa
        return None

    def _trabalhar(self) -> None:
        try:
            self._acompanhar()
        finally:
            self._fechar_cliente()

    def _acompanhar(self) -> None:
        resumo = self.resultado.resumo_lote or {}
        esperado = {
            "valor_esperado": resumo.get("valor"),
            "uf_esperada": resumo.get("uf_favorecida")
            or (self.resultado.dados.uf_favorecida if self.resultado.dados else None),
            "cnpj_esperado": resumo.get("cnpj"),
            "chave_esperada": self.resultado.dados.chave if self.resultado.dados else None,
        }
        if self.origem == "nfe":
            receitas = sorted(
                {
                    str(resumo.get(chave) or "").strip()
                    for chave in ("receita", "fcp_receita")
                }
                - {""}
            )
            if receitas:
                esperado["receitas_permitidas"] = receitas
        if resumo.get("receita"):
            esperado["receita_esperada"] = resumo.get("receita")
        esperado = {chave: valor for chave, valor in esperado.items() if valor}
        if not self.uf:
            self.uf = str(esperado.get("uf_esperada") or "")
        municipio = (
            self.resultado.dados.emitente.municipio_nome
            if self.resultado.dados and self.resultado.dados.emitente
            else ""
        )
        limite = time.monotonic() + 4 * 3600
        # A primeira consulta é imediata: o painel assume a guia logo depois da
        # emissão e entrega o PDF sem esperar o ciclo de 60s.
        intervalo = 2
        if self.host._ac_config() is None:
            self.fila.put(
                ("erro", "Configuração indisponível; não consigo consultar o portal.")
            )
            return
        while self.ativo and time.monotonic() < limite:
            for _ in range(intervalo):
                if not self.ativo:
                    return
                time.sleep(1)
            if not self.ativo:
                return
            config = self.host._ac_config()
            if self._uf_indisponivel and self._uf_travada(config):
                self.fila.put(
                    (
                        "situacao",
                        (
                            "UF",
                            f"UF {self.uf} indisponível no GNRE — monitorando; "
                            "o lote será reenviado quando ela voltar",
                        ),
                    )
                )
                intervalo = 120
                continue
            try:
                with Acompanhamento._consulta_lock:
                    recuperacao = self.modulo.baixar_pdf_recibo(
                        self.recibo,
                        config=config,
                        ambiente=self.ambiente,
                        municipio_nome=municipio,
                        gerar_local=True,
                        cliente=self._cliente_alt or self._cliente_para(config),
                    )
            except Exception as erro:
                self.fila.put(
                    ("aviso", f"O portal não respondeu ({erro}); tentando de novo.")
                )
                # WS mudo (sem nenhuma resposta válida por 45 s): o site assume.
                if (
                    time.monotonic() - self._ultima_resposta_ws >= 45
                    and self._fallback_site("sem resposta")
                ):
                    return
                continue
            self._ultima_resposta_ws = time.monotonic()
            situacao = recuperacao.situacao or {}
            codigo = str(situacao.get("codigo") or "")
            if codigo == "603" and self._cliente_alt is None:
                alternativa = self._trocar_certificado_do_recibo(config, municipio)
                if alternativa is not None:
                    recuperacao = alternativa
                    situacao = recuperacao.situacao or {}
                    codigo = str(situacao.get("codigo") or "")
            self._codigo_lote = codigo
            descricao = situacao.get("descricao") or ""
            self.fila.put(("situacao", (codigo, descricao)))
            if recuperacao.pdf_path:
                divergencias = self.modulo.conferir_guias(
                    self.modulo.guias_pagaveis(recuperacao.guias), **esperado
                )
                if divergencias:
                    self.ativo = False
                    doc = "NF-e" if self.origem == "nfe" else "CT-e"
                    self.fila.put(
                        (
                            "erro",
                            "A guia do recibo "
                            + self.recibo
                            + f" não confere com o {doc}; nenhum PDF foi entregue.\n- "
                            + "\n- ".join(divergencias),
                        )
                    )
                    return
                self.resultado.situacao = recuperacao.situacao
                self.resultado.guias = recuperacao.guias
                self.resultado.pdf_path = recuperacao.pdf_path
                self.ativo = False
                self.fila.put(("pdf", recuperacao.pdf_path))
                return
            if codigo == "402" and not self.modulo.guias_pagaveis(recuperacao.guias):
                if self._fallback_site(codigo):
                    return
                if self._robot_rodando:
                    # Robô do site já está emitindo por este recibo.
                    intervalo = 5
                    continue
                self.ativo = False
                self.fila.put(
                    (
                        "erro",
                        f"O portal concluiu o recibo {self.recibo} sem emitir guia "
                        f"({codigo}: {descricao}). Não há guia para pagar; confira "
                        "no portal e, se preciso, emita de novo.",
                    )
                )
                return
            if codigo in {"404", "403"} and not self.modulo.guias_pagaveis(
                recuperacao.guias
            ):
                # 404 de documento que já tem guia no histórico: entrega o PDF
                # na hora (o portal deduplica o lote e nunca solta esse recibo).
                if (
                    codigo == "404"
                    and self._pdf_do_historico() is not None
                    and self._fallback_site(codigo)
                ):
                    return
                # Erro de lote (404/403): o portal devolve o mesmo recibo a
                # cada reenvio e a guia não sai — o robô do site entra na hora.
                # O robô reconsulta o recibo antes de emitir.
                self._codigo_portal = codigo
                if not self._aviso_404:
                    self._aviso_404 = True
                    motivo = (
                        "o lote falhou no processamento"
                        if codigo == "404"
                        else "a guia foi invalidada no processamento"
                    )
                    self.fila.put(
                        (
                            "aviso",
                            f"O portal devolveu {codigo} para o recibo {self.recibo}: "
                            f"{motivo} e nenhuma guia foi gerada. É do portal, não do "
                            "certificado. Emitindo pelo site do GNRE agora.",
                        )
                    )
                if self._fallback_site(codigo):
                    return
                self.fila.put(
                    (
                        "situacao",
                        (
                            codigo,
                            "lote com erro no portal — aguardando liberação; "
                            "tentando recuperar",
                        ),
                    )
                )
                intervalo = 60
                continue
            # WS respondendo: o lote pode levar minutos (100/400/401); o robô
            # já emite pelo site se o lote não concluir em 45 s (acima).
            # Consulta frequente só para pegar a guia assim que sair.
            intervalo = 5 if codigo in {"100", "400", "401"} else 60
            if codigo == "603":
                # 603 é do certificado, não do lote: emitir pelo site aqui
                # poderia duplicar a guia de um lote que ainda está vivo.
                self.fila.put(
                    (
                        "aviso",
                        "O recibo pertence ao certificado que o criou e nenhum "
                        "certificado guardado conseguiu consultá-lo. Nada foi "
                        "reenviado; confira o certificado ativo.",
                    )
                )
        if self.ativo:
            self.ativo = False
            if self._uf_indisponivel:
                texto = (
                    f"A UF {self.uf} ficou indisponível no GNRE durante o "
                    f"acompanhamento e o recibo {self.recibo} não gerou guia. "
                    "Nada foi emitido; tente de novo quando a UF voltar a "
                    "responder no portal."
                )
            elif self._aviso_404:
                motivo = (
                    "erro de processamento"
                    if self._codigo_portal == "404"
                    else "guia invalidada no processamento"
                )
                texto = (
                    f"O portal manteve o recibo {self.recibo} com {motivo} "
                    f"({self._codigo_portal}) por 4 horas e nenhuma guia foi "
                    "gerada. Isso é do portal, não do certificado. Emita pelo site "
                    "do GNRE ou peça a liberação desse lote ao portal; confira "
                    "no portal antes de pagar qualquer guia."
                )
            else:
                doc = "NF-e" if self.origem == "nfe" else "CT-e"
                texto = (
                    f"O portal não concluiu em 4 horas. Emita o mesmo {doc} de novo "
                    "mais tarde para buscar a guia; nada foi reenviado."
                )
            self.fila.put(("erro", texto))


class PainelGuias(Quadro):
    """Painel com as guias ainda em acompanhamento."""

    COLUNAS = (
        ("guia", "Guia", 110, "w"),
        ("recibo", "Recibo", 112, "w"),
        ("situacao", "Situação", 520, "w"),
        ("tempo", "Tempo", 58, "center"),
    )

    def __init__(self, pai: tk.Widget, app):
        super().__init__(pai, bg=CARTAO)
        self.app = app
        self.acompanhamentos: dict[str, Acompanhamento] = {}
        self._montar()
        self.after(300, self._processar)
        self.after(1000, self._relogio)

    def _montar(self) -> None:
        lista = Quadro(self, bg=CARTAO)
        lista.pack(fill="both", expand=True, pady=(0, 4))
        self.lista = ttk.Treeview(
            lista,
            columns=[coluna[0] for coluna in self.COLUNAS],
            show="headings",
            style="Chaves.Treeview",
            selectmode="browse",
            height=8,
        )
        for chave, titulo, largura, ancora in self.COLUNAS:
            self.lista.heading(chave, text=titulo)
            self.lista.column(chave, width=largura, anchor=ancora, stretch=False)
        barra = ttk.Scrollbar(lista, orient="vertical", command=self.lista.yview)
        self.lista.configure(yscrollcommand=barra.set)
        self.lista.pack(side="left", fill="both", expand=True)
        barra.pack(side="right", fill="y")
        self.lista.bind("<<TreeviewSelect>>", lambda _evento: self._detalhar())

        self.lbl_detalhe = ttk.Label(
            self, text="", style="Legenda.TLabel", wraplength=640, justify="left"
        )
        self.lbl_detalhe.pack(fill="x", pady=(2, 0))
        self.bind("<Configure>", self._ajustar_wrap)

        botoes = Quadro(self, bg=CARTAO)
        botoes.pack(fill="x", pady=(6, 2))
        ttkb.Button(
            botoes, text="Remover", bootstyle="secondary", command=self._remover
        ).pack(side="right")
        self.btn_pdf = ttk.Button(
            botoes,
            text="Abrir PDF",
            style="Acao.TButton",
            state="disabled",
            command=self._abrir,
        )
        self.btn_pdf.pack(side="right", padx=(0, 8))
        self.btn_parar = ttkb.Button(
            botoes,
            text="Parar",
            bootstyle="secondary-outline",
            command=self._parar,
        )
        self.btn_parar.pack(side="left")

    def _ajustar_wrap(self, evento) -> None:
        largura = max(evento.width - 24, 240)
        if largura != self.lbl_detalhe.cget("wraplength"):
            self.lbl_detalhe.configure(wraplength=largura)

    def adicionar(self, acompanhamento: Acompanhamento) -> None:
        self.acompanhamentos[acompanhamento.recibo] = acompanhamento
        self.lista.insert(
            "",
            "end",
            iid=acompanhamento.recibo,
            values=self._valores(acompanhamento),
        )
        self.selecionar(acompanhamento.recibo)
        self.app._painel_guias_atualizado()

    def selecionar(self, recibo: str) -> None:
        if self.lista.exists(recibo):
            self.lista.selection_set(recibo)
            self.lista.focus(recibo)
            self.lista.see(recibo)
            self._detalhar()

    def sem_guias(self) -> bool:
        return not self.acompanhamentos

    def _valores(self, acompanhamento: Acompanhamento) -> tuple:
        texto = " ".join(acompanhamento.status.split())
        if len(texto) > 110:
            texto = texto[:109] + "…"
        return (
            acompanhamento.rotulo,
            acompanhamento.recibo,
            texto,
            acompanhamento.tempo(),
        )

    def _atualizar_linha(self, acompanhamento: Acompanhamento) -> None:
        if self.lista.exists(acompanhamento.recibo):
            self.lista.item(
                acompanhamento.recibo, values=self._valores(acompanhamento)
            )

    def _selecionado(self) -> Acompanhamento | None:
        selecao = self.lista.selection()
        return self.acompanhamentos.get(selecao[0]) if selecao else None

    def _reapontar(self, acompanhamento: Acompanhamento, antigo: str, novo: str) -> None:
        self.acompanhamentos.pop(antigo, None)
        self.acompanhamentos[novo] = acompanhamento
        if Acompanhamento._por_recibo.get(antigo) is acompanhamento:
            Acompanhamento._por_recibo.pop(antigo, None)
        Acompanhamento._por_recibo[novo] = acompanhamento
        if self.lista.exists(antigo):
            self.lista.delete(antigo)
        if not self.lista.exists(novo):
            self.lista.insert(
                "", "end", iid=novo, values=self._valores(acompanhamento)
            )
        self.selecionar(novo)
        doc = "NF-e" if acompanhamento.origem == "nfe" else "CT-e"
        self.app._log(
            f"O portal aceitou um lote novo para o {doc}: recibo {novo} "
            f"(antes {antigo}); o acompanhamento segue por ele."
        )

    def _detalhar(self) -> None:
        acompanhamento = self._selecionado()
        if acompanhamento is None:
            self.lbl_detalhe.configure(text="", foreground=TEXTO_SUAVE)
            self.btn_pdf.configure(state="disabled")
            self.btn_parar.configure(state="disabled")
            return
        self.lbl_detalhe.configure(
            text=acompanhamento.status,
            foreground=PERIGO if acompanhamento.falhou else TEXTO_SUAVE,
        )
        self.btn_pdf.configure(
            state="normal" if acompanhamento.destino else "disabled"
        )
        self.btn_parar.configure(
            state="disabled"
            if (acompanhamento.pronta or acompanhamento.falhou or not acompanhamento.ativo)
            else "normal"
        )

    def _processar(self) -> None:
        if not self.winfo_exists():
            return
        for acompanhamento in list(self.acompanhamentos.values()):
            mudou = False
            try:
                while True:
                    tipo, dado = acompanhamento.fila.get_nowait()
                    if tipo == "log":
                        self.app._log(dado)
                    elif tipo == "aviso":
                        acompanhamento.status = dado
                        self.app._log(dado)
                    elif tipo == "situacao":
                        codigo, descricao = dado
                        if codigo == "UF":
                            texto = descricao
                        else:
                            texto = f"Portal: {codigo or 'processando'}"
                            if descricao:
                                texto += f" — {descricao}"
                        if texto != acompanhamento.status:
                            self.app._log(f"{acompanhamento.rotulo}: {texto}")
                        acompanhamento.status = texto
                    elif tipo == "pdf":
                        self._entregar(acompanhamento)
                    elif tipo == "novo_recibo":
                        self._reapontar(acompanhamento, *dado)
                    elif tipo == "duplicada":
                        recibo, novas, guia_site = dado
                        acompanhamento.status = (
                            "Guia duplicada no WS — NÃO PAGUE: " + ", ".join(novas)
                        )
                        self.app._log(
                            f"AVISO: o lote do WS (recibo {recibo}) concluiu depois "
                            f"da guia do site ({guia_site}) e criou a guia duplicada "
                            f"{', '.join(novas)} para o {acompanhamento.rotulo} — "
                            "NÃO PAGUE; peça o cancelamento na SEFAZ."
                        )
                        self.app._notificar_duplicada(
                            acompanhamento.rotulo, recibo, novas
                        )
                    elif tipo == "erro":
                        acompanhamento.status = dado
                        acompanhamento.falhou = True
                        acompanhamento.encerrar()
                        self.app._log(f"ERRO: {dado}")
                        self.bell()
                    mudou = True
            except queue.Empty:
                pass
            if mudou:
                self._atualizar_linha(acompanhamento)
                if self._selecionado() is acompanhamento:
                    self._detalhar()
                self.app._painel_guias_atualizado()
        self.after(300, self._processar)

    def _entregar(self, acompanhamento: Acompanhamento) -> None:
        acompanhamento.pronta = True
        acompanhamento.encerrar()
        destino = acompanhamento.host._ac_entregar_pdf(acompanhamento.resultado)
        if destino is None:
            acompanhamento.status = (
                "Guia baixada, mas não consegui salvar o PDF na pasta das guias."
            )
            acompanhamento.falhou = True
            self.app._log(
                "ERRO: a guia foi baixada, mas não consegui salvar o PDF na pasta "
                "das guias."
            )
            return
        acompanhamento.destino = destino
        acompanhamento.status = f"Guia pronta: {destino.name}"
        self.app.var_status.set(f"Guia pronta para pagamento: {destino.name}")
        if acompanhamento.resultado.pdf_local and acompanhamento.recibo:
            acompanhamento.host._ac_retomar_pdf(acompanhamento.resultado)
        acompanhamento.host._ac_abrir_pdf(destino)
        self.bell()
        self.app._painel_guias_atualizado()
        self.app._ac_notificar_guia(acompanhamento)

    def _relogio(self) -> None:
        if not self.winfo_exists():
            return
        for acompanhamento in list(self.acompanhamentos.values()):
            if acompanhamento.ativo:
                self._atualizar_linha(acompanhamento)
        self.after(1000, self._relogio)

    def _abrir(self) -> None:
        acompanhamento = self._selecionado()
        if acompanhamento is not None and acompanhamento.destino is not None:
            acompanhamento.host._ac_abrir_pdf(acompanhamento.destino)

    def _parar(self) -> None:
        acompanhamento = self._selecionado()
        if acompanhamento is None or acompanhamento.pronta:
            return
        acompanhamento.encerrar()
        doc = "NF-e" if acompanhamento.origem == "nfe" else "CT-e"
        acompanhamento.status = (
            f"A guia continua no portal. Emita o mesmo {doc} de novo para "
            "buscar o PDF quando o portal concluir."
        )
        acompanhamento.falhou = True
        self._atualizar_linha(acompanhamento)
        self._detalhar()

    def _remover(self) -> None:
        acompanhamento = self._selecionado()
        if acompanhamento is None:
            return
        doc = "NF-e" if acompanhamento.origem == "nfe" else "CT-e"
        if (
            acompanhamento.ativo
            and not acompanhamento.pronta
            and not messagebox.askyesno(
                "Remover guia",
                "Remover e parar de acompanhar esta guia?\n"
                "A guia continua no portal e pode ser buscada emitindo o mesmo "
                f"{doc} de novo.",
                parent=self,
            )
        ):
            return
        acompanhamento.encerrar()
        self.acompanhamentos.pop(acompanhamento.recibo, None)
        if self.lista.exists(acompanhamento.recibo):
            self.lista.delete(acompanhamento.recibo)
        self._detalhar()
        self.app._painel_guias_atualizado()
