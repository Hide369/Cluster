"""中継サーバー（server.py）のテスト。

偽のColab側（認証プロキシ＋vLLMの振る舞いを真似た小さなHTTPサーバー）を立て、
中継サーバーを実際に通して確かめる。外部への通信はしない。

実行: python -m unittest discover -s chat_ui/tests
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402  (上で読み込み先を足してから読む)

API_KEY = "test-key"
MODEL = "qwen3-14b-w4a16"
SSE_CHUNKS = [
    {"choices": [{"delta": {"reasoning": "考え中"}, "finish_reason": None}]},
    {"choices": [{"delta": {"content": "東京です。"}, "finish_reason": "stop"}]},
    {"choices": [], "usage": {"completion_tokens": 5}},
]


class FakeColabHandler(BaseHTTPRequestHandler):
    """Colab側の /chat/v1/... を真似る。受け取ったリクエストを server.received に残す。"""

    server: "FakeColabServer"

    def log_message(self, format, *args):  # noqa: A002
        pass

    def _record(self, body: bytes | None) -> None:
        self.server.received.append(
            {"method": self.command, "path": self.path, "headers": dict(self.headers), "body": body}
        )

    def _authorized(self) -> bool:
        if self.headers.get("Authorization") == f"Bearer {API_KEY}":
            return True
        self._send(401, {"error": "unauthorized"})
        return False

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self._record(None)
        if not self._authorized():
            return
        if self.path == "/chat/v1/models":
            self._send(200, {"object": "list", "data": [{"id": MODEL}]})
        else:
            self._send(404, {"error": "unknown route"})

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self._record(body)
        if not self._authorized():
            return
        if self.path != "/chat/v1/chat/completions":
            self._send(404, {"error": "unknown route"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        if self.server.node_header is not None:
            # ロードバランサー（cluster_lb）が付けるヘッダーを真似る
            self.send_header("X-Vllm-Node", self.server.node_header)
        if self.server.route_header is not None:
            self.send_header("X-Vllm-Route", self.server.route_header)
        self.end_headers()
        for chunk in self.server.sse_chunks:
            self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.close_connection = True


class FakeColabServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), FakeColabHandler)
        self.received: list[dict] = []
        self.sse_chunks = SSE_CHUNKS
        self.node_header: str | None = None
        self.route_header: str | None = None


def start_in_thread(httpd) -> None:
    # 停止（shutdown）を待つ間隔を既定の0.5秒より短くし、テスト全体を速くする
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()


def unused_port() -> int:
    """接続を拒否される（誰も待ち受けていない）ポートを得る。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ParseEnvFileTest(unittest.TestCase):
    def test_reads_values_and_skips_comments_and_blank_lines(self):
        text = "# コメント\n\nVLLM_CHAT_URL=https://a.example/chat\nexport VLLM_API_KEY='abc'\nVLLM_CHAT_MODEL=\"m\"\n"
        self.assertEqual(
            server.parse_env_file(text),
            {"VLLM_CHAT_URL": "https://a.example/chat", "VLLM_API_KEY": "abc", "VLLM_CHAT_MODEL": "m"},
        )

    def test_keeps_equals_signs_inside_value(self):
        self.assertEqual(server.parse_env_file("VLLM_API_KEY=a=b=c"), {"VLLM_API_KEY": "a=b=c"})

    def test_ignores_lines_without_equals(self):
        self.assertEqual(server.parse_env_file("NOT_A_PAIR"), {})


class LoadSettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.env_file = Path(self.tmp.name) / ".env"

    def tearDown(self):
        self.tmp.cleanup()

    def write_env(self, text: str) -> None:
        self.env_file.write_text(text, encoding="utf-8")

    def test_reads_env_file_and_strips_trailing_slash(self):
        self.write_env("VLLM_CHAT_URL=https://a.example/chat/\nVLLM_API_KEY=k\nVLLM_CHAT_MODEL=m\n")
        settings = server.load_settings(self.env_file, {})
        self.assertEqual(settings, server.Settings("https://a.example/chat", "k", "m"))

    def test_environment_variables_override_env_file(self):
        self.write_env("VLLM_CHAT_URL=https://old.example/chat\nVLLM_API_KEY=old\n")
        settings = server.load_settings(
            self.env_file, {"VLLM_CHAT_URL": "https://new.example/chat", "VLLM_API_KEY": "new"}
        )
        self.assertEqual((settings.chat_url, settings.api_key), ("https://new.example/chat", "new"))

    def test_missing_env_file_falls_back_to_environment(self):
        settings = server.load_settings(
            self.env_file, {"VLLM_CHAT_URL": "http://127.0.0.1:1/chat", "VLLM_API_KEY": "k"}
        )
        self.assertIsNone(settings.default_model)

    def test_missing_url_is_an_error(self):
        self.write_env("VLLM_API_KEY=k\n")
        with self.assertRaisesRegex(server.ConfigError, "VLLM_CHAT_URL"):
            server.load_settings(self.env_file, {})

    def test_missing_api_key_is_an_error(self):
        self.write_env("VLLM_CHAT_URL=https://a.example/chat\n")
        with self.assertRaisesRegex(server.ConfigError, "VLLM_API_KEY"):
            server.load_settings(self.env_file, {})

    def test_url_ending_with_v1_is_an_error(self):
        self.write_env("VLLM_CHAT_URL=https://a.example/chat/v1\nVLLM_API_KEY=k\n")
        with self.assertRaisesRegex(server.ConfigError, "/v1"):
            server.load_settings(self.env_file, {})

    def test_url_without_scheme_is_an_error(self):
        self.write_env("VLLM_CHAT_URL=a.example/chat\nVLLM_API_KEY=k\n")
        with self.assertRaisesRegex(server.ConfigError, "http"):
            server.load_settings(self.env_file, {})

    def test_url_with_double_slash_in_path_is_an_error(self):
        # URLをつなぎ合わせて書き写すと .../ + /chat で二重になりやすい。Colab側は unknown route（404）を返す
        self.write_env("VLLM_CHAT_URL=https://a.example//chat\nVLLM_API_KEY=k\n")
        with self.assertRaisesRegex(server.ConfigError, "//"):
            server.load_settings(self.env_file, {})


class RelayTestBase(unittest.TestCase):
    api_key = API_KEY

    def setUp(self):
        self.colab = FakeColabServer()
        start_in_thread(self.colab)
        settings = server.Settings(
            chat_url=f"http://127.0.0.1:{self.colab.server_address[1]}/chat",
            api_key=self.api_key,
            default_model=MODEL,
        )
        self.relay = server.ChatRelayServer(settings, "127.0.0.1", 0)
        start_in_thread(self.relay)
        self.port = self.relay.server_address[1]

    def tearDown(self):
        for httpd in (self.relay, self.colab):
            httpd.shutdown()
            httpd.server_close()

    def request(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        all_headers = {"Content-Type": "application/json"} if body is not None else {}
        all_headers.update(headers or {})
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        conn.request(method, path, body=data, headers=all_headers)
        response = conn.getresponse()
        result = (response.status, response.getheader("Content-Type", ""), response.read())
        conn.close()
        return result

    def chat_body(self, **overrides) -> dict:
        return {"model": MODEL, "messages": [{"role": "user", "content": "首都は？"}], **overrides}


class RelayTest(RelayTestBase):
    def test_serves_index_page_with_csp(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/")
        response = conn.getresponse()
        body = response.read().decode()
        conn.close()
        self.assertEqual(response.status, 200)
        self.assertIn("vLLM チャット確認", body)
        self.assertIn("default-src 'self'", response.getheader("Content-Security-Policy"))

    def test_config_does_not_expose_api_key(self):
        status, _, body = self.request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["default_model"], MODEL)
        self.assertNotIn(API_KEY.encode(), body)

    def test_models_are_relayed_with_bearer_key(self):
        status, _, body = self.request("GET", "/api/models")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["data"][0]["id"], MODEL)
        upstream = self.colab.received[-1]
        self.assertEqual(upstream["path"], "/chat/v1/models")
        self.assertEqual(upstream["headers"]["Authorization"], f"Bearer {API_KEY}")

    def test_chat_is_streamed_through_and_forced_to_stream_with_usage(self):
        status, content_type, body = self.request("POST", "/api/chat", self.chat_body(stream=False))
        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("text/event-stream"))
        text = body.decode()
        self.assertIn("東京です。", text)
        self.assertIn("data: [DONE]", text)

        upstream = self.colab.received[-1]
        self.assertEqual(upstream["path"], "/chat/v1/chat/completions")
        sent = json.loads(upstream["body"])
        self.assertIs(sent["stream"], True)
        self.assertEqual(sent["stream_options"], {"include_usage": True})
        self.assertEqual(sent["messages"], self.chat_body()["messages"])

    def test_unknown_paths_and_path_traversal_are_not_found(self):
        for path in ("/server.py", "/../server.py", "/static/../server.py", "/api/unknown"):
            with self.subTest(path=path):
                status, _, _ = self.request("GET", path)
                self.assertEqual(status, 404)
        status, _, _ = self.request("POST", "/api/models", self.chat_body())
        self.assertEqual(status, 404)

    def chat_with_headers(self, headers: dict, response_header: str = "X-Vllm-Node") -> tuple[int, str | None]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(
            "POST",
            "/api/chat",
            body=json.dumps(self.chat_body()).encode(),
            headers={"Content-Type": "application/json", **headers},
        )
        response = conn.getresponse()
        value = response.getheader(response_header)
        response.read()
        conn.close()
        return response.status, value

    def test_route_is_reported(self):
        self.colab.node_header, self.colab.route_header = "colab-node-1", "spilled"
        self.assertEqual(self.chat_with_headers({}, "X-Vllm-Route"), (200, "spilled"))

    def test_malformed_route_header_is_not_passed_to_browser(self):
        self.colab.node_header, self.colab.route_header = "colab-node-1", "spilled; evil"
        self.assertEqual(self.chat_with_headers({}, "X-Vllm-Route"), (200, None))

    def upstream_headers(self) -> dict:
        # urllib はヘッダー名の大文字小文字を変えて送るので、小文字にそろえて比べる
        return {k.lower(): v for k, v in self.colab.received[-1]["headers"].items()}

    def test_session_id_is_forwarded_and_node_is_reported(self):
        self.colab.node_header = "colab-node-2"
        self.assertEqual(self.chat_with_headers({"X-Session-Id": "conv-1"}), (200, "colab-node-2"))
        self.assertEqual(self.upstream_headers()["x-session-id"], "conv-1")

    def test_no_session_header_is_sent_when_browser_sends_none(self):
        self.assertEqual(self.chat_with_headers({}), (200, None))
        self.assertNotIn("x-session-id", self.upstream_headers())

    def test_malformed_node_header_is_not_passed_to_browser(self):
        # 上流の値をそのままヘッダーに載せないこと（ヘッダーへの混入を防ぐ）
        self.colab.node_header = "node 1; evil"
        self.assertEqual(self.chat_with_headers({}), (200, None))


class RequestValidationTest(RelayTestBase):
    def test_rejects_invalid_session_id(self):
        self.assert_rejected(
            400, "POST", "/api/chat", self.chat_body(), headers={"X-Session-Id": "has space"}
        )

    def assert_rejected(self, status_expected: int, *args, **kwargs):
        status, _, body = self.request(*args, **kwargs)
        self.assertEqual(status, status_expected, body)
        self.assertIn("error", json.loads(body))
        # 不正なリクエストはColab側へ送らない
        self.assertEqual(self.colab.received, [])

    def test_rejects_foreign_host_header(self):
        # DNSリバインディング: 別サイトの名前で 127.0.0.1 に届いたリクエスト
        self.assert_rejected(403, "GET", "/api/models", headers={"Host": "evil.example"})

    def test_rejects_cross_origin_post(self):
        self.assert_rejected(
            403, "POST", "/api/chat", self.chat_body(), headers={"Origin": "https://evil.example"}
        )

    def test_accepts_same_origin_post(self):
        status, _, _ = self.request(
            "POST", "/api/chat", self.chat_body(), headers={"Origin": f"http://127.0.0.1:{self.port}"}
        )
        self.assertEqual(status, 200)

    def test_rejects_non_json_content_type(self):
        self.assert_rejected(
            415, "POST", "/api/chat", json.dumps(self.chat_body()).encode(), headers={"Content-Type": "text/plain"}
        )

    def test_rejects_invalid_json(self):
        self.assert_rejected(400, "POST", "/api/chat", b"{not json")

    def test_rejects_non_object_json(self):
        self.assert_rejected(400, "POST", "/api/chat", [1, 2])

    def test_rejects_missing_or_empty_messages(self):
        self.assert_rejected(400, "POST", "/api/chat", {"model": MODEL})
        self.assert_rejected(400, "POST", "/api/chat", {"model": MODEL, "messages": []})

    def test_rejects_missing_model(self):
        self.assert_rejected(400, "POST", "/api/chat", {"messages": [{"role": "user", "content": "x"}]})

    def test_rejects_too_large_body(self):
        big = json.dumps(self.chat_body(padding="x" * (server.MAX_BODY_BYTES + 1))).encode()
        self.assert_rejected(413, "POST", "/api/chat", big)


class WrongKeyTest(RelayTestBase):
    api_key = "wrong-key"

    def test_upstream_401_is_explained(self):
        for method, path, body in (("GET", "/api/models", None), ("POST", "/api/chat", self.chat_body())):
            with self.subTest(path=path):
                status, _, raw = self.request(method, path, body)
                self.assertEqual(status, 401)
                self.assertIn("VLLM_API_KEY", json.loads(raw)["error"])


class UnreachableUpstreamTest(unittest.TestCase):
    def setUp(self):
        settings = server.Settings(f"http://127.0.0.1:{unused_port()}/chat", API_KEY, MODEL)
        self.relay = server.ChatRelayServer(settings, "127.0.0.1", 0)
        start_in_thread(self.relay)

    def tearDown(self):
        self.relay.shutdown()
        self.relay.server_close()

    def test_connection_failure_is_bad_gateway(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.relay.server_address[1], timeout=10)
        conn.request("GET", "/api/models")
        response = conn.getresponse()
        payload = json.loads(response.read())
        conn.close()
        self.assertEqual(response.status, 502)
        self.assertIn("接続できません", payload["error"])


class DescribeUpstreamStatusTest(unittest.TestCase):
    def test_truncates_long_detail(self):
        message = server.describe_upstream_status(500, "x" * 10_000)
        self.assertIn("HTTP 500", message)
        self.assertLess(len(message), server.MAX_ERROR_DETAIL_CHARS + 200)


class PortInUseTest(unittest.TestCase):
    def test_cannot_bind_to_a_port_already_in_use(self):
        # Windowsの既定（SO_REUSEADDR）では重ねてバインドでき、別の chat_ui にリクエストが届いてしまう
        settings = server.Settings("http://127.0.0.1:1/chat", API_KEY, MODEL)
        first = server.ChatRelayServer(settings, "127.0.0.1", 0)
        try:
            with self.assertRaises(OSError):
                server.ChatRelayServer(settings, "127.0.0.1", first.server_address[1]).server_close()
        finally:
            first.server_close()


class MainTest(unittest.TestCase):
    def test_config_error_exits_with_code_2(self):
        with TemporaryDirectory() as tmp:
            empty_env = Path(tmp) / ".env"
            empty_env.write_text("", encoding="utf-8")
            # 実行環境の VLLM_* に左右されないよう、環境変数を空にして確かめる
            original = {k: v for k, v in server.os.environ.items() if k.startswith("VLLM_")}
            for key in original:
                del server.os.environ[key]
            try:
                self.assertEqual(server.main(["--env", str(empty_env), "--no-browser"]), 2)
            finally:
                server.os.environ.update(original)


if __name__ == "__main__":
    unittest.main()
