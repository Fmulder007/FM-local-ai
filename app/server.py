"""Локальный HTTP-сервер: отдаёт интерфейс и JSON API. Только 127.0.0.1 + токен сессии."""
import json
import mimetypes
import os
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import catalog
import engine
import hw
import library
import websearch

DONATE_URL = "https://dalink.to/olegche"
UI_DIR = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "ui")
TOKEN = secrets.token_urlsafe(24)

_hw_cache = {}
_updates = {"t": 0.0, "data": None}
UPDATES_TTL = 3600
last_ping = {"t": 0.0}
quit_event = threading.Event()   # страница просит закрыть программу (после полного удаления)


def get_hw(refresh=False):
    if refresh or "hw" not in _hw_cache:
        _hw_cache["hw"] = hw.detect()
    return _hw_cache["hw"]


def build_state(refresh=False):
    engine.wake()
    eng = engine.status()
    paths = engine.paths()
    info = dict(get_hw(refresh), disk_free_gb=paths["models"]["free_gb"])
    return {
        "hw": info,
        "engine": eng,
        "paths": paths,
        "installed": engine.models(),
        "models": catalog.recommend(info, eng["installed"],
                                    None if paths["same_drive"] else paths["engine"]["free_gb"]),
        "demo": engine.DEMO,
    }


# История чатов и генерация принадлежат серверу, а не вкладке браузера.
CHATS_DIR = os.path.join(engine.DATA_DIR, "chats")
_chat_lock = threading.RLock()
_chat_tasks = {}


def _chat_file(chat_id):
    chat_id = str(chat_id or "")
    if not chat_id or len(chat_id) > 80 or not all(c.isalnum() or c in "-_" for c in chat_id):
        raise ValueError("bad_chat_id")
    return os.path.join(CHATS_DIR, chat_id + ".json")


def _write_chat_locked(chat):
    os.makedirs(CHATS_DIR, exist_ok=True)
    chat["updated_at"] = time.time()
    path = _chat_file(chat.get("id"))
    # Уникальный временный файл: не пересекается с остатками прошлой записи.
    temp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(chat, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        # На Windows файл истории иногда кратковременно занят антивирусом или
        # читателем. Повторяем замену, не оставляя запись в полусостоянии.
        for attempt in range(5):
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        try:
            os.remove(temp)
        except FileNotFoundError:
            pass


def _read_chat(chat_id):
    try:
        path = _chat_file(chat_id)
    except ValueError:
        return None
    # Пока идёт генерация, память сервера — актуальный источник ответа.
    # Чтение и замена JSON используют одну блокировку.
    with _chat_lock:
        task = _chat_tasks.get(chat_id)
        if task:
            return json.loads(json.dumps(task["chat"], ensure_ascii=False))
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None


def _list_chats():
    result = []
    try:
        names = [n for n in os.listdir(CHATS_DIR) if n.endswith(".json")]
    except OSError:
        return result
    for name in names:
        chat_id = name[:-5]
        chat = _read_chat(chat_id)
        if not isinstance(chat, dict):
            continue
        generation = chat.get("generation") or {}
        if generation.get("state") in ("queued", "loading", "running") and chat_id not in _chat_tasks:
            generation["state"] = "interrupted"
            generation["error"] = "server_restarted"
            try:
                with _chat_lock:
                    _write_chat_locked(chat)
            except OSError:
                pass
        result.append(chat)
    result.sort(key=lambda c: c.get("updated_at", 0), reverse=True)
    return result


def _save_user_chat(chat):
    if not isinstance(chat, dict) or not isinstance(chat.get("messages"), list):
        return False
    chat_id = str(chat.get("id") or "")
    try:
        _chat_file(chat_id)
    except ValueError:
        return False
    with _chat_lock:
        if chat_id in _chat_tasks:
            return False
        try:
            _write_chat_locked(chat)
        except OSError:
            return False
    return True


def _task_save(task):
    with _chat_lock:
        try:
            _write_chat_locked(task["chat"])
            return True
        except OSError:
            # Сбой диска не должен останавливать получение токенов от Ollama.
            return False


def _task_status(task, state, error=None):
    with _chat_lock:
        task["chat"]["generation"] = {
            "state": state,
            "model": task["model"],
            "error": error or "",
            "speed": task.get("speed", 0),
        }
        try:
            _write_chat_locked(task["chat"])
            return True
        except OSError:
            return False


def _stop_chat(chat_id):
    with _chat_lock:
        task = _chat_tasks.get(chat_id)
        if not task:
            return False
        task["stop"].set()
        response = task.get("response")
    if response:
        try:
            response.close()
        except Exception:
            pass
    return True


def _stop_all_chats():
    with _chat_lock:
        tasks = list(_chat_tasks.items())
    for chat_id, _ in tasks:
        _stop_chat(chat_id)
    for _, task in tasks:
        task["thread"].join(timeout=5)


def _run_chat_task(task, data):
    chat = task["chat"]
    messages = list(data.get("messages") or [])
    reply = chat["messages"][-1]
    model = task["model"]
    error = ""
    terminal = "done"
    last_save = time.monotonic()

    def save_if_due(force=False):
        nonlocal last_save
        now = time.monotonic()
        if force or now - last_save >= 0.75:
            _task_save(task)
            last_save = now

    try:
        if engine.DEMO:
            websearch.log_event("WEB_TOOLS unavailable: demo mode")
            _task_status(task, "loading")
            time.sleep(1.0)
            _task_status(task, "running")
            if data.get("think"):
                for word in "Пользователь спрашивает… Подумаю, как ответить коротко. / Thinking it over…".split(" "):
                    if task["stop"].is_set():
                        terminal = "stopped"
                        break
                    with _chat_lock:
                        reply["thinking"] = reply.get("thinking", "") + word + " "
                    save_if_due()
                    time.sleep(0.12)
            demo_text = "Это демо-режим: ответ имитирован. Markdown работает: print('hello')"
            if terminal != "stopped":
                for i in range(0, len(demo_text), 4):
                    if task["stop"].is_set():
                        terminal = "stopped"
                        break
                    with _chat_lock:
                        reply["content"] = reply.get("content", "") + demo_text[i:i + 4]
                    save_if_due()
                    time.sleep(0.03)
        else:
            if not engine.loaded(model):
                _task_status(task, "loading")
            if not engine.ensure_running():
                raise RuntimeError("engine_not_running")
            caps = engine.caps(model)
            reply_language = data.get("reply_lang")
            language_prompt = {
                "ru": "Отвечай пользователю на русском языке. Если он явно просит другой язык, выполни эту просьбу.",
                "en": "Reply to the user in English. If they explicitly request another language, follow that request.",
            }.get(reply_language)
            if language_prompt:
                messages.insert(0, {"role": "system", "content": language_prompt})
            use_web_tools = "tools" in caps
            if use_web_tools:
                websearch.log_event(f"WEB_TOOLS enabled model={model}")
            else:
                websearch.log_event(f"WEB_TOOLS disabled model={model}: model has no tools capability")
            if use_web_tools:
                messages.insert(1 if language_prompt else 0, {
                    "role": "system",
                    "content": websearch.system_prompt(),
                })
            if "vision" not in caps:
                messages = [{k: v for k, v in m.items() if k != "images"} for m in messages]

            with engine.model_session(model):
                if task["stop"].is_set():
                    terminal = "stopped"
                else:
                    _task_status(task, "running")
                    tools_used = 0
                    rounds = websearch.MAX_TOOL_ROUNDS + 1 if use_web_tools else 1
                    for tool_round in range(rounds):
                        if task["stop"].is_set():
                            terminal = "stopped"
                            break
                        body = {
                            "model": model,
                            "messages": messages,
                            "stream": True,
                            "keep_alive": -1,
                        }
                        if use_web_tools and tool_round < websearch.MAX_TOOL_ROUNDS:
                            body["tools"] = websearch.TOOLS
                        if "think" in caps:
                            body["think"] = bool(data.get("think"))
                        req = urllib.request.Request(
                            engine.BASE + "/api/chat",
                            data=json.dumps(body).encode(),
                            headers={"Content-Type": "application/json"},
                        )
                        round_content = ""
                        round_thinking = ""
                        tool_calls = []
                        with urllib.request.urlopen(req, timeout=600) as resp:
                            task["response"] = resp
                            for line in resp:
                                if task["stop"].is_set():
                                    terminal = "stopped"
                                    break
                                if not line.strip():
                                    continue
                                item = json.loads(line)
                                if item.get("error"):
                                    raise RuntimeError(item["error"])
                                msg = item.get("message") or {}
                                with _chat_lock:
                                    if msg.get("content"):
                                        chunk = msg["content"]
                                        reply["content"] = reply.get("content", "") + chunk
                                        round_content += chunk
                                    if msg.get("thinking"):
                                        reply["thinking"] = reply.get("thinking", "") + msg["thinking"]
                                        round_thinking += msg["thinking"]
                                if msg.get("tool_calls"):
                                    tool_calls.extend(msg["tool_calls"])
                                if item.get("done") and item.get("eval_count") and item.get("eval_duration"):
                                    task["speed"] = item["eval_count"] / (item["eval_duration"] / 1e9)
                                save_if_due()
                        task["response"] = None
                        if terminal == "stopped":
                            break

                        clean_content = round_content
                        if use_web_tools and not tool_calls:
                            tool_calls, clean_content = websearch.extract_text_tool_calls(round_content)
                            if tool_calls:
                                # Qwen3 иногда выдаёт вызов инструмента как текстовый блок.
                                with _chat_lock:
                                    current = reply.get("content", "")
                                    if current.endswith(round_content):
                                        reply["content"] = current[:-len(round_content)] + clean_content if round_content else current
                        if use_web_tools and not tool_calls:
                            tool_calls, clean_thinking = websearch.extract_text_tool_calls(round_thinking)
                            if tool_calls:
                                # Резервный разбор также нужен, если Qwen3 вывела XML вызова
                                # в поле thinking, а не в обычный content.
                                raw_thinking = round_thinking
                                round_thinking = clean_thinking
                                with _chat_lock:
                                    current = reply.get("thinking", "")
                                    if raw_thinking and current.endswith(raw_thinking):
                                        reply["thinking"] = current[:-len(raw_thinking)] + clean_thinking
                        if use_web_tools and not tool_calls and tools_used == 0:
                            query = websearch.implicit_search_query(round_thinking, messages)
                            if query:
                                # Если модель словами сообщила, что собирается искать,
                                # но не сформировала машинный вызов, выполняем поиск по вопросу.
                                tool_calls = [{
                                    "type": "function",
                                    "function": {
                                        "name": "web_search",
                                        "arguments": {"query": query},
                                    },
                                }]
                        if not tool_calls:
                            if use_web_tools and tools_used == 0:
                                websearch.log_event("MODEL completed without requesting a web tool")
                            break

                        websearch.log_event(f"MODEL requested web_tools count={len(tool_calls)}")
                        messages.append({
                            "role": "assistant",
                            "thinking": round_thinking,
                            "content": clean_content,
                            "tool_calls": tool_calls,
                        })
                        for call in tool_calls:
                            function = call.get("function") or {}
                            name = str(function.get("name") or "")
                            arguments = function.get("arguments") or {}
                            if isinstance(arguments, str):
                                try:
                                    arguments = json.loads(arguments)
                                except ValueError:
                                    arguments = {}
                            if tools_used >= websearch.MAX_TOOL_CALLS:
                                result = json.dumps({
                                    "ok": False,
                                    "error": "Достигнут предел вызовов веб-инструментов для одного ответа.",
                                }, ensure_ascii=False)
                            else:
                                result = websearch.execute_tool(name, arguments)
                                tools_used += 1
                                if name == "web_search":
                                    try:
                                        search_result = json.loads(result)
                                    except (TypeError, ValueError):
                                        search_result = {}
                                    if search_result.get("ok") is not True:
                                        detail = search_result.get("error") or "Сервис не вернул результаты."
                                        raise RuntimeError("Веб-поиск не выполнен: " + str(detail))
                            messages.append({
                                "role": "tool",
                                "tool_name": name,
                                "content": result,
                            })
                        save_if_due(force=True)
    except Exception as e:  # noqa: BLE001
        if task["stop"].is_set():
            terminal = "stopped"
        else:
            terminal = "error"
            error = str(e)
            reply["error"] = error
    finally:
        task["response"] = None
        _task_status(task, terminal, error)
        with _chat_lock:
            _chat_tasks.pop(chat.get("id"), None)


def _start_chat(data):
    model = str(data.get("model") or "")
    chat = data.get("chat")
    messages = data.get("messages")
    if not model or not isinstance(chat, dict) or not isinstance(chat.get("messages"), list) or not isinstance(messages, list):
        return {"error": "bad_request"}, 400
    chat = json.loads(json.dumps(chat, ensure_ascii=False))
    chat_id = str(chat.get("id") or "")
    try:
        _chat_file(chat_id)
    except ValueError:
        return {"error": "bad_chat_id"}, 400
    if not chat["messages"] or chat["messages"][-1].get("role") != "assistant":
        return {"error": "missing_reply_placeholder"}, 400
    if not engine.DEMO and model not in {m["id"] for m in engine.models()}:
        return {"error": "unknown_model"}, 404
    task = {"chat": chat, "model": model, "stop": threading.Event(), "response": None}
    with _chat_lock:
        if any(t["thread"].is_alive() for t in _chat_tasks.values()):
            return {"error": "generation_busy"}, 409
        chat["generation"] = {"state": "queued", "model": model, "error": ""}
        try:
            _write_chat_locked(chat)
        except OSError:
            # Запускаем ответ даже при временной блокировке файла: дальше история
            # будет сохраняться повторно, а состояние доступно из памяти сервера.
            pass
        thread = threading.Thread(target=_run_chat_task, args=(task, data), daemon=True)
        task["thread"] = thread
        _chat_tasks[chat_id] = task
        thread.start()
    return {"ok": True, "state": "queued"}, 202


class Handler(BaseHTTPRequestHandler):
    server_version = "LocalAI"
    # HTTP/1.1 для JSON API и раздачи файлов интерфейса.
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # --- утилиты ---
    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode())

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _guard(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            self.close_connection = True  # тело запроса не прочитано — соединение не переиспользуем
            self._send(403, b"forbidden", "text/plain")
            return False
        if self.path.startswith("/api/") and self.headers.get("X-Token") != TOKEN:
            self.close_connection = True
            self._json({"error": "forbidden"}, 403)
            return False
        return True

    # --- маршруты ---
    def do_GET(self):
        if not self._guard():
            return
        path, _, query = self.path.partition("?")
        if path == "/api/state":
            return self._json(build_state("refresh" in query))
        if path == "/api/chats":
            return self._json({"chats": _list_chats()})
        if path == "/api/chat/state":
            chat_id = urllib.parse.parse_qs(query).get("id", [""])[0]
            chat = _read_chat(chat_id)
            if not chat:
                return self._json({"error": "chat_not_found"}, 404)
            reply = chat.get("messages", [])[-1] if chat.get("messages") else None
            return self._json({"id": chat_id, "reply": reply,
                               "generation": chat.get("generation") or {"state": "done"}})
        if path == "/api/library/search":
            params = urllib.parse.parse_qs(query)
            try:
                result = library.search(params.get("q", [""])[0], params.get("page", [1])[0],
                                        "refresh" in params)
                return self._json(result)
            except Exception as e:  # noqa: BLE001
                return self._json({"error": str(e)}, 502)
        if path == "/api/library/tags":
            params = urllib.parse.parse_qs(query)
            try:
                rows = library.tags(params.get("name", [""])[0], "refresh" in params)
                hw_info = get_hw()
                paths = engine.paths()
                engine_need = 0 if engine.status()["installed"] else catalog.ENGINE_DISK_GB
                assessed = []
                for item in rows:
                    size = item.get("size_gb")
                    if size is None or item.get("cloud"):
                        assessed.append({**item, "mode": "unknown", "disk_ok": False, "fits": False})
                        continue
                    mode = catalog.rate({"size": size}, hw_info)
                    if paths["same_drive"]:
                        disk_ok = paths["models"]["free_gb"] >= size + engine_need + 1
                    else:
                        disk_ok = (paths["models"]["free_gb"] >= size + 1
                                   and paths["engine"]["free_gb"] >= engine_need + 1)
                    fits = disk_ok and mode != "no"
                    assessed.append({**item, "mode": mode, "disk_ok": disk_ok, "fits": fits})
                return self._json({"model": params.get("name", [""])[0], "tags": assessed})
            except Exception as e:  # noqa: BLE001
                return self._json({"error": str(e)}, 502)
        if path == "/api/model":
            name = urllib.parse.parse_qs(query).get("name", [""])[0]
            info = engine.model_info(name)
            return self._json(info or {"error": "not_found"}, 200 if info else 404)
        if path == "/api/updates":
            # Сеть (GitHub, реестр Ollama) — не чаще раза в час, если не попросили явно.
            if "force" in query or not _updates["data"] or time.time() - _updates["t"] > UPDATES_TTL:
                _updates["data"], _updates["t"] = engine.check_updates(), time.time()
            return self._json(_updates["data"])
        if path == "/api/job":
            return self._json(engine.current_job())
        if path == "/api/uninstall":
            return self._json(engine.uninstall_info())
        if path == "/api/ping":
            last_ping["t"] = time.time()
            return self._json({"ok": True})
        rel = "index.html" if path == "/" else path.lstrip("/")
        full = os.path.normpath(os.path.join(UI_DIR, rel))
        if not full.startswith(UI_DIR) or not os.path.isfile(full):
            return self._send(404, b"not found", "text/plain")
        data = open(full, "rb").read()
        if rel == "index.html":
            data = data.replace(b"__TOKEN__", TOKEN.encode())
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        self._send(200, data, ctype + ("; charset=utf-8" if ctype.startswith("text/") or ctype.endswith("javascript") else ""))

    def do_POST(self):
        if not self._guard():
            return
        data = self._body()
        if self.path == "/api/setup":
            model = str(data.get("model") or "").strip()
            if not library.valid_model_reference(model):
                return self._json({"error": "bad_model_name"}, 400)
            return self._json({"started": engine.start_setup(model)})
        if self.path == "/api/update":
            model = data.get("model")
            if model and model not in {m["id"] for m in engine.models()}:
                return self._json({"error": "unknown_model"}, 400)
            _updates["data"] = None
            return self._json({"started": engine.start_update(model)})
        if self.path in ("/api/paths/check", "/api/paths"):
            kind = data.get("kind")
            if kind not in ("engine", "models"):
                return self._json({"error": "bad_kind"}, 400)
            chk = engine.check_dir(kind, data.get("path", ""))
            if self.path == "/api/paths/check" or not chk["ok"]:
                return self._json(chk)
            if chk["same"]:
                return self._json({"ok": True, "job": False})
            if kind == "engine":
                ok = engine.set_engine_dir(chk["path"])
                return self._json({"ok": ok, "job": ok and engine.status()["installed"], **({} if ok else {"error": "busy"})})
            move = bool(data.get("move"))
            ok = engine.set_models_dir(chk["path"], move)
            return self._json({"ok": ok, "job": ok and move, **({} if ok else {"error": "busy"})})
        if self.path == "/api/cancel":
            engine.cancel()
            return self._json({"ok": True})
        if self.path == "/api/delete":
            return self._json({"ok": engine.delete_model(data.get("model", ""))})
        if self.path == "/api/uninstall":
            return self._json({"started": engine.start_uninstall(data.get("parts") or [])})
        if self.path == "/api/quit":
            _stop_all_chats()
            self._json({"ok": True})
            threading.Timer(0.3, quit_event.set).start()
            return
        if self.path == "/api/model/select":
            model = data.get("model", "")
            if model not in {m["id"] for m in engine.models()}:
                return self._json({"error": "unknown_model"}, 404)
            try:
                engine.activate_model(model)
                return self._json({"ok": True})
            except Exception as e:  # noqa: BLE001
                return self._json({"error": str(e)}, 500)
        if self.path == "/api/help":
            webbrowser.open(DONATE_URL)
            return self._json({"ok": True})
        if self.path == "/api/chats/save":
            return self._json({"ok": _save_user_chat(data.get("chat"))})
        if self.path == "/api/chats/delete":
            chat_id = str(data.get("chat_id") or "")
            if not chat_id:
                return self._json({"error": "bad_chat_id"}, 400)
            if _stop_chat(chat_id):
                return self._json({"error": "generation_running"}, 409)
            try:
                os.remove(_chat_file(chat_id))
            except FileNotFoundError:
                pass
            return self._json({"ok": True})
        if self.path == "/api/chat/stop":
            return self._json({"ok": _stop_chat(str(data.get("chat_id") or ""))})
        if self.path == "/api/chat":
            result, code = _start_chat(data)
            return self._json(result, code)
        self._send(404, b"not found", "text/plain")



class Server(ThreadingHTTPServer):
    # Без SO_REUSEADDR: на Windows с ним сервер молча садится на занятый порт рядом с чужим.
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


# Постоянный порт: localStorage (чаты, тема, модель) привязан к origin вместе с портом.
DEFAULT_PORT = 28765


def running_url():
    """Возвращает адрес уже работающего экземпляра LocalAI на ожидаемом порту."""
    port = int(os.environ.get("LOCALAI_PORT") or DEFAULT_PORT)
    url = f"http://127.0.0.1:{port}/"
    try:
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            page = resp.read().decode("utf-8", "replace")
        if '<title>Local AI</title>' in page and '<meta name="token" content="' in page:
            return url
    except Exception:
        pass
    return None


def start():
    port = int(os.environ.get("LOCALAI_PORT") or DEFAULT_PORT)
    srv = Server(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=get_hw, daemon=True).start()
    threading.Thread(target=engine.wake, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/"
