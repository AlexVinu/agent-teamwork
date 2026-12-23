"""Short-lived loopback wizard. No project, login or account access."""

import hmac
import json
import secrets
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import TCPServer


def launch(install, preflight, scan, python, entry, intel, bundled=False):
    token = secrets.token_urlsafe(32)
    state = {
        "phase": "ready",
        "message": "",
        "clients": scan(),
        "registered": [],
        "intel": intel,
        "bundled": bundled,
        "upgrade": entry.is_file(),
    }
    try:
        preflight()
    except ValueError as error:
        state.update(phase="blocked", message=str(error))

    def progress(line):
        print(line, flush=True)
        state.update(message=line)

    def registered(name):
        state["registered"] = [*state["registered"], name]

    def worker(names):
        try:
            if not isinstance(names, dict) or not isinstance(
                names.get("shortcut"), bool
            ):
                raise TypeError("Неверные параметры установки")
            install(
                names.get("clients"),
                progress,
                create_shortcut=names["shortcut"],
                registered=registered,
                tools=intel and names.get("tools") is True,
            )
            state.update(phase="done")
        except (
            TypeError,
            ValueError,
            OSError,
            RuntimeError,
            subprocess.SubprocessError,
        ) as error:
            print(error, flush=True)
            state.update(
                phase="error",
                message=state["message"] + ". Ошибка. Подробности в терминале.",
            )

    class Handler(BaseHTTPRequestHandler):
        timeout = 4

        def log_message(self, *args):
            pass

        def respond(self, data, mime):
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
            )
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path != "/" or self.headers.get("Host") != host:
                return self.send_error(404)
            self.respond(
                Path(__file__).with_name("setup.html").read_bytes(), "text/html"
            )

        def do_POST(self):
            if (
                self.headers.get("Host") != host
                or self.headers.get("Origin") != origin
                or not hmac.compare_digest(
                    self.headers.get("Authorization", "").encode(), token.encode()
                )
            ):
                return self.send_error(403)
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 <= n <= 256:
                    raise ValueError
                data = json.loads(self.rfile.read(n) or b"null")
            except (ValueError, UnicodeError):
                return self.send_error(400)
            if self.path == "/scan" and state["phase"] in ("ready", "error"):
                state.update(clients=scan())
            elif self.path == "/start" and state["phase"] in ("ready", "error"):
                state.update(phase="running")
                threading.Thread(target=worker, args=(data,)).start()
            elif self.path == "/open" and state["phase"] == "done":
                state.update(phase="opening")
            elif self.path == "/close" and state["phase"] != "running":
                state.update(phase="closed")
            elif self.path != "/status":
                return self.send_error(409)
            self.respond(json.dumps(state).encode(), "application/json")

    # HTTPServer performs a blocking reverse DNS lookup even for loopback.
    with TCPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 1
        host = f"127.0.0.1:{server.server_address[1]}"
        origin = "http://" + host
        url = origin + "/#" + token
        print("Оставьте терминал открытым до завершения установки.", flush=True)
        if not webbrowser.open(url):
            raise ValueError("Не удалось открыть браузер. Используйте графический установщик.")
        deadline = time.monotonic() + 1800
        while state["phase"] not in ("opening", "closed") and (
            state["phase"] == "running" or time.monotonic() < deadline
        ):
            server.handle_request()
            if state["phase"] == "running":
                deadline = time.monotonic() + 1800
    if state["phase"] == "opening":
        subprocess.run([python, "-IB", "-X", "utf8", entry, "desktop"], check=True)
