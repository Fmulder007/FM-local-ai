"""Точка входа: поднимает локальный сервер и открывает LocalAI в обычном браузере."""
import os
import sys
import time
import traceback
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

DATA_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "LocalAI")


def log(text):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(os.path.join(DATA_DIR, "log.txt"), "a", encoding="utf-8") as f:
        f.write(text + "\n")


def run_browser(url):
    """Открывает новую вкладку браузера и держит сервер, пока вкладка активна."""
    import server

    if not webbrowser.open_new_tab(url):
        raise RuntimeError("browser_open_failed")

    started = time.time()
    while True:
        if server.quit_event.wait(2):
            return
        now = time.time()
        last_ping = server.last_ping["t"]
        # В фоновых вкладках браузеры замедляют таймеры. Даём три минуты без ping.
        if last_ping and now - last_ping > 180:
            return
        if not last_ping and now - started > 60:
            return


def main():
    import engine
    import server
    _, url = server.start()
    try:
        run_browser(url)
    finally:
        # После закрытия вкладки LocalAI останавливаем Ollama, чтобы освободить видеопамять.
        engine.shutdown()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log(traceback.format_exc())
        raise
