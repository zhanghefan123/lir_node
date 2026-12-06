"""发送普通 TCP 字节流并核对接收端确认的字节总数。

调用关系：
    traffic.dispatch → start_client → _send_connection；native 协议先由 preparation 建立映射。
"""
from config.validation import validate_name as runtime_validate_name, validate_limits as runtime_validate_limits
from config.validation import validate_mtu as runtime_validate_mtu
from traffic.results import write_result as runtime_write_result
from traffic.transports.socket_scope import open_socket, wait_mab_start, cancelled, send_stream_until
import json
import math
import socket
import time
from concurrent.futures import ThreadPoolExecutor

from traffic import readiness as runtime
from common import types as tm
from traffic.preparation import configure_client
from network.native.setup import TCP_PROTOCOLS


def _send_connection(info, address, index):
    """建立一个目的端口连接，执行单次、批量或持续发送，最后读取并校验接收完成报告。

    内部协作：
        `traffic.transports.socket_scope.open_socket`
    """
    result = {"connection": index, "port": info.destination_port + index, "status": "error", "sent_bytes": 0}
    try:
        with open_socket(info, socket.SOCK_STREAM) as connection:
            connection.settimeout(info.timeout_seconds)
            # 两端在握手前设置 MSS，同一实验的普通 IP 基线也使用相同上限。
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, info.native_mtu - 40)
            connect_start = time.perf_counter()
            connection.connect((address, info.destination_port + index))
            result["connect_seconds"] = time.perf_counter() - connect_start
            if not wait_mab_start(info):
                raise RuntimeError("TCP traffic cancelled before start")
            started = time.perf_counter()
            if info.transmission_pattern == tm.TransmissionType.SINGLE:
                payload = info.content.encode("utf-8")
                connection.sendall(payload)
                result["sent_bytes"] = len(payload)
            else:
                size = info.buffer_size if info.transmission_pattern == tm.TransmissionType.DURATION else info.message_size
                payload = b"f" * size
                deadline = getattr(info, "mab_deadline", time.monotonic() + (info.duration_seconds if info.transmission_pattern == tm.TransmissionType.DURATION else 120))
                count = 0
                connection.setblocking(False)
                while ((time.monotonic() < deadline) if info.transmission_pattern == tm.TransmissionType.DURATION else count < info.batch_size):
                    if cancelled(info):
                        raise RuntimeError("TCP traffic cancelled")
                    if time.monotonic() >= deadline:
                        if info.transmission_pattern == tm.TransmissionType.DURATION:
                            break
                        raise TimeoutError("TCP batch exceeded 120 seconds")
                    sent = send_stream_until(connection, payload, deadline, lambda: cancelled(info), result)
                    if cancelled(info):
                        raise RuntimeError("TCP traffic cancelled")
                    if info.transmission_pattern == tm.TransmissionType.BATCH and sent != len(payload):
                        raise TimeoutError("TCP batch exceeded its send deadline")
                    count += 1
                    if info.interval > 0:
                        if getattr(info, "stop_event", None) is not None:
                            info.stop_event.wait(min(info.interval, max(0, deadline - time.monotonic())))
                        else:
                            time.sleep(min(info.interval, max(0, deadline - time.monotonic())))
            result["send_seconds"] = time.perf_counter() - started
            # FIN 明确表示字节流结束，不能把 recv() 的一次返回当成一条消息。
            connection.settimeout(info.timeout_seconds)
            connection.shutdown(socket.SHUT_WR)
            response = bytearray()
            while b"\n" not in response:
                chunk = connection.recv(4096)
                if not chunk or len(response) + len(chunk) > 4096:
                    raise RuntimeError("missing or invalid receiver completion report")
                response.extend(chunk)
            report = json.loads(response.split(b"\n", 1)[0])
            result["received_bytes"] = report["received_bytes"]
            if report.get("status") != "success" or result["received_bytes"] != result["sent_bytes"]:
                raise RuntimeError("receiver byte count differs from the completed send")
            result["completion_seconds"] = time.perf_counter() - started
            result["status"] = "success"
    except Exception as exc:
        result["error"] = str(exc)
    return result


def start_client(info):
    """校验单播与发送参数，并行运行各连接，汇总结果后按需写入客户端报告。

    内部协作：
        `config.validation.validate_limits`
        `config.validation.validate_mtu`
        `config.validation.validate_name`
    """
    if info.selected_network_layer not in TCP_PROTOCOLS | {tm.NetworkLayer.IP}:
        raise ValueError("TCP supports IP and single-destination path protocols; multicast remains UDP-only")
    if info.destinations is None:
        from api.cli.native_client import UdpOtherClient
        nodes, address = UdpOtherClient.get_destinations(info)
        reverse = {value: name for name, value in info.name_to_id_mapping.items()}
        info.destinations = [reverse[node] for node in nodes]
    if len(info.destinations) != 1:
        raise ValueError("TCP requires exactly one destination")
    runtime_validate_limits(info.processes, info.destination_port, info.timeout_seconds)
    runtime_validate_mtu(info.native_mtu)
    runtime_validate_name(info.experiment_name)
    if info.transmission_pattern not in (tm.TransmissionType.SINGLE, tm.TransmissionType.BATCH, tm.TransmissionType.DURATION):
        raise ValueError("TCP supports SINGLE, BATCH and DURATION")
    if info.transmission_pattern == tm.TransmissionType.SINGLE and not info.content:
        raise ValueError("TCP SINGLE requires non-empty content")
    if info.transmission_pattern == tm.TransmissionType.BATCH and (
            type(info.batch_size) is not int or not 1 <= info.batch_size <= 1000000 or
            not math.isfinite(info.interval) or info.interval < 0 or info.batch_size * info.interval > 120):
        raise ValueError("TCP BATCH requires 1..1000000 writes and total interval time <= 120s")
    if info.transmission_pattern == tm.TransmissionType.DURATION and not 0 < info.duration_seconds <= 120:
        raise ValueError("TCP duration_seconds must be in (0, 120]")
    if info.transmission_pattern != tm.TransmissionType.SINGLE:
        size = info.buffer_size if info.transmission_pattern == tm.TransmissionType.DURATION else info.message_size
        if type(size) is not int or not 1 <= size <= 1024 * 1024:
            raise ValueError("TCP write size must be 1..1048576 bytes")
    if info.selected_network_layer == tm.NetworkLayer.IP:
        address = info.name_to_first_ipv4_mapping[info.destinations[0]]
    else:
        address = getattr(info, "prepared_address", None) or configure_client(info, "TCP")
    monitor = None
    if info.selected_network_layer != tm.NetworkLayer.IP:
        from traffic.queue_monitor import QueueMonitor
        monitor = QueueMonitor()
    try:
        with ThreadPoolExecutor(max_workers=info.processes) as pool:
            connections = list(pool.map(lambda i: _send_connection(info, address, i), range(info.processes)))
        result = {"transport": "TCP", "status": "success" if all(r["status"] == "success" for r in connections) else "error",
                  "destination_ipv4": address, "network_layer": tm.NetworkLayer.turn_type_into_str(info.selected_network_layer),
                  "connections": connections, "sent_bytes": sum(r["sent_bytes"] for r in connections)}
        if monitor is not None:
            try:
                monitor.finish(timeout=info.timeout_seconds, cancelled=lambda: cancelled(info))
            except Exception as exc:
                result.update(status="error", error=str(exc))
            finally:
                result.update(monitor.result)
    finally:
        if monitor is not None:
            monitor.close()
    if info.selected_network_layer != tm.NetworkLayer.IP:
        result.update(native_wire=2, outer_udp_bytes=0)
    if getattr(info, "persist_result", True):
        runtime_write_result(info.experiment_name, "client", result)
    if result["status"] != "success":
        raise RuntimeError(f"TCP client failed: {connections}")
    return result
