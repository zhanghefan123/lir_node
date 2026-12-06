"""统一分派命令行和同步请求的传输协议。

调用关系：
    CLI 或 traffic.requests → start_client/start_server → normalize → IPv6 适配器或 TCP/UDP 实现。
"""


def protocol(value):
    """规范化传输协议字符串，并拒绝 TCP、UDP 之外的值。"""
    if not isinstance(value, str) or value.upper() not in ("TCP", "UDP"):
        raise ValueError("transport_protocol must be TCP or UDP")
    return value.upper()


def start_client(info):
    """规范化参数后按网络层和传输协议选择客户端实现，返回发送结果。"""
    normalize(info)
    if getattr(info, "opt_feedback", False):
        from traffic.protocols.opt_feedback import start_client as start_opt
        return start_opt(info)
    from common import types as tm
    if info.selected_network_layer == tm.NetworkLayer.IPV6 or info.selected_network_layer == tm.NetworkLayer.SRV6 and (protocol(info.transport_protocol) == "TCP" or getattr(info, "traffic_task", None) is not None):
        from traffic.transports.ipv6_adapter import start_client as start_ipv6
        return start_ipv6(info)
    from traffic.transports.tcp import tcp_client
    from traffic.transports.udp import udp_client
    return tcp_client.start_client(info) if protocol(info.transport_protocol) == "TCP" else udp_client.start_client(info)


def start_server(info):
    """规范化参数后按网络层和传输协议选择服务端实现，返回接收结果。"""
    normalize(info)
    if getattr(info, "opt_feedback", False):
        from traffic.protocols.opt_feedback import start_server as start_opt
        return start_opt(info)
    from common import types as tm
    if info.selected_network_layer == tm.NetworkLayer.IPV6 or info.selected_network_layer == tm.NetworkLayer.SRV6 and (protocol(info.transport_protocol) == "TCP" or getattr(info, "traffic_task", None) is not None):
        from traffic.transports.ipv6_adapter import start_server as start_ipv6
        return start_ipv6(info)
    from traffic.transports.tcp import tcp_server
    from traffic.transports.udp import udp_server
    return tcp_server.start_server(info) if protocol(info.transport_protocol) == "TCP" else udp_server.start_server(info)


def native(value):
    """要求显式使用 native 传输，拒绝已经移除的非 native 路径协议模式。"""
    if value is not True:
        raise ValueError("native=false was removed; path-validation traffic always uses pv0")
    return True


def normalize(info):
    """校验协议能力、动态星座限制及 SELiR 版本，并就地规范化网络层编号。"""
    from common import types as tm
    feedback = getattr(info, "opt_feedback", False)
    if type(feedback) is not bool:
        raise ValueError("opt_feedback must be a boolean")
    if feedback and (info.selected_network_layer != tm.NetworkLayer.OPT or protocol(info.transport_protocol) != "UDP"):
        raise ValueError("opt_feedback requires OPT over UDP")
    from network.native.setup import UNICAST, MULTICAST, MULTIPATH
    native(info.native_transport)
    from config.runtime import env_loader
    if info.selected_network_layer in UNICAST | MULTICAST | MULTIPATH:
        from config.capabilities import require_native_protocol
        require_native_protocol(env_loader.node_config["node"], info.selected_network_layer)
    if env_loader.lir_dynamic and info.selected_network_layer not in (tm.NetworkLayer.LIR, tm.NetworkLayer.IP, tm.NetworkLayer.IPV6, tm.NetworkLayer.SRV6):
        raise ValueError("constellation only enables LiR, IP and SRv6; other path protocols remain fixed-network only")
    if info.selected_network_layer == tm.NetworkLayer.SELIR:
        # SELIR 为慢版本实验的旧名称，实际报文与 FAST_SELIR 共用编号 7。
        from config.runtime import env_loader
        if env_loader.selir_type != tm.SelirType.SLOW_VERSION:
            raise ValueError("SELIR requires a topology configured with SLOW_VERSION")
        info.selected_network_layer = tm.NetworkLayer.FAST_SELIR
    if info.selected_network_layer not in UNICAST | MULTICAST | MULTIPATH | {tm.NetworkLayer.IP, tm.NetworkLayer.IPV6, tm.NetworkLayer.SRV6}:
        raise ValueError("select a data protocol; session setup is managed by pv0")
