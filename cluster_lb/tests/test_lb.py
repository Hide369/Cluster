"""ロードバランサー（lb.py）のテスト。

偽のColabノード（認証プロキシ＋vLLMの振る舞いを真似た小さなHTTPサーバー）を2台立て、
LBを実際に通して確かめる。外部への通信はしない。

実行: python -m unittest discover -s cluster_lb/tests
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

import lb  # noqa: E402  (上で読み込み先を足してから読む)

LB_KEY = "lb-key"
NODE_KEY = "node-key"


def metrics_text(running: float, waiting: float, kv: float) -> str:
    """vLLMの /metrics（Prometheusのテキスト形式）の抜粋を作る。紛らわしい指標も混ぜておく。"""
    labels = 'engine="0",model_name="m"'
    return (
        "# HELP vllm:num_requests_running Number of requests in model execution batches.\n"
        "# TYPE vllm:num_requests_running gauge\n"
        f"vllm:num_requests_running{{{labels}}} {running}\n"
        f"vllm:num_requests_waiting{{{labels}}} {waiting}\n"
        # 前方一致で紛れる別の指標（拾ってはいけない）
        f'vllm:num_requests_waiting_by_reason{{{labels},reason="capacity"}} 99.0\n'
        f"vllm:kv_cache_usage_perc{{{labels}}} {kv}\n"
        f"vllm:prefix_cache_queries_total{{{labels}}} 200.0\n"
        f"vllm:prefix_cache_hits_total{{{labels}}} 50.0\n"
        f'vllm:e2e_request_latency_seconds_bucket{{{labels},le="1.0"}} 3.0\n'
    )


class FakeNodeHandler(BaseHTTPRequestHandler):
    server: "FakeNode"

    def log_message(self, format, *args):  # noqa: A002
        pass

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, body: bytes | None) -> None:
        node = self.server
        node.received.append(
            {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "session": self.headers.get("X-Session-Id"),
                "anthropic_version": self.headers.get("anthropic-version"),
                "anthropic_beta": self.headers.get("anthropic-beta"),
                "body": body,
            }
        )
        if self.headers.get("Authorization") != f"Bearer {NODE_KEY}":
            self._send(401, {"error": "unauthorized"})
            return
        if node.fixed_status is not None:
            self._send(node.fixed_status, {"error": f"{node.name} status {node.fixed_status}"})
            return
        if self.command == "GET" and self.path == "/chat/v1/models":
            self._send(200, {"object": "list", "data": [{"id": "m"}]})
            return
        if self.command == "GET" and self.path == "/chat/metrics":
            body = node.metrics_text().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.command == "POST" and self.path == "/chat/v1/chat/completions":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            first = {"choices": [{"delta": {"content": f"from {node.name}"}}]}
            self.wfile.write(f"data: {json.dumps(first)}\n\n".encode())
            self.wfile.flush()
            if node.gate is not None:
                # テスト側が最初のチャンクを受け取るまで、続きを送らない（溜めずに流しているかの確認）
                node.gate.wait(timeout=10)
            self.wfile.write(b"data: [DONE]\n\n")
            self.close_connection = True
            return
        if self.command == "POST" and self.path.startswith("/chat/v1/messages"):
            self._send_messages_stream()
            return
        self._send(404, {"error": "unknown route"})

    def _send_messages_stream(self) -> None:
        """Anthropic Messages API の逐次応答を真似る（vLLM の /v1/messages、Claude Code が使う）。

        break_stream が立っていれば、最初のイベントの後でチャンク形式の途中のまま接続を切る
        （生成の途中でノードが落ちた状態）。
        """
        node = self.server
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        first = f'event: message_start\ndata: {{"type": "message_start", "node": "{node.name}"}}\n\n'.encode()
        self.wfile.write(f"{len(first):x}\r\n".encode() + first + b"\r\n")
        self.wfile.flush()
        if node.break_stream:
            self.close_connection = True
            return
        last = b'event: message_stop\ndata: {"type": "message_stop"}\n\n'
        self.wfile.write(f"{len(last):x}\r\n".encode() + last + b"\r\n0\r\n\r\n")

    def do_GET(self):  # noqa: N802
        self._handle(None)

    def do_POST(self):  # noqa: N802
        self._handle(self.rfile.read(int(self.headers["Content-Length"])))


class FakeNode(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, name: str):
        super().__init__(("127.0.0.1", 0), FakeNodeHandler)
        self.name = name
        self.received: list[dict] = []
        self.fixed_status: int | None = None
        self.gate: threading.Event | None = None
        self.break_stream = False
        # /chat/metrics が返す値（vLLMの /metrics を真似る）
        self.running = 0
        self.waiting = 0
        self.kv_cache_usage = 0.1

    def metrics_text(self) -> str:
        return metrics_text(self.running, self.waiting, self.kv_cache_usage)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def completions(self) -> int:
        return sum(1 for r in self.received if r["path"] == "/chat/v1/chat/completions")


def start_in_thread(httpd) -> None:
    # 停止（shutdown）を待つ間隔を既定の0.5秒より短くし、テスト全体を速くする
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()


def unused_port() -> int:
    """接続を拒否される（誰も待ち受けていない）ポートを得る。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def settings_for(urls: dict[str, str], strategy: str = "round_robin", **overrides) -> lb.LbSettings:
    nodes = tuple(lb.NodeConfig(name, url, NODE_KEY) for name, url in urls.items())
    return lb.LbSettings((lb.ClientKey(lb.SHARED_CLIENT_NAME, LB_KEY),), nodes, strategy, **overrides)


CHAT_BODY = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}


# ---- 設定 ----


class LoadSettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.env_file = Path(self.tmp.name) / ".env"

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, text: str, environ: dict | None = None) -> lb.LbSettings:
        self.env_file.write_text(text, encoding="utf-8")
        return lb.load_settings(self.env_file, environ or {})

    def test_reads_nodes_with_shared_and_per_node_keys(self):
        settings = self.load(
            "LB_API_KEY=k\nLB_NODE_API_KEY=shared\n"
            "VLLM_NODE_COLAB_NODE_1_URL=http://colab-node-1:8000/\n"
            "VLLM_NODE_COLAB_NODE_2_URL=http://colab-node-2:8000\n"
            "VLLM_NODE_COLAB_NODE_2_API_KEY=own\n"
        )
        self.assertEqual(
            settings.nodes,
            (
                lb.NodeConfig("colab-node-1", "http://colab-node-1:8000", "shared"),
                lb.NodeConfig("colab-node-2", "http://colab-node-2:8000", "own"),
            ),
        )
        self.assertEqual((settings.strategy, settings.health_interval_seconds), ("least_busy", 10.0))
        self.assertEqual(
            (settings.metrics_path, settings.metrics_interval_seconds, settings.affinity_slack, settings.kv_cache_high),
            ("/chat/metrics", 3.0, 2, 0.9),
        )

    def test_reads_routing_settings(self):
        settings = self.load(
            "LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\n"
            "LB_METRICS_PATH=/metrics\nLB_METRICS_INTERVAL_SECONDS=1.5\nLB_AFFINITY_SLACK=0\nLB_KV_CACHE_HIGH=0.8\n"
        )
        self.assertEqual(
            (settings.metrics_path, settings.metrics_interval_seconds, settings.affinity_slack, settings.kv_cache_high),
            ("/metrics", 1.5, 0, 0.8),
        )

    def test_empty_metrics_path_disables_metrics(self):
        settings = self.load("LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\nLB_METRICS_PATH=\n")
        self.assertEqual(settings.metrics_path, "")

    def test_empty_environment_variable_does_not_erase_env_file_value(self):
        settings = self.load("LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\n", {"LB_API_KEY": ""})
        self.assertEqual(settings.api_keys, (lb.ClientKey("shared", "k"),))

    def test_environment_variables_override_env_file(self):
        settings = self.load(
            "LB_API_KEY=old\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\n",
            {"LB_API_KEY": "new", "LB_STRATEGY": "round_robin"},
        )
        self.assertEqual((settings.api_keys[0].key, settings.strategy), ("new", "round_robin"))

    def test_reads_per_client_keys(self):
        # 共有のLB（GB10が兼任）では、開発者ごとにキーを分ける。LB_API_KEY は無くてよい
        settings = self.load(
            "LB_CLIENT_ALICE_API_KEY=key-a\nLB_CLIENT_BOB_SMITH_API_KEY=key-b\n"
            "LB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\n"
        )
        self.assertEqual(settings.api_keys, (lb.ClientKey("alice", "key-a"), lb.ClientKey("bob-smith", "key-b")))

    def test_shared_and_per_client_keys_can_be_combined(self):
        settings = self.load(
            "LB_API_KEY=k\nLB_CLIENT_ALICE_API_KEY=key-a\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\n"
        )
        self.assertEqual(settings.api_keys, (lb.ClientKey("shared", "k"), lb.ClientKey("alice", "key-a")))

    def test_same_key_for_two_clients_is_rejected(self):
        # 同じキーだと、どちらの開発者のリクエストか分からず、片方だけ止めることもできない
        with self.assertRaisesRegex(lb.ConfigError, "alice.*bob"):
            self.load(
                "LB_CLIENT_ALICE_API_KEY=same\nLB_CLIENT_BOB_API_KEY=same\n"
                "LB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\n"
            )

    def test_errors_are_explained(self):
        cases = {
            "LB_API_KEY.*LB_CLIENT_<名前>_API_KEY": "LB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\n",
            "ノードがありません": "LB_API_KEY=k\nLB_NODE_API_KEY=n\n",
            "APIキーがありません": "LB_API_KEY=k\nVLLM_NODE_A_URL=http://a:8000\n",
            "/chat や /v1 は付けません": "LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000/chat\n",
            "http://<ホスト名>": "LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=a:8000\n",
            "LB_STRATEGY": "LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\nLB_STRATEGY=random\n",
            "LB_HEALTH_INTERVAL_SECONDS": (
                "LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\nLB_HEALTH_INTERVAL_SECONDS=0\n"
            ),
            "LB_METRICS_INTERVAL_SECONDS": (
                "LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\nLB_METRICS_INTERVAL_SECONDS=nan\n"
            ),
            "LB_METRICS_PATH": "LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\nLB_METRICS_PATH=metrics\n",
            "LB_AFFINITY_SLACK": "LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\nLB_AFFINITY_SLACK=-1\n",
            "LB_KV_CACHE_HIGH": "LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\nLB_KV_CACHE_HIGH=1.5\n",
        }
        for expected, text in cases.items():
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(lb.ConfigError, expected):
                    self.load(text)


# ---- 振り分け ----


class ParseMetricsTest(unittest.TestCase):
    def test_reads_running_waiting_kv_and_prefix_cache(self):
        metrics = lb.parse_vllm_metrics(metrics_text(3, 1, 0.42))
        self.assertEqual((metrics.running, metrics.waiting, metrics.kv_cache_usage), (3, 1, 0.42))
        # waiting_by_reason（99）を waiting に混ぜていないこと
        self.assertEqual(metrics.prefix_cache_hit_rate, 0.25)

    def test_sums_counts_and_takes_max_kv_across_engines(self):
        text = (
            'vllm:num_requests_running{engine="0"} 2\nvllm:num_requests_running{engine="1"} 3\n'
            'vllm:num_requests_waiting{engine="0"} 1\nvllm:num_requests_waiting{engine="1"} 0\n'
            'vllm:kv_cache_usage_perc{engine="0"} 0.3\nvllm:kv_cache_usage_perc{engine="1"} 0.7\n'
        )
        metrics = lb.parse_vllm_metrics(text)
        self.assertEqual((metrics.running, metrics.waiting, metrics.kv_cache_usage), (5, 1, 0.7))

    def test_accepts_old_kv_metric_name_and_lines_without_labels(self):
        text = "vllm:num_requests_running 1\nvllm:num_requests_waiting 0\nvllm:gpu_cache_usage_perc 0.5\n"
        self.assertEqual(lb.parse_vllm_metrics(text).kv_cache_usage, 0.5)

    def test_missing_counts_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "LB_METRICS_PATH"):
            lb.parse_vllm_metrics("<html>not metrics</html>")

    def test_ignores_non_finite_values(self):
        text = "vllm:num_requests_running 1\nvllm:num_requests_waiting NaN\nvllm:num_requests_waiting 2\n"
        self.assertEqual(lb.parse_vllm_metrics(text).waiting, 2)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class RouteTest(unittest.TestCase):
    def make(self, strategy: str = "least_busy", names=("a", "b"), **overrides) -> lb.Cluster:
        self.clock = FakeClock()
        settings = settings_for({name: f"http://{name}:8000" for name in names}, strategy, **overrides)
        return lb.Cluster(settings, clock=self.clock)

    @staticmethod
    def first_names(cluster: lb.Cluster, count: int, session: str | None = None) -> list[str]:
        return [cluster.route(session).nodes[0].config.name for _ in range(count)]

    @staticmethod
    def set_metrics(cluster: lb.Cluster, name: str, running=0, waiting=0, kv=0.1) -> None:
        node = next(n for n in cluster.nodes if n.config.name == name)
        cluster.update_metrics(node, lb.NodeMetrics(running, waiting, kv))

    def preferred_node(self, cluster: lb.Cluster, session: str) -> str:
        return max(cluster.nodes, key=lambda n: lb._affinity_score(session, n.config.name)).config.name

    # -- セッションIDなし --

    def test_round_robin_alternates(self):
        cluster = self.make("round_robin")
        self.assertEqual(self.first_names(cluster, 4), ["a", "b", "a", "b"])
        self.assertEqual(cluster.route().kind, lb.ROUTE_ROUND_ROBIN)

    def test_least_busy_alternates_when_equally_busy(self):
        self.assertEqual(self.first_names(self.make(), 4), ["a", "b", "a", "b"])

    def test_least_busy_uses_lb_in_flight_without_metrics(self):
        cluster = self.make()
        cluster.begin(cluster.nodes[0])  # a は処理中
        self.assertEqual(self.first_names(cluster, 3), ["b", "b", "b"])
        self.assertEqual(cluster.route().kind, lb.ROUTE_LEAST_BUSY)

    def test_least_busy_uses_vllm_metrics(self):
        # LBを通らないリクエストで a が混んでいる（LBの処理中の数はどちらも0）
        cluster = self.make()
        self.set_metrics(cluster, "a", running=4, waiting=2)
        self.set_metrics(cluster, "b", running=1)
        self.assertEqual(self.first_names(cluster, 3), ["b", "b", "b"])

    def test_lb_in_flight_covers_stale_metrics(self):
        # 指標の更新を待つ間に b へ送った分は、LBの即時の数で数える（1台へ集中させない）
        cluster = self.make()
        self.set_metrics(cluster, "a", running=1)
        self.set_metrics(cluster, "b", running=0)
        for _ in range(2):
            cluster.begin(cluster.nodes[1])
        self.assertEqual(self.first_names(cluster, 1), ["a"])

    def test_kv_cache_full_node_goes_last_even_if_idle(self):
        cluster = self.make()
        self.set_metrics(cluster, "a", running=0, kv=0.95)
        self.set_metrics(cluster, "b", running=3, kv=0.2)
        self.assertEqual(self.first_names(cluster, 2), ["b", "b"])

    def test_stale_metrics_are_ignored(self):
        cluster = self.make()
        self.set_metrics(cluster, "a", running=9)
        self.clock.now += lb.METRICS_STALE_INTERVALS * cluster.settings.metrics_interval_seconds + 1
        self.assertEqual(self.first_names(cluster, 2), ["a", "b"])  # 古い指標は使わず、順番に戻る

    def test_unhealthy_node_is_tried_last(self):
        cluster = self.make("round_robin")
        cluster.mark_failure(cluster.nodes[0], "down")
        for _ in range(3):
            self.assertEqual([n.config.name for n in cluster.route().nodes], ["b", "a"])

    def test_all_unhealthy_falls_back(self):
        cluster = self.make()
        for node in cluster.nodes:
            cluster.mark_failure(node, "down")
        route = cluster.route("conv")
        self.assertEqual((len(route.nodes), route.kind), (2, lb.ROUTE_FALLBACK))

    # -- セッション固定 --

    def test_session_is_sticky(self):
        cluster = self.make(names=("a", "b", "c"))
        self.assertEqual(len(set(self.first_names(cluster, 5, session="conv-1"))), 1)
        self.assertEqual(cluster.route("conv-1").kind, lb.ROUTE_AFFINITY)

    def test_session_moves_only_when_its_node_fails(self):
        cluster = self.make(names=("a", "b", "c"))
        sessions = [f"s{i}" for i in range(60)]
        before = {s: cluster.route(s).nodes[0].config.name for s in sessions}
        self.assertEqual(set(before.values()), {"a", "b", "c"})  # 偏りすぎていないこと
        cluster.mark_failure(cluster.nodes[0], "down")  # a を外す
        after = {s: cluster.route(s).nodes[0].config.name for s in sessions}
        for session in sessions:
            if before[session] == "a":
                self.assertIn(after[session], ("b", "c"))
            else:
                # a 以外にいたセッションは動かない（キャッシュが無駄にならない）
                self.assertEqual(after[session], before[session])

    def test_session_stays_while_load_difference_is_within_slack(self):
        cluster = self.make(affinity_slack=2)
        preferred = self.preferred_node(cluster, "conv")
        other = "b" if preferred == "a" else "a"
        self.set_metrics(cluster, preferred, running=2)
        self.set_metrics(cluster, other, running=0)
        route = cluster.route("conv")
        self.assertEqual((route.nodes[0].config.name, route.kind), (preferred, lb.ROUTE_AFFINITY))

    def test_session_spills_when_its_node_is_too_busy(self):
        cluster = self.make(affinity_slack=2)
        preferred = self.preferred_node(cluster, "conv")
        other = "b" if preferred == "a" else "a"
        self.set_metrics(cluster, preferred, running=2, waiting=1)  # 差が3で、許容差2を超える
        self.set_metrics(cluster, other, running=0)
        route = cluster.route("conv")
        self.assertEqual(route.kind, lb.ROUTE_SPILLED)
        # 空いているノードへ送り、固定先は送り直し先として2番手に残す
        self.assertEqual([n.config.name for n in route.nodes], [other, preferred])

    def test_session_spills_when_its_kv_cache_is_full(self):
        cluster = self.make(affinity_slack=5)
        preferred = self.preferred_node(cluster, "conv")
        other = "b" if preferred == "a" else "a"
        self.set_metrics(cluster, preferred, running=0, kv=0.97)
        self.set_metrics(cluster, other, running=1, kv=0.3)
        self.assertEqual(cluster.route("conv").nodes[0].config.name, other)

    def test_session_returns_when_load_evens_out(self):
        cluster = self.make(affinity_slack=0)
        preferred = self.preferred_node(cluster, "conv")
        other = "b" if preferred == "a" else "a"
        self.set_metrics(cluster, preferred, running=1)
        self.set_metrics(cluster, other, running=0)
        self.assertEqual(cluster.route("conv").kind, lb.ROUTE_SPILLED)
        self.set_metrics(cluster, preferred, running=0)
        self.assertEqual(cluster.route("conv").nodes[0].config.name, preferred)

    def test_failed_metrics_do_not_mark_node_down_and_keep_last_value(self):
        cluster = self.make()
        self.set_metrics(cluster, "a", running=5)
        cluster.update_metrics(cluster.nodes[0], None, "時間切れ")
        self.assertTrue(cluster.nodes[0].healthy)
        self.assertEqual(cluster.nodes[0].metrics.running, 5)
        self.assertEqual(cluster.nodes[0].metrics_error, "時間切れ")

    def test_route_counts_are_reported(self):
        cluster = self.make()
        cluster.route()
        cluster.route("conv")
        self.assertEqual(cluster.snapshot()["routes"], {lb.ROUTE_LEAST_BUSY: 1, lb.ROUTE_AFFINITY: 1})

    def test_health_check_restores_node(self):
        cluster = self.make()
        cluster.mark_failure(cluster.nodes[0], "down")
        cluster.mark_health(cluster.nodes[0], None)
        self.assertTrue(cluster.nodes[0].healthy)


# ---- LBを通した動作 ----


class LbTestBase(unittest.TestCase):
    strategy = "round_robin"

    def setUp(self):
        self.node_a, self.node_b = FakeNode("a"), FakeNode("b")
        for node in (self.node_a, self.node_b):
            start_in_thread(node)
        self.start_lb({"a": self.node_a.url, "b": self.node_b.url})

    def start_lb(self, urls: dict[str, str]) -> None:
        self.lb = lb.LbServer(settings_for(urls, self.strategy), "127.0.0.1", 0)
        start_in_thread(self.lb)
        self.port = self.lb.server_address[1]

    def tearDown(self):
        for httpd in (self.lb, self.node_a, self.node_b):
            httpd.shutdown()
            httpd.server_close()

    def request(self, method: str, path: str, body=None, headers=None, key: str | None = LB_KEY):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        all_headers = {}
        if key is not None:
            all_headers["Authorization"] = f"Bearer {key}"
        if body is not None:
            all_headers["Content-Type"] = "application/json"
        all_headers.update(headers or {})
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        conn.request(method, path, body=data, headers=all_headers)
        response = conn.getresponse()
        result = (response.status, response.getheader("X-Vllm-Node"), response.read())
        conn.close()
        return result

    def chat(self, headers=None):
        return self.request("POST", "/chat/v1/chat/completions", CHAT_BODY, headers)


class LbRoutingTest(LbTestBase):
    def test_requests_are_spread_and_node_is_reported(self):
        served = []
        for _ in range(4):
            status, node, body = self.chat()
            self.assertEqual(status, 200)
            self.assertIn(f"from {node}".encode(), body)
            served.append(node)
        self.assertEqual(sorted(served), ["a", "a", "b", "b"])

    def test_node_key_replaces_lb_key(self):
        self.chat()
        received = (self.node_a.received + self.node_b.received)[-1]
        self.assertEqual(received["authorization"], f"Bearer {NODE_KEY}")

    def test_models_and_query_string_are_passed_through(self):
        status, _, body = self.request("GET", "/chat/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["data"][0]["id"], "m")

    def test_same_session_goes_to_same_node(self):
        nodes = {self.chat({"X-Session-Id": "conv-42"})[1] for _ in range(5)}
        self.assertEqual(len(nodes), 1)

    def test_stream_is_relayed_without_buffering(self):
        gate = threading.Event()
        self.node_a.gate = self.node_b.gate = gate
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(
            "POST",
            "/chat/v1/chat/completions",
            body=json.dumps(CHAT_BODY).encode(),
            headers={"Authorization": f"Bearer {LB_KEY}", "Content-Type": "application/json"},
        )
        response = conn.getresponse()
        # ノードは gate が開くまで続きを送らない。ここで最初の行が読めれば、LBは溜めずに流している
        first_line = response.readline()
        self.assertIn(b"from ", first_line)
        gate.set()
        self.assertIn(b"[DONE]", response.read())
        conn.close()

    def test_status_page_shows_nodes_without_keys(self):
        self.chat()
        status, _, body = self.request("GET", "/lb/status", key=None)
        self.assertEqual(status, 200)
        snapshot = json.loads(body)
        self.assertEqual([n["name"] for n in snapshot["nodes"]], ["a", "b"])
        self.assertEqual(sum(n["requests_total"] for n in snapshot["nodes"]), 1)
        self.assertNotIn(NODE_KEY.encode(), body)
        self.assertNotIn(LB_KEY.encode(), body)


class LbFailoverTest(LbTestBase):
    def test_unreachable_node_fails_over_and_is_marked_down(self):
        self.lb.shutdown()
        self.lb.server_close()
        self.start_lb({"dead": f"http://127.0.0.1:{unused_port()}", "b": self.node_b.url})
        for _ in range(3):
            status, node, _ = self.chat()
            self.assertEqual((status, node), (200, "b"))
        dead = json.loads(self.request("GET", "/lb/status", key=None)[2])["nodes"][0]
        self.assertFalse(dead["healthy"])
        self.assertEqual(dead["failures_total"], 1)  # 外した後は、生きているノードへ先に送る

    def test_bad_gateway_from_node_fails_over(self):
        self.node_a.fixed_status = 502
        served = {self.chat()[1] for _ in range(3)}
        self.assertEqual(served, {"b"})

    def test_client_error_is_passed_through_without_failover(self):
        self.node_a.fixed_status = 400
        status, node, body = self.chat()  # round robin の最初は a
        self.assertEqual((status, node), (400, "a"))
        self.assertIn(b"status 400", body)
        self.assertEqual(self.node_b.completions(), 0)

    def test_all_nodes_down_returns_bad_gateway_with_reasons(self):
        self.node_a.fixed_status = self.node_b.fixed_status = 503
        status, _, body = self.chat()
        self.assertEqual(status, 502)
        message = json.loads(body)["error"]
        self.assertIn("a: HTTP 503", message)
        self.assertIn("b: HTTP 503", message)

    def test_health_checker_marks_down_and_recovers(self):
        checker = lb.HealthChecker(self.lb.cluster, self.lb.settings)
        self.node_a.fixed_status = 503
        checker.check_all()
        self.assertEqual([n.healthy for n in self.lb.cluster.nodes], [False, True])
        self.node_a.fixed_status = None
        checker.check_all()
        self.assertEqual([n.healthy for n in self.lb.cluster.nodes], [True, True])

    def test_health_check_explains_key_mismatch(self):
        node = lb.NodeConfig("a", self.node_a.url, "wrong-key")
        self.assertIn("PROXY_API_KEY", lb.probe_node(node, "/chat/v1/models"))


class LbMetricsRoutingTest(LbTestBase):
    strategy = "least_busy"

    def setUp(self):
        super().setUp()
        self.collector = lb.MetricsCollector(self.lb.cluster, self.lb.settings)

    def chat_route(self, session: str | None = None) -> tuple[str, str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Authorization": f"Bearer {LB_KEY}", "Content-Type": "application/json"}
        if session:
            headers["X-Session-Id"] = session
        conn.request("POST", "/chat/v1/chat/completions", body=json.dumps(CHAT_BODY).encode(), headers=headers)
        response = conn.getresponse()
        response.read()
        conn.close()
        return response.getheader("X-Vllm-Node"), response.getheader("X-Vllm-Route")

    def status(self) -> dict:
        return json.loads(self.request("GET", "/lb/status", key=None)[2])

    def test_collects_metrics_and_shows_them_in_status(self):
        self.node_a.running, self.node_a.waiting, self.node_a.kv_cache_usage = 2, 1, 0.5
        self.collector.collect_all()
        node_a = self.status()["nodes"][0]
        self.assertEqual(node_a["metrics"]["running"], 2)
        self.assertEqual(node_a["metrics"]["waiting"], 1)
        self.assertEqual(node_a["metrics"]["kv_cache_usage"], 0.5)
        self.assertEqual(node_a["metrics"]["prefix_cache_hit_rate"], 0.25)
        self.assertEqual(node_a["load"], 3)
        # 指標の取得にもノード用のキーを使う（LBのキーは送らない）
        scrape = next(r for r in self.node_a.received if r["path"] == "/chat/metrics")
        self.assertEqual(scrape["authorization"], f"Bearer {NODE_KEY}")

    def test_requests_without_session_go_to_less_loaded_node(self):
        self.node_a.running = 5
        self.collector.collect_all()
        for _ in range(3):
            self.assertEqual(self.chat_route(), ("b", lb.ROUTE_LEAST_BUSY))

    def test_session_spills_to_idle_node_and_comes_back(self):
        cluster = self.lb.cluster
        preferred = max(cluster.nodes, key=lambda n: lb._affinity_score("conv-9", n.config.name)).config.name
        busy, idle = (self.node_a, self.node_b) if preferred == "a" else (self.node_b, self.node_a)
        self.assertEqual(self.chat_route("conv-9"), (preferred, lb.ROUTE_AFFINITY))

        busy.running = 5  # 許容差（2）を超えて混む
        self.collector.collect_all()
        self.assertEqual(self.chat_route("conv-9"), (idle.name, lb.ROUTE_SPILLED))

        busy.running = 0  # 空いたら、キャッシュのある固定先へ戻る
        self.collector.collect_all()
        self.assertEqual(self.chat_route("conv-9"), (preferred, lb.ROUTE_AFFINITY))
        self.assertEqual(self.status()["routes"], {lb.ROUTE_AFFINITY: 2, lb.ROUTE_SPILLED: 1})

    def test_metrics_failure_is_reported_but_node_stays_in_rotation(self):
        self.node_a.fixed_status = 404  # /metrics が無い（パスの設定違いなど）
        self.collector.collect_all()
        node_a = self.status()["nodes"][0]
        self.assertTrue(node_a["healthy"])
        self.assertIsNone(node_a["metrics"])
        self.assertEqual(node_a["metrics_error"], "HTTP 404")

    def test_metrics_key_mismatch_is_explained(self):
        node = lb.NodeConfig("a", self.node_a.url, "wrong-key")
        with self.assertRaisesRegex(ValueError, "PROXY_API_KEY"):
            lb.fetch_metrics(node, "/chat/metrics")


class LbRequestValidationTest(LbTestBase):
    def assert_rejected(self, expected_status: int, *args, **kwargs):
        status, _, body = self.request(*args, **kwargs)
        self.assertEqual(status, expected_status, body)
        self.assertIn("error", json.loads(body))
        # 不正なリクエストはノードへ送らない
        self.assertEqual(self.node_a.received + self.node_b.received, [])

    def test_requires_lb_key(self):
        self.assert_rejected(401, "POST", "/chat/v1/chat/completions", CHAT_BODY, key=None)
        self.assert_rejected(401, "POST", "/chat/v1/chat/completions", CHAT_BODY, key="wrong")

    def test_rejects_foreign_host_header(self):
        self.assert_rejected(403, "GET", "/chat/v1/models", headers={"Host": "evil.example"})

    def test_rejects_non_json_post(self):
        self.assert_rejected(
            415, "POST", "/chat/v1/chat/completions", b"{}", headers={"Content-Type": "text/plain"}
        )

    def test_rejects_paths_outside_v1_routes(self):
        for path in ("/", "/chat", "/chat/v2/models", "/../etc/passwd", "/lb/../chat/v1/models"):
            with self.subTest(path=path):
                self.assert_rejected(404, "GET", path)

    def test_rejects_invalid_session_id(self):
        self.assert_rejected(
            400, "POST", "/chat/v1/chat/completions", CHAT_BODY, headers={"X-Session-Id": "has space"}
        )

    def test_rejects_too_large_body(self):
        big = json.dumps({"padding": "x" * (lb.MAX_BODY_BYTES + 1)}).encode()
        self.assert_rejected(413, "POST", "/chat/v1/chat/completions", big)


class LbSharedTest(LbTestBase):
    """GB10が兼任する共有のLB: 開発者ごとのキーと、前段（lb-front の nginx）が付ける Host。"""

    def start_lb(self, urls: dict[str, str]) -> None:
        nodes = tuple(lb.NodeConfig(name, url, NODE_KEY) for name, url in urls.items())
        keys = (lb.ClientKey("alice", "key-a"), lb.ClientKey("bob", "key-b"))
        settings = lb.LbSettings(keys, nodes, "round_robin")
        self.lb = lb.LbServer(settings, "127.0.0.1", 0, extra_allowed_hosts=("cluster-lb:8100",))
        start_in_thread(self.lb)
        self.port = self.lb.server_address[1]

    def status(self) -> dict:
        return json.loads(self.request("GET", "/lb/status", key=None)[2])

    def test_each_client_key_is_accepted_and_counted_by_name(self):
        for key in ("key-a", "key-b", "key-a"):
            status, _, _ = self.request("POST", "/chat/v1/chat/completions", CHAT_BODY, key=key)
            self.assertEqual(status, 200)
        self.assertEqual(self.status()["clients"], {"alice": 2, "bob": 1})
        # ノードへは、開発者のキーではなくノードのキーを送る
        received = (self.node_a.received + self.node_b.received)[-1]
        self.assertEqual(received["authorization"], f"Bearer {NODE_KEY}")

    def test_unknown_key_is_rejected(self):
        status, _, _ = self.request("POST", "/chat/v1/chat/completions", CHAT_BODY, key=LB_KEY)
        self.assertEqual(status, 401)
        self.assertEqual(self.node_a.received + self.node_b.received, [])

    def test_host_set_by_front_proxy_is_accepted(self):
        status, _, _ = self.request("GET", "/chat/v1/models", headers={"Host": "cluster-lb:8100"}, key="key-a")
        self.assertEqual(status, 200)
        status, _, _ = self.request("GET", "/chat/v1/models", headers={"Host": "evil.example:8100"}, key="key-a")
        self.assertEqual(status, 403)

    def test_status_does_not_show_client_keys(self):
        self.request("POST", "/chat/v1/chat/completions", CHAT_BODY, key="key-a")
        body = self.request("GET", "/lb/status", key=None)[2]
        for secret in (b"key-a", b"key-b", NODE_KEY.encode()):
            self.assertNotIn(secret, body)


MESSAGES_PATH = "/chat/v1/messages?beta=true"
MESSAGES_BODY = {"model": "m", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}], "stream": True}


class LbClaudeCodeTest(LbTestBase):
    """Claude Code（Anthropic Messages API。ANTHROPIC_BASE_URL を LB に向けたとき）から使えること。"""

    def messages(self, headers=None, key: str | None = LB_KEY):
        return self.request("POST", MESSAGES_PATH, MESSAGES_BODY, headers, key=key)

    def test_messages_stream_is_relayed_with_query_string(self):
        status, node, body = self.messages()
        self.assertEqual(status, 200)
        self.assertIn(f'"node": "{node}"'.encode(), body)
        self.assertIn(b"message_stop", body)
        received = (self.node_a.received + self.node_b.received)[-1]
        self.assertEqual(received["path"], MESSAGES_PATH)

    def test_claude_code_session_header_is_sticky(self):
        # Claude Code は会話ごとに x-claude-code-session-id を付ける。X-Session-Id と同じくセッション固定に使う
        nodes = {self.messages({"x-claude-code-session-id": "8c6f0e3a-1b2c-4d5e-9f00-123456789abc"})[1] for _ in range(5)}
        self.assertEqual(len(nodes), 1)

    def test_x_session_id_takes_precedence_over_claude_code_header(self):
        session = "conv-1"
        expected = max(self.lb.cluster.nodes, key=lambda n: lb._affinity_score(session, n.config.name)).config.name
        for claude_session in ("s-1", "s-2", "s-3", "s-4"):
            node = self.messages({"X-Session-Id": session, "x-claude-code-session-id": claude_session})[1]
            self.assertEqual(node, expected)

    def test_anthropic_headers_are_forwarded(self):
        self.messages({"anthropic-version": "2023-06-01", "anthropic-beta": "beta-a,beta-b"})
        received = (self.node_a.received + self.node_b.received)[-1]
        self.assertEqual(received["anthropic_version"], "2023-06-01")
        self.assertEqual(received["anthropic_beta"], "beta-a,beta-b")
        # LBのキーはノードへ渡さず、ノードのキーに差し替える
        self.assertEqual(received["authorization"], f"Bearer {NODE_KEY}")

    def assert_anthropic_error(self, body: bytes, error_type: str) -> str:
        payload = json.loads(body)
        self.assertEqual(payload["type"], "error")
        self.assertEqual(payload["error"]["type"], error_type)
        return payload["error"]["message"]

    def test_lb_errors_use_anthropic_format_on_messages_path(self):
        status, _, body = self.messages(key="wrong")
        self.assertEqual(status, 401)
        self.assertIn("LB_API_KEY", self.assert_anthropic_error(body, "authentication_error"))

        status, _, body = self.messages({"x-claude-code-session-id": "has space"})
        self.assertEqual(status, 400)
        self.assert_anthropic_error(body, "invalid_request_error")

    def test_all_nodes_down_uses_anthropic_format_on_messages_path(self):
        self.node_a.fixed_status = self.node_b.fixed_status = 503
        status, _, body = self.messages()
        self.assertEqual(status, 502)
        message = self.assert_anthropic_error(body, "api_error")
        self.assertIn("a: HTTP 503", message)

    def test_chat_completions_errors_keep_simple_format(self):
        status, _, body = self.chat(headers={"Authorization": "Bearer wrong"})
        self.assertEqual(status, 401)
        self.assertIsInstance(json.loads(body)["error"], str)

    def test_stream_cut_mid_way_ends_with_anthropic_error_event(self):
        self.node_a.break_stream = self.node_b.break_stream = True
        status, node, body = self.messages()
        self.assertEqual(status, 200)
        self.assertIn(b"message_start", body)
        # 応答の途中で切れたことを、Claude Code が読める error イベントで伝える
        self.assertIn(b"event: error\n", body)
        last_data = body.decode().strip().splitlines()[-1]
        self.assertTrue(last_data.startswith("data: "))
        self.assertIn(node, self.assert_anthropic_error(last_data[len("data: "):].encode(), "api_error"))
        snapshot = json.loads(self.request("GET", "/lb/status", key=None)[2])
        self.assertEqual(sum(n["failures_total"] for n in snapshot["nodes"]), 1)


class PortInUseTest(unittest.TestCase):
    def test_cannot_bind_to_a_port_already_in_use(self):
        # Windowsの既定（SO_REUSEADDR）では重ねてバインドでき、どちらにリクエストが届くか分からなくなる
        settings = settings_for({"a": "http://a:8000"})
        first = lb.LbServer(settings, "127.0.0.1", 0)
        try:
            with self.assertRaises(OSError):
                lb.LbServer(settings, "127.0.0.1", first.server_address[1]).server_close()
        finally:
            first.server_close()

    def test_main_explains_port_in_use(self):
        with TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("LB_API_KEY=k\nLB_NODE_API_KEY=n\nVLLM_NODE_A_URL=http://a:8000\n", encoding="utf-8")
            first = lb.LbServer(settings_for({"a": "http://a:8000"}), "127.0.0.1", 0)
            try:
                self.assertEqual(lb.main(["--env", str(env), "--port", str(first.server_address[1])]), 3)
            finally:
                first.server_close()


class MainTest(unittest.TestCase):
    def test_config_error_exits_with_code_2(self):
        with TemporaryDirectory() as tmp:
            empty_env = Path(tmp) / ".env"
            empty_env.write_text("", encoding="utf-8")
            # 実行環境の LB_* / VLLM_NODE_* に左右されないよう、環境変数を空にして確かめる
            original = {k: v for k, v in lb.os.environ.items() if k.startswith(("LB_", "VLLM_NODE_"))}
            for key in original:
                del lb.os.environ[key]
            try:
                self.assertEqual(lb.main(["--env", str(empty_env)]), 2)
            finally:
                lb.os.environ.update(original)

    def test_invalid_allowed_host_exits_with_code_2(self):
        for value in ("cluster-lb", "cluster-lb:port", "a b:8100", "http://cluster-lb:8100"):
            with self.subTest(value=value):
                self.assertEqual(lb.main(["--allowed-host", value]), 2)


if __name__ == "__main__":
    unittest.main()
