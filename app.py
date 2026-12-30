import json
import os
import signal
import socket
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import redis as redis_lib
except ImportError:
    redis_lib = None

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

APP_VERSION = os.getenv("APP_VERSION", "0.1.0")
PORT = int(os.getenv("PORT", "8000"))
REDIS_HOST = os.getenv("REDIS_HOST", "").strip()
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))

KNOWN_PATHS = {"/", "/healthz", "/readyz", "/hits", "/slow", "/error"}

HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "Total HTTP requests processed by demo-app",
    ["method", "path", "status"],
)
HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

_ready = True
_ready_lock = threading.Lock()
_redis_client = None


def get_redis():
    global _redis_client
    if not REDIS_HOST or redis_lib is None:
        return None
    if _redis_client is None:
        _redis_client = redis_lib.Redis(
            host=REDIS_HOST,
            port=REDIS_PORT,
            socket_connect_timeout=1.5,
            socket_timeout=1.5,
            decode_responses=True,
        )
    return _redis_client


def is_ready() -> bool:
    with _ready_lock:
        return _ready


def set_ready(value: bool) -> None:
    global _ready
    with _ready_lock:
        _ready = value


def log_json(level: str, event: str, **fields) -> None:
    record = {
        "ts": datetime.now(UTC).isoformat(),
        "level": level,
        "event": event,
        "host": socket.gethostname(),
        "version": APP_VERSION,
        **fields,
    }
    print(json.dumps(record, ensure_ascii=False), flush=True)


class AppHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # 禁用默认非结构化文本日志，统一走 log_json 输出到 stdout
        pass

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/metrics":
            body = generate_latest()
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE_LATEST)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        start = time.perf_counter()
        status = 200

        if self.path == "/healthz":
            self._send_json(200, {"status": "alive"})
        elif self.path == "/readyz":
            if not is_ready():
                status = 503
                self._send_json(503, {"status": "draining"})
            else:
                client = get_redis()
                if client is not None:
                    try:
                        client.ping()
                    except (OSError, redis_lib.RedisError) as exc:
                        status = 503
                        self._send_json(503, {"status": "redis_unavailable", "error": str(exc)})
                        client = "failed"
                if status == 200:
                    self._send_json(200, {"status": "ready"})
        elif self.path == "/hits":
            client = get_redis()
            if client is None:
                status = 503
                self._send_json(503, {"error": "redis_not_configured"})
            else:
                try:
                    hits = client.incr("demo:hits")
                    self._send_json(200, {"hits": hits, "host": socket.gethostname()})
                except (OSError, redis_lib.RedisError) as exc:
                    status = 503
                    self._send_json(503, {"error": "redis_error", "detail": str(exc)})
        elif self.path == "/slow":
            # 模拟 3 秒慢请求，用于验证 SIGTERM 优雅停机与 P95 延迟监控
            time.sleep(3)
            self._send_json(200, {"status": "ok", "waited_sec": 3})
        elif self.path == "/error":
            # 模拟 500 内部错误，用于验证错误率 PromQL 与后续告警/故障演练
            status = 500
            self._send_json(500, {"error": "simulated_internal_error", "host": socket.gethostname()})
        elif self.path == "/":
            self._send_json(
                200,
                {
                    "service": "devops-demo-app",
                    "version": APP_VERSION,
                    "host": socket.gethostname(),
                },
            )
        else:
            status = 404
            self._send_json(404, {"error": "not_found", "path": self.path})

        duration_sec = time.perf_counter() - start
        # 路由归一化：未知路径一律归为 /other，防止高基数标签把 Prometheus TSDB 打 OOM
        metric_path = self.path if self.path in KNOWN_PATHS else "/other"
        HTTP_REQUESTS_TOTAL.labels(method="GET", path=metric_path, status=str(status)).inc()
        HTTP_REQUEST_DURATION_SECONDS.labels(method="GET", path=metric_path).observe(duration_sec)

        latency_ms = round(duration_sec * 1000, 2)
        log_json(
            "INFO" if status < 500 else "ERROR",
            "http_request",
            method="GET",
            path=self.path,
            status=status,
            latency_ms=latency_ms,
        )


def create_server(host: str = "0.0.0.0", port: int = PORT) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), AppHandler)
    # 关键坑点：ThreadingHTTPServer 默认 daemon_threads=True，停机时不会等在途请求结束！
    # 必须设为 False + block_on_close=True，server_close() 才会等 /slow 等在途请求全部返回后再退出。
    server.daemon_threads = False
    server.block_on_close = True
    return server


def main() -> None:
    server = create_server("0.0.0.0", PORT)
    shutting_down = threading.Event()

    def handle_signal(signum, _frame):
        if shutting_down.is_set():
            return
        shutting_down.set()
        sig_name = signal.Signals(signum).name
        # 1. 立刻标记未就绪（/readyz 返回 503），通知负载均衡/K8s 停止派发新流量
        set_ready(False)
        log_json("WARN", "shutdown_signal_received", signal=sig_name)
        # 2. 在独立线程触发 shutdown()，等待正在处理的请求结束后再退出 serve_forever()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    log_json("INFO", "server_started", port=PORT, pid=os.getpid())
    try:
        server.serve_forever()
    finally:
        server.server_close()
        log_json("INFO", "server_stopped", pid=os.getpid())
        sys.exit(0)


if __name__ == "__main__":
    main()
