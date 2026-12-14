"""The proxy relay against a fake upstream proxy in a thread. No browser, no network beyond loopback."""
import base64
import logging
import socket
import threading
import time
import unittest

from browser_lease.proxy import Relay

PASSWORD = "s3cretpw"
USER = "alice"
BASIC = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()


class FakeUpstream:
    """A proxy on loopback. `connect_reply`: the bytes it answers a CONNECT with (default 200); after a 200 it echoes.
    A plain request is answered with a 2-byte body and the connection closed. `heads` holds each connection's head."""

    def __init__(self, connect_reply=b"HTTP/1.1 200 Connection established\r\n\r\n"):
        self.connect_reply = connect_reply
        self.heads, self.connections, self.sockets = [], 0, []
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(16)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            self.sockets.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        buf = b""
        try:
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            head = buf.split(b"\r\n\r\n")[0]
            self.heads.append(head.decode())
            if head.startswith(b"CONNECT"):
                conn.sendall(self.connect_reply)
                if not self.connect_reply.startswith(b"HTTP/1.1 200"):
                    return
                while True:
                    data = conn.recv(4096)
                    if not data:
                        return
                    conn.sendall(data)
            else:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi")
        except OSError:
            pass
        finally:
            conn.close()

    def stop(self):
        self.listener.close()
        for conn in self.sockets:
            conn.close()


def recv_all(sock, timeout=3.0):
    sock.settimeout(timeout)
    out = b""
    try:
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                return out
            out += chunk
    except (socket.timeout, ConnectionResetError):
        return out


def recv_until(sock, marker, timeout=3.0):
    sock.settimeout(timeout)
    out = b""
    while marker not in out:
        chunk = sock.recv(4096)
        if not chunk:
            break
        out += chunk
    return out


def wait_for(check, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.01)
    return check()


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.upstream = FakeUpstream()
        self.addCleanup(self.upstream.stop)

    def relay(self, upstream=None, user=True):
        upstream = upstream or self.upstream
        auth = f"{USER}:{PASSWORD}@" if user else ""
        relay = Relay(f"http://{auth}127.0.0.1:{upstream.port}")
        port = relay.start()
        self.addCleanup(relay.close)
        return relay, port

    def client(self, port):
        sock = socket.create_connection(("127.0.0.1", port), timeout=3)
        self.addCleanup(sock.close)
        return sock

    def test_connect_carries_credentials_and_tunnels(self):
        _relay, port = self.relay()
        sock = self.client(port)
        request = b"CONNECT example.test:443 HTTP/1.1\r\nHost: example.test:443\r\nProxy-Connection: keep-alive\r\n\r\n"
        sock.sendall(request)
        reply = recv_until(sock, b"\r\n\r\n")
        self.assertEqual(reply, b"HTTP/1.1 200 Connection established\r\n\r\n")
        sock.sendall(b"hello tls")
        self.assertEqual(recv_until(sock, b"hello tls"), b"hello tls")
        head = self.upstream.heads[0]
        self.assertTrue(head.startswith("CONNECT example.test:443 HTTP/1.1"))
        self.assertIn(f"Proxy-Authorization: Basic {BASIC}", head)
        self.assertIn("Host: example.test:443", head)

    def test_no_credentials_sends_no_header(self):
        _relay, port = self.relay(user=False)
        sock = self.client(port)
        sock.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
        recv_until(sock, b"\r\n\r\n")
        self.assertNotIn("Proxy-Authorization", self.upstream.heads[0])

    def test_407_reaches_the_client_unchanged(self):
        reply = b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic\r\n\r\n"
        upstream = FakeUpstream(connect_reply=reply)
        self.addCleanup(upstream.stop)
        _relay, port = self.relay(upstream)
        sock = self.client(port)
        sock.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
        self.assertEqual(recv_all(sock), reply)

    def test_absolute_request_replaces_proxy_headers(self):
        _relay, port = self.relay()
        sock = self.client(port)
        sock.sendall(b"GET http://example.test/x HTTP/1.1\r\nHost: example.test\r\nProxy-Authorization: Basic WRONG\r\n"
                     b"Proxy-Connection: keep-alive\r\nConnection: keep-alive\r\nAccept: */*\r\n\r\n")
        self.assertTrue(recv_all(sock).endswith(b"\r\n\r\nhi"))
        head = self.upstream.heads[0]
        self.assertTrue(head.startswith("GET http://example.test/x HTTP/1.1"))
        self.assertNotIn("WRONG", head)
        self.assertNotIn("Proxy-Connection", head)
        self.assertNotIn("keep-alive", head)
        self.assertEqual(head.count("Proxy-Authorization"), 1)
        self.assertIn(f"Proxy-Authorization: Basic {BASIC}", head)
        self.assertIn("Connection: close", head)
        self.assertIn("Accept: */*", head)

    def test_bad_requests_get_400(self):
        _relay, port = self.relay()
        cases = [b"NONSENSE\r\n\r\n",
                 b"GET /relative HTTP/1.1\r\n\r\n",
                 b"CONNECT no-port HTTP/1.1\r\n\r\n",
                 b"CONNECT a b:443 HTTP/1.1\r\n\r\n",
                 b"GET https://example.test/ HTTP/1.1\r\n\r\n",
                 b"GET http://example.test/ HTTP/1.1\r\nX: " + b"a" * 70_000 + b"\r\n\r\n"]
        for request in cases:
            with self.subTest(request=request[:30]):
                sock = self.client(port)
                try:
                    sock.sendall(request)
                except OSError:
                    pass
                self.assertTrue(recv_all(sock).startswith(b"HTTP/1.1 400"))
        self.assertEqual(self.upstream.connections, 0)

    def test_bytes_count_both_ways_and_take_resets(self):
        relay, port = self.relay()
        sock = self.client(port)
        request = b"CONNECT example.test:443 HTTP/1.1\r\n\r\n"
        sock.sendall(request)
        recv_until(sock, b"\r\n\r\n")
        sock.sendall(b"x" * 1000)
        recv_until(sock, b"x" * 1000)
        upstream_head = len(self.upstream.heads[0]) + 4
        reply = len(b"HTTP/1.1 200 Connection established\r\n\r\n")
        expected = upstream_head + reply + 1000 + 1000
        self.assertTrue(wait_for(lambda: relay.bytes >= expected))
        self.assertEqual(relay.take_bytes(), expected)
        self.assertEqual(relay.take_bytes(), 0)

    def test_each_client_connection_opens_its_own_upstream_connection(self):
        _relay, port = self.relay()
        for _ in range(2):
            sock = self.client(port)
            sock.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
            recv_until(sock, b"\r\n\r\n")
        self.assertTrue(wait_for(lambda: self.upstream.connections == 2))

    def test_unreachable_upstream_answers_502(self):
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        port_dead = dead.getsockname()[1]
        dead.close()
        relay = Relay(f"http://{USER}:{PASSWORD}@127.0.0.1:{port_dead}")
        port = relay.start()
        self.addCleanup(relay.close)
        sock = self.client(port)
        sock.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
        self.assertTrue(recv_all(sock).startswith(b"HTTP/1.1 502"))

    def test_close_ends_open_tunnels_and_is_idempotent(self):
        relay, port = self.relay()
        sock = self.client(port)
        sock.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
        recv_until(sock, b"\r\n\r\n")
        started = time.monotonic()
        relay.close()
        relay.close()
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(recv_all(sock), b"")
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1)

    def test_only_loopback_is_listened_on(self):
        relay, _port = self.relay()
        self.assertEqual(relay._listener.getsockname()[0], "127.0.0.1")

    def test_other_schemes_raise_without_the_password(self):
        for url in (f"https://{USER}:{PASSWORD}@proxy.test:8000", f"socks5://{USER}:{PASSWORD}@proxy.test:1080",
                    f"{USER}:{PASSWORD}@proxy.test:8000"):
            with self.subTest(url=url.split("@")[0][:8]), self.assertRaises(ValueError) as raised:
                Relay(url)
            self.assertNotIn(PASSWORD, str(raised.exception))

    def test_credentials_in_no_log_record_or_exception(self):
        upstream = FakeUpstream(connect_reply=b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
        self.addCleanup(upstream.stop)
        relay, port = self.relay(upstream)
        with self.assertLogs("browser_lease", level=logging.DEBUG) as logs:
            logging.getLogger("browser_lease").debug("start")
            for request in (b"CONNECT example.test:443 HTTP/1.1\r\n\r\n", b"BAD\r\n\r\n",
                            b"GET http://example.test/ HTTP/1.1\r\n\r\n"):
                sock = self.client(port)
                sock.sendall(request)
                recv_all(sock)
            relay.close()
        text = "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in logs.records)
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn(BASIC, text)

    def test_unquoted_credentials(self):
        relay = Relay(f"http://{'us%40er:p%3Ass'}@127.0.0.1:{self.upstream.port}")
        port = relay.start()
        self.addCleanup(relay.close)
        sock = self.client(port)
        sock.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
        recv_until(sock, b"\r\n\r\n")
        expected = base64.b64encode(b"us@er:p:ss").decode()
        self.assertIn(f"Basic {expected}", self.upstream.heads[0])


if __name__ == "__main__":
    unittest.main()
