"""Loopback-only bridge for pip, active only for a single authorized install."""
import io
import os
import zipfile
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


class PackageRelay(BaseHTTPRequestHandler):
    def do_GET(self):
        if not self.path.startswith(("/packages/simple/", "/packages/files/")):
            self.send_error(404)
            return
        status, kind, body = self.server.gateway.request("GET", self.path)
        if status == 200 and kind == "application/octet-stream":
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                self.server.free -= len(body) + sum(item.file_size for item in archive.infolist())
            if self.server.free < 0:
                self.server.error = "WORKSPACE_LIMIT"
                self.send_error(413)
                return
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def install(client, packages, timeout, workspace_bytes):
    target = Path("/workspace/.deps")
    if target.is_symlink():
        return "INVALID_TARGET"
    used = int(subprocess.check_output(["du", "-sk", "/workspace"]).split()[0]) * 1024
    with HTTPServer(("127.0.0.1", 0), PackageRelay) as relay:
        relay.gateway = client
        relay.free = workspace_bytes - used
        relay.error = ""
        thread = threading.Thread(target=relay.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            index = f"http://127.0.0.1:{relay.server_port}/packages/simple/"
            cmd = [sys.executable, "-I", "-B", "-m", "pip", "--isolated", "install",
                   "--index-url", index, "--trusted-host", "127.0.0.1", "--only-binary=:all:",
                   "--no-cache-dir", "--disable-pip-version-check", "--no-input", "--no-compile",
                   "--retries", "0", "--timeout", str(max(1, int(timeout))),
                   "--upgrade", "--target", str(target), *packages]
            proc = subprocess.run(cmd, timeout=timeout, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, env={**os.environ, "PIP_CONFIG_FILE": os.devnull})
            return relay.error or ("PIP_INSTALL_FAILED" if proc.returncode else "")
        except subprocess.TimeoutExpired:
            return "TIMEOUT"
        except OSError:
            return "PIP_INSTALL_FAILED"
        finally:
            relay.shutdown()
            thread.join()
