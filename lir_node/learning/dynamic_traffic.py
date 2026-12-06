"""动态 UDP regret 发送资源管理；内核控制采样，子进程按共同节拍持续提交。"""
import multiprocessing
import logging
import copy
import socket
import sys
import time
from contextlib import ExitStack

from learning.traffic import NativeMabTraffic
from learning.continuous_sender import ContinuousSender
from learning.pacing import scheduled_packets
from traffic.preparation import configure_client
from traffic.transports.socket_scope import open_socket
from traffic.transports.udp.native_udp import validate_client
from common import types as tm


class DynamicBatchTraffic(NativeMabTraffic):
    """独立进程持续发送，父进程接收内核自主采样反馈并完成队列排空及 regret 对账。"""
    independent_sender = True

    def __init__(self, simulator):
        """创建跨进程停止信号；Netlink 控制仍留在父进程。"""
        super().__init__(simulator)
        self.process_context = multiprocessing.get_context("spawn")
        self.stop_event = self.process_context.Event()
        self.armed = False

    def prepare(self):
        """实验开始前创建套接字与子进程，确认就绪后释放父进程的套接字引用。"""
        if self.future is not None or self.info.processes != 1:
            raise ValueError("dynamic regret requires one prepared sender")
        info = copy.copy(self.info)
        info.transmission_pattern = tm.TransmissionType.DURATION
        info.duration_seconds = self.simulator.simulator_params.experiment_time_elapsed_ms / 1000
        info.buffer_size = self.info.message_size
        validate_client(info)
        scheduled_packets(info.duration_seconds, info.interval)
        try:
            address = configure_client(self.info, "UDP")
            self.prepare_feedback()
            with ExitStack() as stack:
                connection = stack.enter_context(open_socket(self.info, socket.SOCK_DGRAM))
                connection.setblocking(False)
                config = dict(interval=self.info.interval, message_size=self.info.message_size,
                              address=address, port=self.info.destination_port)
                self.future = ContinuousSender(self.process_context, config, connection, self.stop_event)
                self.future.ready(self.info.timeout_seconds, self.simulator.stop_event)
        except BaseException:
            self.close()
            raise

    def arm(self):
        """采集器与首批就绪后，让子进程自行等待共同起点；采样由内核状态控制。"""
        if self.armed or self.future is None:
            raise RuntimeError("dynamic sender is not ready to arm")
        self.future.arm(self.simulator.sync_monotonic,
                        self.simulator.simulator_params.experiment_time_elapsed_ms / 1000,
                        self.simulator.drain_deadline())
        self.armed = True

    def close(self):
        """先结束提交并完成既有内核计数收尾，再确保子进程和管道全部回收。"""
        if self.closed:
            return self.result
        try:
            return super().close()
        finally:
            original_error = sys.exc_info()[1]
            if self.future is not None:
                try:
                    self.future.close(max(0, self.simulator.drain_deadline() - time.monotonic()) if self.armed else 1)
                except Exception:
                    if original_error is None:
                        raise
                    logging.getLogger(__name__).exception("continuous sender cleanup failed")
