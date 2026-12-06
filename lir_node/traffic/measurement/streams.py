"""实现可取消的 TCP 字节流和带序号 UDP 测量收发。

调用关系：
    IPv6/SRv6 与 native 单播适配器准备地址和 opt → send/receive → 每流工作函数 → traffic.results。
"""
import contextlib
import hashlib
import json
import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from traffic import readiness as runtime
from traffic.results import write_result as runtime_write_result

HEADER = struct.Struct("!16sQ")
MAX_PACKETS = 10000000


def _configure_socket(sock, opt):
    """存在 socket_mark 选项时设置策略路由标记；MSS 和分片参数由各收发函数设置。"""
    # 接收连接会继承监听套接字的标记，TCP ACK 也使用相同路由标记。
    if opt.get("socket_mark"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_MARK, opt["socket_mark"])

def _tcp_client(info, task, opt, address, source, index):
    """建立一条 TCP 连接，按时长发送字节并核对接收端完成报告，返回该连接的统计。

    内部协作：
        `traffic.measurement.streams._configure_socket`
    """
    result = {"stream": index, "status": "error", "sent_bytes": 0}
    try:
        with task.socket(socket.SOCK_STREAM, opt.get("family", socket.AF_INET6)) as sock:
            _configure_socket(sock, opt)
            sock.settimeout(opt["timeout"])
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, opt["tcp_mss"])
            if source:
                sock.bind((source, 0))
            before = time.monotonic()
            sock.connect((address, opt["port"] + index))
            result["connect_seconds"] = time.monotonic() - before
            started = time.monotonic()
            deadline = started + opt["duration_seconds"]
            from traffic.transports.socket_scope import send_stream_until
            sock.setblocking(False)
            payload = b"s" * opt["payload_size"]
            while time.monotonic() < deadline and not task.stop_event.is_set():
                send_stream_until(sock, payload, deadline, task.stop_event.is_set, result)
                if opt["interval"]:
                    task.stop_event.wait(min(opt["interval"], max(0, deadline - time.monotonic())))
            if task.stop_event.is_set():
                raise RuntimeError("traffic cancelled")
            result["send_seconds"] = time.monotonic() - started
            sock.settimeout(opt["timeout"])
            sock.shutdown(socket.SHUT_WR)
            response = bytearray()
            report_deadline = time.monotonic() + opt["timeout"]
            while b"\n" not in response:
                remaining = report_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("TCP completion report deadline exceeded")
                sock.settimeout(remaining)
                chunk = sock.recv(4096)
                if not chunk or len(response) + len(chunk) > 4096:
                    raise RuntimeError("missing receiver completion report")
                response.extend(chunk)
            report = json.loads(response.split(b"\n", 1)[0])
            result["received_bytes"] = report["received_bytes"]
            if report.get("status") != "success" or result["received_bytes"] != result["sent_bytes"]:
                raise RuntimeError("TCP receiver byte count mismatch")
            result["completion_seconds"] = time.monotonic() - started
            result["status"] = "success"
    except Exception as exc:
        result["error"] = str(exc)
    return result


def _udp_client(info, task, opt, address, source, index, window=None):
    """发送带实验摘要和连续序号的 UDP 数据报，记录实际发包数和错误。

    内部协作：
        `traffic.measurement.streams._configure_socket`
    """
    result = {"stream": index, "status": "error", "sent_packets": 0, "sent_bytes": 0}
    try:
        with task.socket(socket.SOCK_DGRAM, opt.get("family", socket.AF_INET6)) as sock:
            _configure_socket(sock, opt)
            sock.settimeout(opt["timeout"])
            if opt.get("family", socket.AF_INET6) == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_DONTFRAG, 1)
            else:
                sock.setsockopt(socket.IPPROTO_IP, 10, 2)  # Linux 上启用严格路径 MTU 检查，禁止依赖 IPv4 分片。
            if source:
                sock.bind((source, 0))
            token = hashlib.sha256(opt["experiment_name"].encode()).digest()[:16]
            from traffic.transports.udp.datagram import submit_until
            sock.setblocking(False)
            body = b"s" * (opt["payload_size"] - HEADER.size)
            started = time.monotonic()
            deadline = started + opt["duration_seconds"]
            while time.monotonic() < deadline and not task.stop_event.is_set():
                seq = result["sent_packets"]
                if seq >= MAX_PACKETS:
                    raise RuntimeError("UDP stream exceeded 10000000 packet measurement limit")
                # UDP 使用未连接的套接字发送，避免拓扑切换时的 ICMP 错误影响后续发送。
                # 已经提交的数据报所对应的错误不应被算到下一次发送。
                packet = HEADER.pack(token, seq) + body
                try:
                    if not submit_until(sock, packet, (address, opt["port"] + index), deadline, task.stop_event.is_set, window=window):
                        break
                    sent = len(packet)
                except OSError as exc:
                    result["send_errors"] = result.get("send_errors", 0) + 1
                    result["last_send_error"] = str(exc)
                    if window is not None or exc.errno == 90:  # EMSGSIZE 表示载荷或 MTU 配置错误，不能当作普通丢包忽略。
                        raise
                    task.stop_event.wait(0.01)
                    continue
                if sent != len(packet):
                    raise RuntimeError("partial UDP datagram send")
                result["sent_packets"] += 1
                result["sent_bytes"] += sent
                if opt["interval"]:
                    task.stop_event.wait(min(opt["interval"], max(0, deadline - time.monotonic())))
            if task.stop_event.is_set():
                raise RuntimeError("traffic cancelled")
            result["send_seconds"] = time.monotonic() - started
            result["status"] = "success" if result["sent_packets"] else "no_samples"
            if not result["sent_packets"]:
                result["error"] = "no UDP datagrams were accepted by the sending socket"
    except Exception as exc:
        result["error"] = str(exc)
    return result


def send(info, task, opt, address, source):
    """并行执行各发送流，汇总发送量、时长和状态，并按需写入客户端结果。"""
    monitor = None
    if getattr(info, "native_measurement", False):
        from traffic.queue_monitor import QueueMonitor, UDPSubmitWindow
        monitor = UDPSubmitWindow() if opt["transport"] == "UDP" else QueueMonitor()
    try:
        sender = _tcp_client if opt["transport"] == "TCP" else (
            lambda *args: _udp_client(*args, window=monitor))
        with ThreadPoolExecutor(max_workers=opt["processes"]) as pool:
            streams = list(pool.map(lambda i: sender(info, task, opt, address, source, i), range(opt["processes"])))
        result = dict(opt, streams=streams,
                      sent_bytes=sum(r["sent_bytes"] for r in streams),
                      status="success" if all(r["status"] == "success" for r in streams) else "error")
        if monitor is not None:
            try:
                monitor.finish(timeout=opt["timeout"], cancelled=task.stop_event.is_set)
            except Exception as exc:
                result.update(status="error", error=str(exc))
            finally:
                result.update(monitor.result)
    finally:
        if monitor is not None:
            monitor.close()
    address_family = "ipv4" if opt.get("family") == socket.AF_INET else "ipv6"
    result["destination_" + address_family] = address
    result["source_" + address_family] = source
    if getattr(info, "persist_result", True):
        runtime_write_result(opt["experiment_name"], "client", result)
    return result


def _tcp_receiver(listener, task, opt, index):
    """接收一条 TCP 字节流直至结束或超时，将字节数和状态回告发送端。"""
    result = {"stream": index, "status": "error", "received_bytes": 0}
    try:
        deadline = time.monotonic() + opt["timeout"]
        listener.settimeout(0.25)
        while True:
            if task.stop_event.is_set() or time.monotonic() >= deadline:
                raise TimeoutError("TCP accept cancelled or timed out")
            try:
                conn, _ = listener.accept()
                break
            except socket.timeout:
                continue
        with conn:
            with task.lock:
                task.sockets.add(conn)
            try:
                conn.settimeout(opt["timeout"])
                deadline = time.monotonic() + opt["duration_seconds"] + opt["timeout"]
                while not task.stop_event.is_set():
                    conn.settimeout(max(0.001, min(opt["timeout"], deadline - time.monotonic())))
                    if time.monotonic() >= deadline:
                        raise TimeoutError("TCP receive deadline exceeded")
                    data = conn.recv(65536)
                    now = time.monotonic()
                    if not data:
                        result["completed_at"] = now
                        break
                    result.setdefault("first_byte_at", now)
                    result["last_byte_at"] = now
                    result["received_bytes"] += len(data)
                if task.stop_event.is_set():
                    raise RuntimeError("traffic cancelled")
                result["status"] = "success" if result["received_bytes"] else "no_samples"
                conn.sendall((json.dumps({"status": result["status"], "received_bytes": result["received_bytes"]}) + "\n").encode())
            finally:
                with task.lock:
                    task.sockets.discard(conn)
    except Exception as exc:
        result["error"] = str(exc)
    return result


def _udp_receiver(sock, task, opt, index):
    """按实验摘要与序号统计唯一包、重复包和乱序包，并等待发送完成后的收尾窗口。"""
    result = {"stream": index, "status": "error", "received_packets": 0, "received_bytes": 0,
              "duplicates": 0, "reordered_packets": 0, "invalid_packets": 0}
    seen = bytearray((MAX_PACKETS + 7) // 8)
    token = hashlib.sha256(opt["experiment_name"].encode()).digest()[:16]
    highest = -1
    deadline = time.monotonic() + opt["duration_seconds"] + 2 * opt["timeout"] + 2
    sock.settimeout(0.25)
    try:
        while not task.stop_event.is_set():
            with task.lock:
                end, expected = task.drain_until, task.expected
            if end is not None and time.monotonic() >= end:
                if len(expected) != opt["processes"] or highest >= expected[index]:
                    raise ValueError("UDP completion counts do not match the received streams")
                result["sent_packets"] = expected[index]
                result["lost_packets"] = expected[index] - result["received_packets"]
                result["loss_ratio"] = result["lost_packets"] / expected[index] if expected[index] else None
                result["status"] = "success"
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("missing UDP finishTraffic request")
            try:
                data = sock.recv(65535)
            except socket.timeout:
                continue
            if len(data) != opt["payload_size"] or len(data) < HEADER.size:
                result["invalid_packets"] += 1
                continue
            identity, seq = HEADER.unpack_from(data)
            if identity != token or seq >= MAX_PACKETS:
                result["invalid_packets"] += 1
                continue
            byte, bit = seq // 8, 1 << (seq % 8)
            if seen[byte] & bit:
                result["duplicates"] += 1
                continue
            seen[byte] |= bit
            if seq < highest:
                result["reordered_packets"] += 1
            highest = max(highest, seq)
            result["received_packets"] += 1
            result["received_bytes"] += len(data)
        if task.stop_event.is_set():
            raise RuntimeError("traffic cancelled")
    except Exception as exc:
        result["error"] = str(exc)
    return result


def receive(info, task, opt, bind_address):
    """绑定全部接收端口、登记就绪状态并并行接收，最终汇总接收结果和清理就绪标记。

    内部协作：
        `traffic.results.write_result`
        `traffic.readiness.set_ready`
        `traffic.measurement.streams._configure_socket`
    """
    ports = [opt["port"] + i for i in range(opt["processes"])]
    sockets = []
    registered = False
    try:
        with contextlib.ExitStack() as stack:
            for port in ports:
                sock = stack.enter_context(task.socket(socket.SOCK_STREAM if opt["transport"] == "TCP" else socket.SOCK_DGRAM, opt.get("family", socket.AF_INET6)))
                _configure_socket(sock, opt)
                if opt.get("family", socket.AF_INET6) == socket.AF_INET6:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                if opt["transport"] == "TCP":
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, opt["tcp_mss"])
                else:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 160 * 1024 * 1024)
                sock.bind((bind_address, port))
                if opt["transport"] == "TCP":
                    sock.listen(1)
                sockets.append(sock)
            runtime.set_ready(opt["transport"], ports, True)
            registered = True
            with task.lock:
                task.ready = True
            receiver = _tcp_receiver if opt["transport"] == "TCP" else _udp_receiver
            with ThreadPoolExecutor(max_workers=len(sockets)) as pool:
                streams = list(pool.map(lambda i: receiver(sockets[i], task, opt, i), range(len(sockets))))
    finally:
        if registered:
            runtime.set_ready(opt["transport"], ports, False)
        with task.lock:
            task.ready = False
    elapsed = opt["duration_seconds"]
    if opt["transport"] == "TCP":
        starts = [r["first_byte_at"] for r in streams if "first_byte_at" in r]
        ends = [r["completed_at"] for r in streams if "completed_at" in r]
        elapsed = max(ends) - min(starts) if starts and ends else 0
    received = sum(r["received_bytes"] for r in streams)
    result = dict(opt, streams=streams, received_payload_bytes=received, elapsed_seconds=elapsed,
                  measurement_window="first byte to final EOF" if opt["transport"] == "TCP" else "configured send duration; 2-second drain excluded",
                  goodput_mbit_s=received * 8 / elapsed / 1e6 if elapsed > 0 else 0,
                  status="success" if all(r["status"] == "success" for r in streams) else "error")
    if opt["transport"] == "UDP":
        result["sent_packets"] = sum(r.get("sent_packets", 0) for r in streams)
        result["received_packets"] = sum(r["received_packets"] for r in streams)
        result["lost_packets"] = sum(r.get("lost_packets", 0) for r in streams)
        result["loss_ratio"] = result["lost_packets"] / result["sent_packets"] if result["sent_packets"] else None
    if getattr(info, "persist_result", True):
        runtime_write_result(opt["experiment_name"], "server", result)
    return result
