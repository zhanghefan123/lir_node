"""真实 UDP 探测收发及限速；不生成交易，也不依赖 TCP 业务量。"""
import select
import socket
import struct
import threading
import time

from config.probing import PROBE_MAGIC, PROBE_PORT
from traffic.transports.udp.datagram import PROBE_RETRY, submit_datagram

HEADER = struct.Struct("!IIQ")
# UDP 的异步 ICMP 错误可能由前一次发送产生；不能归因给另一个对端或击穿共享接收器。


class PacketBudget:
    """按包计量的令牌桶，只允许积累最多八包的短时突发。"""
    def __init__(self, rate):
        """建立空预算；准备时间不会累计为大量待补发数据。"""
        self.rate, self.tokens, self.updated = rate, 0.0, time.monotonic()

    def available(self, now):
        """补充预算并返回可发送整数包数。"""
        self.tokens = min(8.0, self.tokens + max(0, now - self.updated) * self.rate)
        self.updated = now
        return int(self.tokens)

    def consume(self):
        """只有 sendto 成功提交后才扣除一包。"""
        self.tokens -= 1


class ProbeSocket:
    """每节点一个双向 UDP 套接字，接收线程及时消费探测载荷。"""
    def __init__(self, address, payload_bytes):
        """在就绪屏障之前绑定端点；端口冲突直接导致准备失败。"""
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.socket.bind((address, PROBE_PORT))
            self.socket.setblocking(False)
        except Exception:
            self.socket.close()
            raise
        self.padding = bytes(payload_bytes - HEADER.size)
        self.stopped = threading.Event()
        self.error = ""
        self.thread = threading.Thread(target=self.receive, name="chainmaker-probe-rx", daemon=True)
        self.thread.start()

    def send(self, address, epoch, token):
        """提交带批次凭据的探测；暂时不可写返回 False，不推进提交数量。"""
        payload = HEADER.pack(PROBE_MAGIC, epoch, token) + self.padding
        return submit_datagram(self.socket, payload, (address, PROBE_PORT), PROBE_RETRY)

    def receive(self):
        """只消费 UDP 载荷；学习 ACK 由 SEC_PATH_MAB 内核处理，不在此伪造反馈。"""
        try:
            while not self.stopped.is_set():
                readable, _, _ = select.select([self.socket], [], [], .05)
                if readable:
                    for _ in range(256):
                        try:
                            self.socket.recvfrom(65535)
                        except OSError as exc:
                            if exc.errno in PROBE_RETRY:
                                break
                            raise
        except Exception as exc:
            self.error = str(exc)

    def close(self):
        """停止接收线程后关闭套接字；调用方须先停止发送线程。"""
        self.stopped.set()
        self.thread.join(timeout=2)
        if self.thread.is_alive():
            raise RuntimeError("UDP probe receiver did not stop")
        self.socket.close()
