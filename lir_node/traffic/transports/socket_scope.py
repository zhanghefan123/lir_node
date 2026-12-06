"""封装 native IPv4 套接字的创建、任务登记和生命周期。

调用关系：
    TCP/native UDP 收发器使用上下文管理器；能力校验与路由标记由 network.native 和 config 完成。
"""
import socket
import time
from contextlib import contextmanager


def wait_mab_start(info):
    """可选的在线 MAB 起点屏障；套接字准备后报告就绪，取消时无业务发送地退出。"""
    gate = getattr(info, "mab_start_event", None)
    if gate is None:
        return True
    info.mab_ready_event.set()
    while not gate.wait(0.01):
        if info.stop_event.is_set():
            return False
    return not info.stop_event.is_set() and time.monotonic() < info.mab_deadline


@contextmanager
def tracked(info, connection):
    """将现有连接登记到任务套接字集合，退出上下文时撤销登记并关闭连接。"""
    task = getattr(info, "traffic_task", None)
    try:
        if task is not None:
            with task.lock:
                if task.stop_event.is_set():
                    raise RuntimeError("traffic cancelled")
                task.sockets.add(connection)
        yield connection
    finally:
        if task is not None:
            with task.lock:
                task.sockets.discard(connection)
        connection.close()


def open_socket(info, kind, *, listener=False):
    """创建 IPv4 套接字，校验协议能力、按需设置策略路由标记，并接入任务取消机制。"""
    from config.node import load_node_config
    from network.native.setup import UNICAST, MULTICAST, MULTIPATH
    from network.native.routing import mark_socket, uses_marked_routes
    from config.capabilities import require_native_protocol, tcp_uses_ipv4_return
    sock = socket.socket(socket.AF_INET, kind)
    try:
        if info.selected_network_layer in UNICAST | MULTICAST | MULTIPATH:
            config = load_node_config()
            require_native_protocol(config["node"], info.selected_network_layer)
            ipv4_return = listener and kind == socket.SOCK_STREAM and tcp_uses_ipv4_return(info.selected_network_layer)
            if uses_marked_routes(config) and not ipv4_return:
                mark_socket(sock)
    except Exception:
        sock.close()
        raise
    return tracked(info, sock)


def ready(info, value):
    """将当前收发参数关联任务的就绪标志设置为指定值。"""
    task = getattr(info, "traffic_task", None)
    if task is not None:
        with task.lock:
            task.ready = value


def send_stream_until(connection, payload, deadline, cancelled, counters):
    """TCP 按实际写入字节计量，截止时允许最后一次业务写入只完成一部分。"""
    import select
    sent = 0
    data = memoryview(payload)
    while sent < len(data) and time.monotonic() < deadline and not cancelled():
        try:
            count = connection.send(data[sent:])
            if count == 0:
                raise ConnectionError("TCP send returned zero")
            sent += count
            counters["sent_bytes"] += count
        except (BlockingIOError, InterruptedError):
            select.select([], [connection], [], min(0.01, max(0, deadline-time.monotonic())))
    return sent


def cancelled(info):
    task = getattr(info, "traffic_task", None)
    event = getattr(info, "stop_event", None)
    return (task is not None and task.stop_event.is_set()) or (event is not None and event.is_set())
