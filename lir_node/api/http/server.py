"""启动启用 native 协议节点使用的完整 Flask HTTP 服务。

调用关系：
    bootstrap.node → start_flask_http_service → 注册四组路由 → gevent.WSGIServer。
"""
from flask_cors import CORS
from gevent.pywsgi import WSGIHandler, WSGIServer
from api.http.application import flask_instance

class NodeRequestHandler(WSGIHandler):
    """静默成功的 ChainMaker 状态轮询，失败请求和其他接口仍记录访问日志。"""

    def log_request(self):
        """只过滤成功状态查询，不关闭服务异常日志或实际状态检查。"""
        path = (self.environ or {}).get("PATH_INFO", "")
        if path in ("/chainmakerMABStatus", "/chainmakerP2PStatus") and self.code == 200:
            return
        super().log_request()


def start_flask_http_service():
    """加载路由、启用跨域支持，并在节点配置端口持续提供 HTTP 服务。"""
    from config.runtime import env_loader
    from api.http import chainmaker, learning, network, traffic_routes
    CORS(flask_instance, supports_credentials=True)
    http_server = WSGIServer(("0.0.0.0", int(env_loader.listen_port)), flask_instance,
                             handler_class=NodeRequestHandler)
    print("http server start successfully", flush=True)
    http_server.serve_forever()
