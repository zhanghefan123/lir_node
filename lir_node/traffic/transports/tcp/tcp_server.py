"""接收普通 TCP 字节流并向发送端返回完成报告。

调用关系：
    traffic.dispatch 或协议适配器 → start_server → _receive；监听和连接均接入任务清理。
"""
from config.validation import validate_name as runtime_validate_name, validate_limits as runtime_validate_limits
from config.validation import validate_mtu as runtime_validate_mtu
from traffic.results import write_result as runtime_write_result
from contextlib import ExitStack
from traffic.transports.socket_scope import open_socket, tracked, ready
"""TCP 接收以 EOF 结束，按应用字节统计，不把 recv 调用次数当作数据包数。"""
import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor

from traffic import readiness as runtime
from common import types as tm
from network.native.control import prepare_local
from network.native.setup import TCP_PROTOCOLS, MULTIPATH
from network.native.routing import require_ipv4_return
from config.node import load_node_config
from config.capabilities import tcp_uses_ipv4_return


def _receive(listener, timeout, index, info):
    """接受一条连接，累计读取的字节数并回传完成状态；异常转换为该连接的错误统计。

    内部协作：
        `traffic.transports.socket_scope.tracked`
    """
    result = {"connection": index, "status": "error", "received_bytes": 0, "recv_calls": 0}
    try:
        listener.settimeout(timeout)
        with tracked(info, listener.accept()[0]) as connection:
            connection.settimeout(timeout)
            result["accepted_at"] = time.perf_counter()
            # 对端发送时长上限 120 秒；绝对上限防止持续小包让 idle timeout 永不触发。
            deadline = time.perf_counter() + 120 + timeout
            while True:
                if time.perf_counter() >= deadline:
                    raise TimeoutError("TCP stream exceeded the maximum experiment duration")
                chunk = connection.recv(65536)
                now = time.perf_counter()
                if not chunk:
                    result["completed_at"] = now
                    break
                result.setdefault("first_byte_at", now)
                result["last_byte_at"] = now
                result["received_bytes"] += len(chunk)
                result["recv_calls"] += 1
            result["status"] = "success" if result["received_bytes"] else "no_samples"
            connection.sendall((json.dumps({"status": result["status"], "received_bytes": result["received_bytes"]}) + "\n").encode())
    except Exception as exc:
        result["status"] = "error"
        result["error"] = str(exc)
    return result


def start_server(info):
    """准备 native 或 IPv4 回程，绑定连续端口并登记就绪，汇总所有接收连接的结果。

    内部协作：
        `config.validation.validate_limits`
        `config.validation.validate_mtu`
        `config.validation.validate_name`
    """
    if info.selected_ip_version != tm.IpVersion.Ipv4:
        raise ValueError("TCP experiment entry currently supports IPv4 only")
    if info.selected_network_layer not in TCP_PROTOCOLS | {tm.NetworkLayer.IP}:
        raise ValueError("TCP multicast and this network protocol are unsupported")
    runtime_validate_limits(info.selected_number_of_processes, info.selected_listen_port, info.timeout_seconds)
    runtime_validate_mtu(info.native_mtu)
    runtime_validate_name(info.selected_experiment_name)
    ipv4_return = tcp_uses_ipv4_return(info.selected_network_layer)
    if ipv4_return:
        require_ipv4_return(load_node_config())
    if info.selected_network_layer != tm.NetworkLayer.IP:
        # CLI 未提供 source_node 时，发起端 configure_client 会在发送 SYN 前远程检查回程。
        source_node = (getattr(info, "source_node", None) or None) if ipv4_return else None
        prepare_local(info.native_mtu, ipv4_return_to=source_node,
                      require_multipath_tcp=info.selected_network_layer in MULTIPATH)
    ports = [info.selected_listen_port + i for i in range(info.selected_number_of_processes)]
    listeners = []
    stack = ExitStack()
    try:
        for port in ports:
            listener = stack.enter_context(open_socket(info, socket.SOCK_STREAM, listener=True))
            listeners.append(listener)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, info.native_mtu - 40)
            listener.bind(("0.0.0.0", port))
            listener.listen(1)
        runtime.set_ready("TCP", ports, True)
        ready(info, True)
        with ThreadPoolExecutor(max_workers=len(listeners)) as pool:
            connections = list(pool.map(lambda i: _receive(listeners[i], info.timeout_seconds, i, info), range(len(listeners))))
    finally:
        runtime.set_ready("TCP", ports, False)
        ready(info, False)
        stack.close()
    starts = [r["first_byte_at"] for r in connections if "first_byte_at" in r]
    ends = [r["completed_at"] for r in connections if "completed_at" in r]
    elapsed = max(ends) - min(starts) if starts and ends else 0
    received = sum(r["received_bytes"] for r in connections)
    result = {"transport": "TCP", "status": "success" if all(r["status"] == "success" for r in connections) else "error",
              "network_layer": tm.NetworkLayer.turn_type_into_str(info.selected_network_layer),
              "measurement_window": "first application byte to last connection EOF; excludes TCP connect",
              "received_payload_bytes": received, "elapsed_seconds": elapsed,
              "goodput_mbit_s": received * 8 / elapsed / 1e6 if elapsed > 0 else 0,
              "connections": connections}
    if getattr(info, "allow_empty_result", False) and all(r["status"] == "no_samples" for r in connections):
        result["status"] = "no_samples"
    if info.selected_network_layer != tm.NetworkLayer.IP:
        result.update(native_wire=2, outer_udp_bytes=0)
    if getattr(info, "persist_result", True):
        runtime_write_result(info.selected_experiment_name, "server", result)
    if result["status"] == "error":
        raise RuntimeError(f"TCP server failed: {connections}")
    return result
