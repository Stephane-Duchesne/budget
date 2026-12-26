"""Lancement de Budget comme application de bureau, sans terminal.

Le serveur web local tourne dans un fil d'exécution et l'interface s'affiche
dans une fenêtre de l'application (pywebview : WebView2 sous Windows, WebKit
sous macOS). Fermer la fenêtre quitte Budget. Si pywebview n'est pas
disponible, l'interface s'ouvre dans le navigateur, comme avant.

Les données restent dans ~/Budget/budget.sqlite (ou BUDGET_DB) : l'installation
ou la mise à jour du programme n'y touche jamais.
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

APP_NAME = "Budget"


def _log_file() -> Path:
    folder = Path.home() / "Budget"
    folder.mkdir(exist_ok=True)
    return folder / "budget-app.log"


def _quiet_streams() -> None:
    """Sans console (exécutable fenêtré), sys.stdout/stderr valent None et
    tout print ou journal planterait : on les redirige vers un fichier."""
    if sys.stdout is None or sys.stderr is None:
        log = open(_log_file(), "a", encoding="utf-8", buffering=1)  # noqa: SIM115
        sys.stdout = sys.stdout or log
        sys.stderr = sys.stderr or log


def _free_port() -> int:
    preferred = int(os.environ.get("BUDGET_PORT", "8765"))
    for port in (preferred, 0):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return s.getsockname()[1]
    raise RuntimeError("Aucun port local disponible")


def start_server(port: int):
    """Démarre le serveur local dans un fil et attend qu'il réponde."""
    import uvicorn

    from budget.web.app import create_app

    # log_config=None : pas de configuration de journal sur la console.
    config = uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="warning", log_config=None)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(200):
        if server.started:
            return server, url
        if not thread.is_alive():
            break
        time.sleep(0.05)
    raise RuntimeError("Le serveur local n'a pas démarré")


def _show_error(message: str) -> None:
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x10)
    else:
        print(message, file=sys.stderr)


def _run_window(url: str) -> bool:
    """Ouvre la fenêtre de l'application ; False si pywebview est absent."""
    try:
        import webview
    except ImportError:
        return False
    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.create_window(APP_NAME, url, width=1280, height=860, min_size=(800, 560), text_select=True)
    webview.start()  # rend la main quand la fenêtre est fermée
    return True


def _run_browser(url: str) -> None:
    import webbrowser

    webbrowser.open(url)
    print(f"Budget : {url}  (Ctrl+C pour quitter)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


def self_test() -> int:
    """Vérification sans fenêtre, utilisée après la construction de l'exécutable :
    le serveur démarre et la page d'accueil répond."""
    import tempfile

    previous = os.environ.get("BUDGET_DB")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        os.environ["BUDGET_DB"] = str(Path(tmp) / "test.sqlite")
        try:
            server, url = start_server(_free_port())
            with urllib.request.urlopen(url, timeout=10) as r:
                ok = r.status == 200 and "Budget" in r.read().decode("utf-8")
            server.should_exit = True
            time.sleep(0.5)
        finally:
            if previous is None:
                os.environ.pop("BUDGET_DB", None)
            else:
                os.environ["BUDGET_DB"] = previous
    print("selftest", "OK" if ok else "ÉCHEC")
    return 0 if ok else 1


def main() -> None:
    _quiet_streams()
    if "--selftest" in sys.argv:
        sys.exit(self_test())
    try:
        server, url = start_server(_free_port())
    except Exception as exc:  # noqa: BLE001
        _show_error(f"Budget n'a pas pu démarrer :\n{exc}\n\nJournal : {_log_file()}")
        raise
    try:
        shown = False
        if "--navigateur" not in sys.argv:
            try:
                shown = _run_window(url)
            except Exception as exc:  # noqa: BLE001 - ex. WebView2 absent : navigateur
                print(f"Fenêtre indisponible ({exc!r}), ouverture dans le navigateur", file=sys.stderr)
        if not shown:
            _run_browser(url)
    finally:
        server.should_exit = True


if __name__ == "__main__":
    main()
