"""Navegador usado pelo robô: descoberta e instalação na máquina do usuário."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

if os.environ.get("PLAYWRIGHT_BROWSERS_PATH") in (None, "", "0"):
    # Congelado, o Playwright passaria a procurar o navegador dentro do
    # executável; aqui usamos sempre a pasta padrão do Windows.
    _base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(_base) / "ms-playwright")

NOMES = {"firefox": "Firefox", "chromium": "Chromium"}


class NavegadorAusente(RuntimeError):
    pass


def _rotulo(nome: str) -> str:
    return NOMES.get(nome, nome)


def pasta() -> Path:
    return Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"])


def _driver() -> tuple[str, str]:
    from playwright._impl._driver import compute_driver_executable

    node, cli = compute_driver_executable()
    return str(node), str(cli)


def revisao(nome: str = "chromium") -> str | None:
    try:
        caminho = Path(_driver()[1]).parent / "browsers.json"
        dados = json.loads(caminho.read_text(encoding="utf-8"))
        for navegador in dados.get("browsers", []):
            if navegador.get("name") == nome:
                return str(navegador.get("revision") or "")
    except Exception:
        return None
    return None


def firefox_oficial() -> str | None:
    """Caminho do Firefox instalado de verdade (usado como canal do Playwright)."""
    for chave in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
        base = os.environ.get(chave)
        if not base:
            continue
        exe = Path(base) / "Mozilla Firefox" / "firefox.exe"
        if exe.is_file():
            return str(exe)
    return None


def instalado(nome: str = "chromium") -> bool:
    raiz = pasta()
    esperada = revisao(nome)
    if esperada:
        return (raiz / f"{nome}-{esperada}").is_dir()
    return raiz.is_dir() and any(raiz.glob(f"{nome}-*"))


def instalar(nome: str = "chromium", log=None) -> None:
    log = log or (lambda mensagem: None)
    node, cli = _driver()
    rotulo = _rotulo(nome)
    log(f"Baixando o navegador do portal ({rotulo}, cerca de 90 a 170 MB)...")
    tentativas = [["install", nome]]
    if nome == "chromium":
        tentativas.insert(0, ["install", "chromium", "--no-shell"])
    processo = None
    for argumentos in tentativas:
        processo = subprocess.run(
            [node, cli, *argumentos],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if processo.returncode == 0:
            break
    if processo is None or processo.returncode != 0:
        detalhe = ((processo.stderr or processo.stdout) if processo else "").strip()
        raise NavegadorAusente(
            f"Não consegui baixar o navegador do portal ({rotulo})"
            + (f": {detalhe.splitlines()[-1]}" if detalhe else ".")
        )
    if not instalado(nome):
        raise NavegadorAusente(
            f"O navegador {rotulo} foi baixado, mas não foi localizado."
        )
    log(f"Navegador do portal ({rotulo}) instalado.")
