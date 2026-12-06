"""解析客户端、服务端命令行参数并转换为流量参数对象。

调用关系：
    start.main → run → traffic.dispatch；缺省交互参数由 api.cli.interactive 补齐。
"""
import argparse
from traffic import dispatch
from traffic.models.client import ClientDetailedInfo
from traffic.models.server import ServerDetailedInfo
from common import types as tm


def run(arguments):
    """解析角色、协议、目的节点和发送模式，构造参数后启动对应收发流程。

    内部协作：
        `traffic.dispatch.start_server`
        `traffic.models.client.ClientDetailedInfo`
        `traffic.models.server.ServerDetailedInfo`
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=("client", "server"))
    parser.add_argument("--transport", choices=("UDP", "TCP"), default="UDP")
    parser.add_argument("--network-layer", choices=tuple(name for name in tm.NetworkLayer.STR_TO_PROTOCOL_MAP if not name.endswith("SESSION_SETUP")))
    parser.add_argument("--native", nargs="?", const="true", default="true", choices=("true",), help="兼容参数；所有路径协议默认使用 pv0，不再支持 false")
    parser.add_argument("--mtu", type=int, default=576)
    parser.add_argument("--link-mtu", type=int, default=1500, help="IPv6/SRv6 physical link MTU budget")
    parser.add_argument("--max-segments", type=int, default=0, help="SRv6 SID budget; zero infers from configuration")
    parser.add_argument("--port", type=int, default=12345)
    parser.add_argument("--processes", type=int, default=1)
    parser.add_argument("--destinations", nargs="+")
    parser.add_argument("--source-node", default="")
    parser.add_argument("--pattern", choices=("SINGLE", "BATCH", "DURATION"), default="DURATION")
    parser.add_argument("--duration", type=float, default=30)
    parser.add_argument("--buffer-size", type=int, help="TCP 写入块；UDP 单个数据报载荷字节数")
    parser.add_argument("--message-size", type=int)
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument("--interval", type=float, default=0)
    parser.add_argument("--content", default="hello")
    parser.add_argument("--timeout-seconds", type=float, default=60)
    parser.add_argument("--experiment-name", default="")
    args = parser.parse_args(arguments)
    info = ClientDetailedInfo() if args.role == "client" else ServerDetailedInfo()
    info.transport_protocol = args.transport
    info.native_transport = True
    info.native_mtu = args.mtu
    info.srv6_link_mtu = args.link_mtu
    info.srv6_max_segments = args.max_segments
    info.timeout_seconds = args.timeout_seconds
    if args.network_layer:
        info.selected_network_layer = tm.NetworkLayer.turn_str_into_type(args.network_layer)
    # 完全不带选项时维持旧 CLI 的询问过程。
    if len(arguments) == 1:
        if args.role == "client":
            from api.cli.interactive import configure_client
            configure_client(info)
            return dispatch.start_client(info)
        from api.cli.interactive import configure_server
        configure_server(info)
        return dispatch.start_server(info)
    if info.selected_network_layer == -1:
        info.selected_network_layer = tm.NetworkLayer.IP
    if args.role == "client":
        info.destination_port, info.processes = args.port, args.processes
        info.destinations = args.destinations
        info.transmission_pattern = tm.TransmissionType.turn_str_into_type(args.pattern.lower())
        info.duration_seconds = args.duration
        info.buffer_size = args.buffer_size if args.buffer_size is not None else (16384 if args.transport == "TCP" else 512)
        info.message_size = args.message_size if args.message_size is not None else (1024 if args.transport == "TCP" else 512)
        info.batch_size, info.interval = args.batch_size, args.interval
        info.content, info.experiment_name = args.content, args.experiment_name
        return dispatch.start_client(info)
    info.selected_listen_port, info.selected_number_of_processes = args.port, args.processes
    info.selected_ip_version = tm.IpVersion.Ipv6 if info.selected_network_layer in (tm.NetworkLayer.IPV6, tm.NetworkLayer.SRV6) else tm.IpVersion.Ipv4
    info.duration_seconds = args.duration
    info.buffer_size = args.buffer_size if args.buffer_size is not None else (16384 if args.transport == "TCP" else 512)
    info.selected_server_type = tm.ServerType.MULTIPROCESS_FILE
    info.selected_interface_name = "eth0" if info.selected_network_layer in (tm.NetworkLayer.IP, tm.NetworkLayer.IPV6, tm.NetworkLayer.SRV6) else "pv0"
    info.selected_experiment_name = args.experiment_name
    info.source_node, info.destinations = args.source_node, args.destinations
    return dispatch.start_server(info)
