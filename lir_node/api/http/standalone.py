"""使用标准库 HTTP 服务器提供轻量流量控制接口。

调用关系：
    traffic_service 命令或 bootstrap.node → main → Handler.do_POST → api.http.traffic.handle。
"""
import json
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from api.http.traffic import handle
from traffic.jobs import cancel_all
from config.node import load_node_config


class Handler(BaseHTTPRequestHandler):
    """将标准库 HTTP 请求适配到共用流量处理函数的请求处理器。"""
    def do_POST(self):
        """限制请求体大小、解析 JSON 并调用共用流量接口，再写回状态码和响应体。

        内部协作：
            `api.http.traffic.handle`
        """
        self.connection.settimeout(10)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                raise ValueError("JSON body must be 1..65536 bytes")
            data = json.loads(self.rfile.read(length))
            response, status = handle(self.path, data)
        except (ValueError, OSError) as exc:
            response, status = {"status": "error", "message": str(exc)}, 400
        except Exception:
            self.log_error("unexpected traffic service failure")
            response, status = {"status": "error", "message": "traffic service failure"}, 500
        body = json.dumps(response).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    """校验流量服务开关，启动 HTTP 服务并在退出时取消全部任务。

    内部协作：
        `config.node.load_node_config`
        `traffic.jobs.cancel_all`
    """
    cfg = load_node_config()
    if cfg["node"].get("traffic_service_enabled") != "true":
        raise ValueError("traffic service is not enabled in node configuration")
    port = int(cfg["node"]["listen_port"])
    if not 1 <= port <= 65535:
        raise ValueError("invalid traffic control port")
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)

    def stop(signum, frame):
        """收到退出信号后取消任务，并另起线程关闭服务以避免 shutdown 自锁。"""
        cancel_all()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f"traffic service ready: {cfg['node']['container_name']} port {port}", flush=True)
    try:
        server.serve_forever()
    finally:
        cancel_all()
        server.server_close()


if __name__ == "__main__":
    main()
