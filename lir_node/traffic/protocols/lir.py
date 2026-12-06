"""将异步 LiR 任务请求转换为 native 收发器参数。

调用关系：
    traffic.service → info/run → native_udp 或 TCP 收发器；按配置区分动态和固定 LiR。
"""
from config.validation import validate_name as runtime_validate_name, validate_limits as runtime_validate_limits
from types import SimpleNamespace
from common import types as tm
from traffic import readiness as runtime
from network import lir_dynamic
from config.node import load_node_config


def info(data, task):
    """校验 LiR 任务角色、传输协议、端口和目的节点，返回绑定任务的参数对象。

    内部协作：
        `config.validation.validate_limits`
        `config.validation.validate_name`
        `config.node.load_node_config`
    """
    if not lir_dynamic.enabled() or data.get("role") not in ("client", "server"):
        raise ValueError("LiR jobs require an enabled constellation node and client/server role")
    transport = data.get("transport_protocol", "UDP")
    if not isinstance(transport, str):
        raise ValueError("transport_protocol must be UDP or TCP")
    transport = transport.upper()
    if transport not in ("UDP", "TCP") or data.get("native_transport", True) is not True:
        raise ValueError("LiR jobs require native UDP or TCP")
    count = data.get("processes", 1)
    port = data.get("destination_port") if data["role"] == "client" else data.get("listen_port")
    timeout = data.get("timeout_seconds", 60)
    runtime_validate_limits(count, port, timeout)
    runtime_validate_name(data["experiment_name"])
    duration, size = data.get("duration_seconds", 30), data.get("buffer_size", 512)
    if data.get("native_mtu", 576) != 576 or not 0 < duration <= 120 or type(size) is not int or not 1 <= size <= (548 if transport == "UDP" else 1048576):
        raise ValueError("LiR jobs require MTU 576, duration (0,120], UDP payload <=548 or TCP write <=1048576")
    destinations = data.get("destinations")
    if data["role"] == "client":
        config = load_node_config()
        if not isinstance(destinations, list) or len(destinations) != 1 or destinations[0] == config["node"]["container_name"] or not any(e["name"] == destinations[0] for e in config["endpoints"]):
            raise ValueError("one remote LiR destination is required")
    return SimpleNamespace(selected_network_layer=tm.NetworkLayer.LIR, transport_protocol=transport, native_transport=True,
        native_mtu=576, processes=count, destination_port=port, selected_number_of_processes=count,
        selected_listen_port=port, selected_ip_version=tm.IpVersion.Ipv4, timeout_seconds=timeout,
        experiment_name=data["experiment_name"], selected_experiment_name=data["experiment_name"],
        destinations=destinations, transmission_pattern=tm.TransmissionType.DURATION, duration_seconds=duration, buffer_size=size,
        interval=0, stop_event=task.stop_event, traffic_task=task)


def run(data, task):
    """根据任务角色和传输协议启动 LiR 的 native TCP 或 UDP 收发流程。"""
    from traffic.transports.tcp import tcp_client, tcp_server
    from traffic.transports.udp import native_udp
    value = info(data, task)
    module = (tcp_client if data["role"] == "client" else tcp_server) if value.transport_protocol == "TCP" else native_udp
    return module.start_client(value) if data["role"] == "client" else module.start_server(value)
