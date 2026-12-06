"""native 队列的起止诊断；TCP 查询起止状态；UDP 额外在提交前限制整条本地发送链路。"""
import fcntl
import os
import threading
import json
import subprocess
import time

from common.types import NetlinkMessageType
from network.kernel.netlink import NetlinkClient

POLICY = "native_device_queue_v1"
UDP_POLICY = "native_udp_submit_window_v2"
UDP_WINDOW = 256
UDP_REFILL = 64


def qdisc_snapshot():
    rows = json.loads(subprocess.run(["tc", "-j", "-s", "qdisc", "show", "dev", "pv0"],
                                    check=True, capture_output=True, text=True, timeout=2).stdout)
    # 当前 pv0 单发送队列；仅统计根 qdisc，避免层次 qdisc 重复计数。
    roots = [r for r in rows if r.get("root") is True or r.get("parent") == "root"]
    if len(roots) != 1:
        raise RuntimeError("expected one root pv0 qdisc")
    if not all(type(roots[0].get(k)) is int and roots[0][k] >= 0 for k in ("drops", "backlog", "qlen")):
        raise RuntimeError("pv0 qdisc statistics unavailable")
    result = {k: roots[0][k] for k in ("drops", "backlog", "qlen")}
    result.update(kind=roots[0].get("kind"), handle=roots[0].get("handle"),
                  limit=roots[0].get("options", {}).get("limit"))
    return result


class QueueMonitor:
    def __init__(self):
        self.client = None
        self.lease = None
        self.result = {"send_backpressure": {"policy": POLICY}, "sender_queue_drained": False}
        try:
            # 所有测量发送器共用 netns 锁；一个实验的多流由同一个 monitor 管理。
            # 不删除锁文件，避免另一个进程持有旧 inode 时创建第二把锁。
            namespace = os.stat("/proc/self/ns/net").st_ino
            self.lease = open(f"/tmp/pvm-native-measurement-{namespace}.lock", "a")
            try:
                fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("source netns already has an active native measurement") from exc
            self.client = NetlinkClient()
            self.base = self.snapshot()
            self.qdisc_base = qdisc_snapshot()
            if (self.base["pending_packets"] or self.base["pending_bytes"] or
                    self.qdisc_base["qlen"] or self.qdisc_base["backlog"]):
                raise RuntimeError("native measurement requires an idle source queue")
            # 固定所有 native 测量源端的 qdisc，避免先跑 UDP 或 TCP 改变后续实验条件。
            # 已持独占测量锁且队列空闲；不在正式发送阶段替换队列。
            if self.qdisc_base["kind"] != "pfifo" or self.qdisc_base["limit"] != UDP_WINDOW:
                subprocess.run(["tc", "qdisc", "replace", "dev", "pv0", "root", "handle", "1:",
                                "pfifo", "limit", str(UDP_WINDOW)], check=True, capture_output=True,
                               text=True, timeout=2)
            self.qdisc_base = qdisc_snapshot()
            if (self.qdisc_base["kind"] != "pfifo" or self.qdisc_base["limit"] != UDP_WINDOW or
                    self.qdisc_base["qlen"] or self.qdisc_base["backlog"]):
                raise RuntimeError("native measurement requires idle pv0 pfifo limit 256")
            self.result["send_backpressure"].update(qdisc_kind="pfifo", qdisc_limit=UDP_WINDOW)
            self.result.update(native_tx_baseline=self.base, qdisc_baseline=self.qdisc_base)
        except BaseException:
            self.close()
            raise

    def snapshot(self):
        reply = self.client.send_netlink_data_and_retrieve_string("tx-progress", NetlinkMessageType.CMD_NATIVE_TRANSPORT)
        state = {k: int(v) for k, v in (part.split("=", 1) for part in reply.split())}
        self.result["native_tx_snapshot"] = state
        required = ("transmitted", "accepted", "completed", "pending_packets", "pending_bytes",
                    "local_drops", "stops", "wakes", "busy", "stopped_ns", "peak_packets", "peak_bytes",
                    "packet_low", "byte_low")
        if state.get("schema") != 2 or any(k not in state or state[k] < 0 for k in required):
            raise RuntimeError("update pvm.ko: native queue progress schema 2 required")
        if (state.get("enabled") != 1 or state.get("stopped") or state.get("paused") or state.get("error")
                or state.get("packet_limit") != 256 or state.get("byte_limit") != 1048576
                or state.get("packet_low") != 128 or state.get("byte_low") != 524288):
            raise RuntimeError(f"native queue is unavailable or has inconsistent limits: {state}")
        self.result["send_backpressure"].update(packet_limit=state["packet_limit"],
            byte_limit=state["byte_limit"], packet_low=state["packet_low"], byte_low=state["byte_low"])
        return state

    def finish(self, timeout=10, cancelled=None):
        started = time.monotonic()
        deadline = started + timeout
        failure = None
        try:
            while True:
                state = self.snapshot()
                qdisc = qdisc_snapshot()
                delta = {k: state[k] - self.base[k] for k in
                         ("transmitted", "accepted", "completed", "local_drops", "stops", "wakes", "busy", "stopped_ns")}
                delta.update(pending_packets=state["pending_packets"], pending_bytes=state["pending_bytes"],
                             qdisc_drops=qdisc["drops"]-self.qdisc_base["drops"], qdisc_qlen=qdisc["qlen"])
                self.result.update(native_tx_progress=delta, qdisc_final=qdisc)
                if any(qdisc[k] != self.qdisc_base[k] for k in ("kind", "handle", "limit")):
                    raise RuntimeError("pv0 qdisc configuration changed during measurement")
                if any(v < 0 for v in delta.values()) or delta["local_drops"] or delta["qdisc_drops"]:
                    failure = failure or f"native send queue dropped packets or reset counters: {delta}"
                    self.result["queue_error"] = failure
                drained = (not state["pending_packets"] and not state["pending_bytes"] and
                           not qdisc["qlen"] and not qdisc["backlog"] and delta["accepted"] == delta["completed"])
                self.result["sender_queue_drained"] = drained
                self.result["queue_drain_seconds"] = time.monotonic() - started
                if drained:
                    if failure is not None:
                        raise RuntimeError(failure)
                    return self.result
                if (cancelled is not None and cancelled()) or time.monotonic() >= deadline:
                    raise RuntimeError(f"{failure + '; ' if failure else ''}native send queue did not drain: {delta}")
                time.sleep(0.01)
        except Exception as exc:
            self.result["queue_error"] = str(exc)
            raise

    def close(self):
        try:
            if self.client is not None:
                client, self.client = self.client, None
                client.close()
        finally:
            if self.lease is not None:
                lease, self.lease = self.lease, None
                lease.close()


class UDPSubmitWindow(QueueMonitor):
    """本轮已提交 - 已处理 <= 256，涵盖 qdisc、native 队列和会话暂存。

    发送和额度记账由同一线程锁串行化；线程可共用一个窗口，独立实验不能
    共享 netns 基线。不得在同一命名空间同时运行不受测量锁管理的其他发送器。
    """
    def __init__(self):
        super().__init__()
        self.gate = threading.Lock()
        self.submitted = self.completed = 0
        self.failure = None
        self.last_counts = {k: self.base[k] for k in ("accepted", "completed", "transmitted", "local_drops")}
        self.stats = self.result["send_backpressure"]
        self.stats.update(policy=UDP_POLICY, submission_window_packets=UDP_WINDOW, refill_packets=UDP_REFILL,
                          submitted_datagrams=0, max_outstanding_packets=0,
                          progress_queries=0, progress_query_seconds=0.0,
                          credit_waits=0, credit_wait_seconds=0.0)

    def _refresh(self):
        """仅窗口用完时查询，缓存完成进度；旧快照只会保守少放行。调用方持 gate。"""
        started = time.monotonic()
        try:
            state = self.snapshot()
        finally:
            self.stats["progress_queries"] += 1
            self.stats["progress_query_seconds"] += time.monotonic() - started
        counts = {k: state[k] for k in self.last_counts}
        delta = {k: counts[k] - self.base[k] for k in counts}
        self.result["submission_progress"] = delta
        if (any(counts[k] < self.last_counts[k] for k in counts) or delta["local_drops"] or
                not 0 <= delta["transmitted"] <= delta["completed"] <= delta["accepted"] <= self.submitted):
            raise RuntimeError(f"UDP submission counters reset, dropped packets or include another sender: {delta}")
        self.last_counts = counts
        # 至少收回一批额度才继续提交，避免每处理一包就发送一包并重新查询。
        if UDP_WINDOW - (self.submitted - delta["completed"]) >= UDP_REFILL:
            self.completed = delta["completed"]

    def submit(self, connection, payload, address, deadline, cancelled=lambda: False):
        """提交成功才占额度；不可写不占额度；查询返回后再次核对截止，不补发欠包。"""
        from traffic.transports.udp.datagram import submit_datagram, wait_writable
        while True:
            credit_wait = False
            with self.gate:
                if self.failure is not None:
                    raise RuntimeError(self.failure)
                if time.monotonic() >= deadline or cancelled():
                    return False
                try:
                    if self.submitted - self.completed >= UDP_WINDOW:
                        self._refresh()
                    if time.monotonic() >= deadline or cancelled():
                        return False
                    if self.submitted - self.completed >= UDP_WINDOW:
                        credit_wait = True
                        self.stats["credit_waits"] += 1
                    elif submit_datagram(connection, payload, address):
                        self.submitted += 1
                        self.stats["submitted_datagrams"] = self.submitted
                        self.stats["max_outstanding_packets"] = max(
                            self.stats["max_outstanding_packets"], self.submitted - self.completed)
                        return True
                except Exception as exc:
                    self.failure = self.result["queue_error"] = str(exc)
                    raise
            # 额度不足时 socket 仍可能一直可写，必须等待处理进度，不能只等 POLLOUT。
            if credit_wait:
                started = time.monotonic()
                time.sleep(min(0.0002, max(0, deadline - started)))
                with self.gate:
                    self.stats["credit_wait_seconds"] += time.monotonic() - started
            else:
                wait_writable(connection, deadline)

    def finish(self, timeout=10, cancelled=None):
        try:
            super().finish(timeout, cancelled)
            progress = self.result["native_tx_progress"]
            if self.failure is not None or progress["accepted"] != self.submitted or progress["completed"] != self.submitted:
                raise RuntimeError(self.failure or f"UDP submissions do not reconcile: submitted={self.submitted}, native={progress}")
            return self.result
        except Exception as exc:
            self.result.update(sender_queue_drained=False, queue_error=str(exc))
            raise
