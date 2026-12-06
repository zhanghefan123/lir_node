"""管理 native 业务使用的路由标记、策略路由及普通 IPv4 回程。

调用关系：
    native 准备和各套接字适配器调用本模块；路由查询、写入和 socket 标记都在这里执行。
"""
import json
import socket
import subprocess

MARK = 0x4c4952
TABLE = 10990
PRIORITY = 10990


def uses_marked_routes(config):
    """判断当前配置是否要求 native 业务通过带标记的独立路由表发送。"""
    return config["node"].get("native_routing_mode") == "marked"


def mark_socket(sock):
    """设置业务套接字的路由标记，使报文匹配 native 策略路由。"""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_MARK, MARK)


def require_ipv4_return(config):
    """确认配置支持普通 IPv4 业务回程，不满足条件时拒绝启动。"""
    from config.capabilities import ospf_enabled
    if not ospf_enabled(config["node"], "ospfv2"):
        raise ValueError("路径验证 TCP 使用 IPv4 业务回程，请启用 OSPFv2")
    if not uses_marked_routes(config):
        raise ValueError("IPv4 业务回程需要独立策略路由，请使用启动协议选项重新创建固定拓扑")


def check_plain_route(config, source, destination):
    """查询源到目的的普通 IPv4 路由，确认实际路由适合作为业务回程。"""
    from pyroute2 import IPRoute
    business = {row["name"] for row in config["interfaces"]}
    with IPRoute() as ip:
        routes = ip.route("get", dst=destination, src=source, mark=0)
        if not routes or not routes[0].get_attr("RTA_OIF"):
            raise ValueError("IPv4 业务路由尚未就绪，请等待 OSPFv2 收敛")
        links = ip.get_links(routes[0].get_attr("RTA_OIF"))
        if not links or links[0].get_attr("IFLA_IFNAME") not in business:
            raise ValueError("IPv4 路由必须经过拓扑业务接口；请检查 OSPFv2，不能使用 eth0 管理网或 pv0")
        if links[0].get_attr("IFLA_MTU") < 576:
            raise ValueError("IPv4 interface MTU is below 576")


def install_route(config, source, destination):
    """安装源到目的的 native 路由及所需策略，避免映射缺失时误走普通 IP。

    内部协作：
        `network.native.routing.uses_marked_routes`
    """
    command = ["ip", "-4", "route", "replace", f"{destination}/32", "dev", "pv0", "src", source]
    if uses_marked_routes(config):
        result = subprocess.run(["ip", "-j", "-4", "rule", "show"], capture_output=True, text=True,
                                check=True, timeout=5)
        rules = [row for row in json.loads(result.stdout) if row.get("priority") == PRIORITY]
        if rules:
            rule = rules[0]
            mark = rule.get("fwmark", 0)
            mark = int(mark, 0) if isinstance(mark, str) else mark
            mask = rule.get("fwmask", 0xffffffff)
            mask = int(mask, 0) if isinstance(mask, str) else mask
            if len(rules) != 1 or str(rule.get("table")) != str(TABLE) or mark != MARK or mask != 0xffffffff:
                raise ValueError("native transport policy-rule priority is already in use")
        # 缺失 native 映射时必须明确失败，不能悄悄回退到普通 IP 路由。
        subprocess.run(["ip", "-4", "route", "replace", "unreachable", "default", "table", str(TABLE)],
                       check=True, timeout=5)
        if not rules:
            subprocess.run(["ip", "-4", "rule", "add", "priority", str(PRIORITY), "fwmark", str(MARK),
                            "lookup", str(TABLE)], check=True, timeout=5)
        command.extend(["table", str(TABLE)])
    subprocess.run(command, check=True, timeout=5)
