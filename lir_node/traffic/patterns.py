"""提供普通 UDP 的单次、批量和定时发送模式。

调用关系：
    UDP IP 客户端调用本模块；缺省参数通过 api.cli.interactive 询问，持续发送可派生多个进程。
"""
import socket
import time
from multiprocessing import Process, Lock, Value
from typing import List


def send_in_single(socket_tmp: socket.socket, dest_ip: str, dest_port: int, content: str = ""):
    """发送指定内容；内容为空时循环读取用户输入，直到输入 quit。"""
    if content == "":
        while True:
            send_message = input("请输入要发送的内容: (quit to exit)")
            if send_message == "quit":
                break
            else:
                socket_tmp.sendto(send_message.encode(), (dest_ip, dest_port))
    else:
        print(f"send content: {content}", flush=True)
        socket_tmp.sendto(content.encode(), (dest_ip, dest_port))


def send_in_batch(socket_tmp: socket.socket, dest_ip: str, dest_port: int, batch_size: int = -1, message_size: int = -1,
                  interval: float = -1):
    """按给定包数、字节数和间隔发送一批 UDP 数据，缺少参数时先询问用户。

    内部协作：
        `api.cli.interactive.get_info_for_batch`
    """
    print(f"get info for batch start | batch size {batch_size} | message size {message_size} | interval {interval}", flush=True)
    if (-1 == batch_size) or (-1 == message_size) or (-1 == interval):
        from api.cli.interactive import get_info_for_batch
        message_size, batch_size, interval = get_info_for_batch()

    content = ("f" * message_size).encode()
    for index in range(batch_size):

        socket_tmp.sendto(content, (dest_ip, dest_port))
        time.sleep(interval)


def send_for_duration(sockets: List[socket.socket], dest_ip: str, dest_port: int,
                      number_of_processes: int, buffer_size: int = -1,
                      duration_seconds: float = -1):
    """为各发送进程设置统一起点和截止时间，等待全部进程结束后汇总发包数。

    内部协作：
        `api.cli.interactive.get_info_for_buffer`
        `api.cli.interactive.get_info_for_duration`
    """
    if buffer_size == -1:
        from api.cli.interactive import get_info_for_buffer
        buffer_size = get_info_for_buffer()
    if duration_seconds <= 0:
        from api.cli.interactive import get_info_for_duration
        duration_seconds = get_info_for_duration()
    if duration_seconds <= 0:
        raise ValueError("duration_seconds must be positive")

    # 多进程
    processes = []

    # 发送的数据包的总数
    # 所有工作进程使用同一单调时钟起点与截止时间。
    # 避免把进程启动先后差异误计为协议吞吐量差异。
    scheduled_start = time.perf_counter() + 0.5
    send_packets = Value("i", 0)

    # 锁的定义
    multiprocesses_lock = Lock()

    # 准备进行多进程的发送
    for index in range(number_of_processes):
        modified_dest_port = dest_port + index
        socket_tmp = sockets[index]
        tmp_process = Process(target=send_for_duration_in_single_process,
                              args=(socket_tmp, dest_ip, modified_dest_port,
                                    index, buffer_size, send_packets,
                                    multiprocesses_lock, duration_seconds,
                                    scheduled_start))
        processes.append(tmp_process)

    # 进行所有进程的启动
    for p in processes:
        p.start()

    # 等待所有进程结束
    for p in processes:
        p.join()

    print(
        f"multiprocesses transmission successful | "
        f"duration={duration_seconds:.3f}s | "
        f"sent_packets={send_packets.value}",
        flush=True,
    )


def send_for_duration_in_single_process(socket_tmp: socket.socket, dest_ip: str,
                                        dest_port: int, process_index: int,
                                        buffer_size: int, send_packets: Value,
                                        multiprocesses_lock: Lock,
                                        duration_seconds: float,
                                        scheduled_start: float):
    """等待统一起点后持续发送到截止时间，并在锁保护下累计进程发包数。"""
    send_packets_count = 0
    send_string = ("a" * buffer_size).encode()
    print(f"buffer size {buffer_size}", flush=True)
    print(f"process {process_index} start transmission", flush=True)
    while True:
        remaining = scheduled_start - time.perf_counter()
        if remaining <= 0:
            break
        if remaining > 0.002:
            time.sleep(min(remaining / 2, 0.001))

    deadline = scheduled_start + duration_seconds
    while time.perf_counter() < deadline:
        socket_tmp.sendto(send_string, (dest_ip, dest_port))
        send_packets_count += 1
    with multiprocesses_lock:
        send_packets.value += send_packets_count
    print(f"process {process_index} transmission successful", flush=True)
