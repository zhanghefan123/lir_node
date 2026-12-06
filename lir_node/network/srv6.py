"""读取并安装节点的静态 SRv6 服务地址和策略路由。

调用关系：
    bootstrap.node 在内核准备后调用；控制器托管模式的动态策略由控制器负责。
"""
import ipaddress
import subprocess
from config.node import load_node_config


def read_srv6_routes():
    """从统一节点配置读取 SRv6 路由记录。"""
    return load_node_config()["srv6"]["routes"]


def insert_srv6_routes(srv6_routes):
    """按配置模式安装静态服务地址与 SRv6 路由，控制器托管模式跳过本地静态下发。"""
    config = load_node_config()["srv6"]
    if config.get("mode", "static") == "controller":
        # 本地 SID 和动态入口路由由星座控制器统一管理。
        return
    # 静态策略和测量发送器使用同一个稳定服务地址。
    # 该服务地址由 SRv6 策略承载，不通过普通 IPv6 路由宣告。
    if config.get("service_address"):
        address = str(ipaddress.IPv6Address(config["service_address"]))
        subprocess.run(["/bin/ip", "-6", "addr", "replace", f"{address}/128", "dev", "lo", "nodad"],
                       capture_output=True, check=True)
    for route in srv6_routes:
        command = ["/bin/ip", "-6", "route", "add", route["destination"],
                   "encap", "seg6", "mode", "encap", "segs", ",".join(route["segments"]),
                   "dev", route["interface"]]
        subprocess.run(command, capture_output=True, check=True)
