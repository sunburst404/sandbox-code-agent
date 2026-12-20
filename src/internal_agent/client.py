"""One HTTP request per connection to the task's private Unix socket."""
import json
import socket
from http.client import HTTPConnection


SOCKET_PATH = "/run/agent/gateway.sock"


class Connection(HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SOCKET_PATH)


class GatewayClient:
    token = ""

    def request(self, method, path, body=None):
        conn = Connection("gateway", timeout=3610)
        try:
            conn.request(method, path, body, {"Authorization": "Bearer " + self.token})
            response = conn.getresponse()
            return response.status, response.getheader("Content-Type"), response.read()
        finally:
            conn.close()

    def post(self, path, **payload):
        status, _, data = self.request("POST", path, json.dumps(payload, ensure_ascii=False).encode())
        if status != 200:
            raise RuntimeError(f"Gateway {path} failed ({status})")
        return json.loads(data)

    def task(self):
        reply = self.post("/task")
        self.token = reply["token"]
        return reply["task"]
