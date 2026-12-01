"""Только сервер без окна — для отладки интерфейса в браузере. LOCALAI_DEMO=1 LOCALAI_PORT=8765"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server

srv, url = server.start()
print(url, flush=True)
try:
    server.quit_event.wait()
finally:
    srv.shutdown()
    srv.server_close()
