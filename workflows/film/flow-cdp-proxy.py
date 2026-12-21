"""Forward the container's private network address to Chrome's loopback CDP port."""

import select
import socket
import socketserver


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.create_connection(("127.0.0.1", 9222), timeout=5) as chrome:
            chrome.settimeout(None)
            peers = {self.request: chrome, chrome: self.request}
            while True:
                readable, _, _ = select.select(list(peers), [], [])
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    peers[source].sendall(data)


if __name__ == "__main__":
    socketserver.ThreadingTCPServer.allow_reuse_address = True
    with socketserver.ThreadingTCPServer((socket.gethostbyname(socket.gethostname()), 9223), Relay) as server:
        server.daemon_threads = True
        server.serve_forever()
