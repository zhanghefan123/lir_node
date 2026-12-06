"""通过普通 IPv4 UDP 套接字承载 native 路径协议。

调用关系：
    CLI、协议适配器和学习流量控制器 → start_client/start_server；路径映射由 preparation 和内核维护。
"""
from config.validation import validate_name as runtime_validate_name, validate_limits as runtime_validate_limits
from config.validation import validate_mtu as runtime_validate_mtu
from traffic.results import write_result as runtime_write_result
from contextlib import ExitStack
from traffic.transports.socket_scope import open_socket, ready, wait_mab_start, cancelled
"""pv0 上的普通 UDP：沿用客户端的目的列表，接收端正常加入多播组。"""
import socket
import math
import struct
import time
from concurrent.futures import ThreadPoolExecutor

from traffic import readiness as runtime
from common import types as tm
from network.native.control import prepare_local
from traffic.preparation import server_group
from network.native.setup import UNICAST, MULTICAST, MULTIPATH


def validate_client(info):
    """校验 native UDP 目的节点、MTU、发送模式和载荷大小。

    内部协作：
        `config.validation.validate_limits`
        `config.validation.validate_mtu`
        `config.validation.validate_name`
    """
    runtime_validate_limits(info.processes, info.destination_port, info.timeout_seconds)
    runtime_validate_mtu(info.native_mtu)
    runtime_validate_name(info.experiment_name)
    if info.transmission_pattern == tm.TransmissionType.DURATION:
        if not 0 < info.duration_seconds <= 120:
            raise ValueError("native UDP duration_seconds must be in (0, 120]")
        size = info.buffer_size
    elif info.transmission_pattern == tm.TransmissionType.BATCH:
        if (type(info.batch_size) is not int or not 1 <= info.batch_size <= 1000000 or
                not math.isfinite(info.interval) or not 0 <= info.interval < 5 or info.batch_size * info.interval > 120):
            raise ValueError("native UDP BATCH requires bounded size, interval < 5s and total interval time <= 120s")
        size = info.message_size
    elif info.transmission_pattern == tm.TransmissionType.SINGLE:
        size = len(info.content.encode("utf-8"))
    else:
        raise ValueError("native UDP supports SINGLE, BATCH and DURATION")
    if type(size) is not int or not 1 <= size <= info.native_mtu - 28:
        raise ValueError("native UDP payload must fit native_mtu - 28; use a smaller buffer/message")
    if info.transmission_pattern != tm.TransmissionType.DURATION and info.processes != 1:
        raise ValueError("native UDP SINGLE/BATCH uses one sender; set processes=1")


def send_duration(info, sockets, address, *, window):
    """并行执行持续时间发送，返回传输协议、总数据报数和总载荷字节数。"""
    if not 0 < info.duration_seconds <= 120 or not 1 <= info.buffer_size <= 65507:
        raise ValueError("invalid native UDP duration or payload size")
    deadline = getattr(info, "mab_deadline", time.monotonic() + info.duration_seconds)
    payload = b"f" * info.buffer_size
    counts = [0] * len(sockets)
    def send(index):
        """在指定发送流上循环发包，响应停止事件并记录该流的发送计数。"""
        from traffic.transports.udp.datagram import submit_until
        sockets[index].setblocking(False)
        while time.monotonic() < deadline:
            if getattr(info, "stop_event", None) is not None and info.stop_event.is_set():
                break
            if not submit_until(sockets[index], payload, (address, info.destination_port + index), deadline,
                                cancelled=lambda: cancelled(info), window=window):
                break
            counts[index] += 1
            if info.interval > 0:
                if getattr(info, "stop_event", None) is not None:
                    info.stop_event.wait(min(info.interval, max(0, deadline - time.monotonic())))
                else:
                    time.sleep(min(info.interval, max(0, deadline - time.monotonic())))
        return counts[index]
    try:
        with ThreadPoolExecutor(max_workers=len(sockets)) as pool:
            list(pool.map(send, range(len(sockets))))
    finally:
        info.native_sender_diagnostics.update(sent_datagrams=sum(counts), sent_payload_bytes=sum(counts) * len(payload))
    return {"transport": "UDP", "sent_datagrams": sum(counts), "sent_payload_bytes": sum(counts) * len(payload)}


def start_client(info):
    """准备 native 映射与套接字，执行单次、批量或持续发送并按需记录结果。

    内部协作：
        `traffic.transports.udp.native_udp.validate_client`
        `traffic.preparation.configure_client`
        `traffic.transports.udp.native_udp.send_duration`
    """
    from traffic.preparation import configure_client
    validate_client(info)
    address = getattr(info, "prepared_address", None) or configure_client(info, "UDP")
    sockets = []
    stack = ExitStack()
    from traffic.queue_monitor import UDPSubmitWindow
    monitor = UDPSubmitWindow()
    info.native_sender_diagnostics = monitor.result
    drain_attempted = False
    try:
        for _ in range(info.processes):
            connection = stack.enter_context(open_socket(info, socket.SOCK_DGRAM))
            sockets.append(connection)
            connection.settimeout(info.timeout_seconds)
        if info.transmission_pattern == tm.TransmissionType.DURATION:
            result = send_duration(info, sockets, address, window=monitor) if wait_mab_start(info) else {
                "transport": "UDP", "sent_datagrams": 0, "sent_payload_bytes": 0, "cancelled": True}
        else:
            payload = info.content.encode() if info.transmission_pattern == tm.TransmissionType.SINGLE else b"f" * info.message_size
            count = 1 if info.transmission_pattern == tm.TransmissionType.SINGLE else info.batch_size
            from traffic.transports.udp.datagram import submit_until
            deadline = time.monotonic() + (120 if info.transmission_pattern == tm.TransmissionType.BATCH else info.timeout_seconds)
            sockets[0].setblocking(False)
            monitor.result.update(transport="UDP", sent_datagrams=0, sent_payload_bytes=0)
            for _ in range(count):
                if not submit_until(sockets[0], payload, (address, info.destination_port), deadline, lambda: cancelled(info), window=monitor):
                    raise RuntimeError("native UDP send cancelled or exceeded deadline")
                monitor.result["sent_datagrams"] += 1
                monitor.result["sent_payload_bytes"] += len(payload)
                if info.transmission_pattern == tm.TransmissionType.BATCH and info.interval:
                    time.sleep(min(info.interval, max(0, deadline - time.monotonic())))
            result = {"transport": "UDP", "sent_datagrams": count, "sent_payload_bytes": count * len(payload)}
        info.native_sender_diagnostics.update(result)
        drain_attempted = True
        monitor.finish(timeout=getattr(info, "feedback_drain_seconds", 10), cancelled=lambda: cancelled(info))
        if cancelled(info):
            raise RuntimeError("native UDP traffic cancelled")
        result.update(monitor.result)
        result.update(native_wire=2, outer_udp_bytes=0)
        result["destination_ipv4"] = address
        if getattr(info, "persist_result", True):
            runtime_write_result(info.experiment_name, "client", result)
        return result
    except Exception as exc:
        # 发送失败仍在一个有界收尾预算内尝试排空，再由 OPT 上层关闭反馈；失败不转成功。
        if not drain_attempted:
            try:
                monitor.finish(timeout=getattr(info, "feedback_drain_seconds", 10), cancelled=lambda: cancelled(info))
            except Exception as drain_error:
                monitor.result["queue_cleanup_error"] = str(drain_error)
        monitor.result.update(status="error", error=str(exc))
        if getattr(info, "persist_result", True):
            runtime_write_result(info.experiment_name, "client", monitor.result)
        raise
    finally:
        try:
            monitor.close()
        finally:
            stack.close()


def start_server(info):
    """准备本地 native 接收及可选组播成员关系，登记端口就绪并汇总接收统计。

    内部协作：
        `config.validation.validate_limits`
        `config.validation.validate_mtu`
        `config.validation.validate_name`
    """
    if info.selected_ip_version != tm.IpVersion.Ipv4:
        raise ValueError("native UDP supports IPv4 only")
    runtime_validate_limits(info.selected_number_of_processes, info.selected_listen_port, info.timeout_seconds)
    runtime_validate_mtu(info.native_mtu)
    runtime_validate_name(info.selected_experiment_name)
    if info.selected_network_layer not in UNICAST | MULTICAST | MULTIPATH:
        raise ValueError("unsupported native UDP network protocol")
    group = server_group(info) if info.selected_network_layer in MULTICAST else None
    expected_size = getattr(info, "expected_payload_size", None)
    if expected_size is not None and (type(expected_size) is not int or not 1 <= expected_size <= info.native_mtu - 28):
        raise ValueError("expected_payload_size must fit native_mtu - 28")
    prepare_local(info.native_mtu)
    ports = [info.selected_listen_port + i for i in range(info.selected_number_of_processes)]
    sockets = []
    stack = ExitStack()
    def receive(index):
        """在一个接收端口累计包数和字节数，响应取消、超时及发送完成后的收尾期限。"""
        connection = sockets[index]
        result = {"received_datagrams": 0, "received_payload_bytes": 0, "status": "no_samples"}
        if expected_size is not None:
            result.update(received_payload_size_min=None, received_payload_size_max=None,
                          payload_size_mismatch_datagrams=0)
        opt_duration = getattr(info, "opt_measurement_seconds", None)
        opt_window = None
        measured = getattr(info, "measurement_window_required", False) or opt_duration is not None
        if measured:
            for phase in ("pre_window", "measurement", "drain"):
                result[phase + "_received_datagrams"] = 0
                result[phase + "_received_payload_bytes"] = 0
        task = getattr(info, "traffic_task", None)
        connection.settimeout(0.5 if task is not None else info.timeout_seconds)
        deadline = time.perf_counter() + info.timeout_seconds + 120
        if opt_duration is not None:
            deadline = time.perf_counter() + info.timeout_seconds + opt_duration + info.feedback_drain_seconds + 1
        try:
            while time.perf_counter() < deadline:
                if opt_window is not None and time.monotonic() >= opt_window[1] + info.feedback_drain_seconds:
                    result["status"] = "success"
                    return result
                if task is not None:
                    if task.stop_event.is_set():
                        raise RuntimeError("traffic cancelled")
                    with task.lock:
                        drain_until = task.drain_until
                    if drain_until is not None and time.monotonic() >= drain_until:
                        result["status"] = "success" if result["received_datagrams"] else "no_samples"
                        return result
                    if drain_until is not None:
                        connection.settimeout(max(0.000001, min(0.5, drain_until - time.monotonic())))
                try:
                    payload = connection.recvfrom(65535)[0]
                except socket.timeout:
                    if opt_duration is not None and opt_window is not None:
                        continue
                    if task is not None:
                        continue
                    raise
                now = time.perf_counter()
                result.setdefault("first_byte_at", now)
                result["last_byte_at"] = now
                result["received_datagrams"] += 1
                result["received_payload_bytes"] += len(payload)
                if measured:
                    received_at = time.monotonic()
                    if opt_duration is not None:
                        if opt_window is None:
                            opt_window = (received_at, received_at + opt_duration)
                        window = opt_window
                    else:
                        window = task.measurement_window
                    if window is None:
                        raise RuntimeError("data arrived before receiver measurement window was armed")
                    phase = "pre_window" if received_at < window[0] else "measurement" if received_at < window[1] else "drain"
                    result[phase + "_received_datagrams"] += 1
                    result[phase + "_received_payload_bytes"] += len(payload)
                if expected_size is not None:
                    size = len(payload)
                    if result["received_payload_size_min"] is None or size < result["received_payload_size_min"]:
                        result["received_payload_size_min"] = size
                    if result["received_payload_size_max"] is None or size > result["received_payload_size_max"]:
                        result["received_payload_size_max"] = size
                    if size != expected_size:
                        result["payload_size_mismatch_datagrams"] += 1
                connection.settimeout(0.5 if task is not None or opt_duration is not None else 5)
            result["status"] = "error"
            result["error"] = "UDP experiment exceeded maximum duration"
        except socket.timeout:
            result["status"] = "success" if result["received_datagrams"] else "no_samples"
        except Exception as exc:
            result["status"] = "error"
            result["error"] = str(exc)
        return result
    try:
        for port in ports:
            connection = stack.enter_context(open_socket(info, socket.SOCK_DGRAM))
            sockets.append(connection)
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 160 * 1024 * 1024)
            connection.bind(("0.0.0.0", port))
            if group:
                # ip_mreqn 指定 pv0 的 ifindex，避免在 eth0 上加入错误的组。
                request = struct.pack("=4s4si", socket.inet_aton(group), b"\0" * 4, socket.if_nametoindex("pv0"))
                connection.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, request)
        runtime.set_ready("UDP", ports, True)
        ready(info, True)
        with ThreadPoolExecutor(max_workers=len(sockets)) as pool:
            streams = list(pool.map(receive, range(len(sockets))))
    finally:
        runtime.set_ready("UDP", ports, False)
        ready(info, False)
        stack.close()
    starts = [row["first_byte_at"] for row in streams if "first_byte_at" in row]
    ends = [row["last_byte_at"] for row in streams if "last_byte_at" in row]
    elapsed = max(ends) - min(starts) if starts and ends else 0
    received = sum(row["received_payload_bytes"] for row in streams)
    result = {"transport": "UDP", "status": "success" if all(row["status"] == "success" for row in streams) else "error",
              "group_ipv4": group, "streams": streams, "received_payload_bytes": received,
              "received_datagrams": sum(row["received_datagrams"] for row in streams), "elapsed_seconds": elapsed,
              "goodput_mbit_s": received * 8 / elapsed / 1e6 if elapsed > 0 else 0}
    result.update(native_wire=2, outer_udp_bytes=0)
    if getattr(info, "measurement_window_required", False) or getattr(info, "opt_measurement_seconds", None) is not None:
        for phase in ("pre_window", "measurement", "drain"):
            for unit in ("datagrams", "payload_bytes"):
                field = phase + "_received_" + unit
                result[field] = sum(row[field] for row in streams)
    if getattr(info, "opt_measurement_seconds", None) is not None:
        result.update(measurement_window_origin="first_received_datagram",
                      measurement_seconds=info.opt_measurement_seconds,
                      measurement_goodput_mbit_s=result["measurement_received_payload_bytes"] * 8 / info.opt_measurement_seconds / 1e6,
                      measurement_received_pps=result["measurement_received_datagrams"] / info.opt_measurement_seconds)
    if getattr(info, "allow_empty_result", False) and all(row["status"] == "no_samples" for row in streams):
        result["status"] = "no_samples"
    if expected_size is not None:
        observed = [row for row in streams if row["received_datagrams"]]
        result.update(expected_payload_size=expected_size, native_mtu=info.native_mtu,
                      received_payload_size_min=min((row["received_payload_size_min"] for row in observed), default=None),
                      received_payload_size_max=max((row["received_payload_size_max"] for row in observed), default=None),
                      payload_size_mismatch_datagrams=sum(row["payload_size_mismatch_datagrams"] for row in streams))
        if result["payload_size_mismatch_datagrams"]:
            result["status"] = "error"
            result["error"] = f"expected {expected_size} payload bytes; {result['payload_size_mismatch_datagrams']} datagrams had a different length"
    from config.runtime import env_loader
    if getattr(info, "persist_result", True):
        runtime_write_result(info.selected_experiment_name, f"{env_loader.container_name}.server", result)
    if result["status"] == "error":
        raise RuntimeError(f"native UDP receiver failed: {result.get('error', '')}; {streams}")
    return result
