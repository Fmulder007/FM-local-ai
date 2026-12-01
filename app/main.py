"""Точка входа: запускает постоянный локальный сервер и открывает LocalAI в браузере."""
import os
import sys
import traceback
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "LocalAI")


def log(text):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(os.path.join(DATA_DIR, "log.txt"), "a", encoding="utf-8") as f:
        f.write(text + "\n")


def open_browser(url):
    if not webbrowser.open_new_tab(url):
        raise RuntimeError("browser_open_failed")


def main():
    import engine
    import server
    existing = server.running_url()
    if existing:
        open_browser(existing)
        return
    try:
        srv, url = server.start()
    except OSError:
        existing = server.running_url()
        if existing:
            open_browser(existing)
            return
        raise
    try:
        open_browser(url)
        server.quit_event.wait()
    finally:
        srv.shutdown()
        srv.server_close()
        engine.shutdown()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log(traceback.format_exc())
        raise
