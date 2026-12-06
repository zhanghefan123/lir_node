"""维护节点唯一的流量任务注册表与可取消任务状态。

调用关系：
    HTTP 控制层调用 start/get/finish；后台 runner 执行 traffic.service.run；Task 管理套接字与停止事件。
"""
import contextlib
import hashlib
import json
import socket
import threading
import time

from traffic import readiness as runtime
from config.validation import validate_name as runtime_validate_name
from config.capabilities import MEASURED_NATIVE_PROTOCOLS


class Task:
    """一个可取消流量任务的套接字、就绪状态、结果和生命周期容器。"""
    def __init__(self):
        """建立任务锁、停止事件、套接字集合和结果状态，记录单调时钟起点。"""
        self.stop_event = threading.Event()  # 取消请求；事件置位不等于工作线程已完成退出。
        self.lock = threading.Lock()
        self.sockets = set()
        self.ready = False
        self.expected = None
        self.drain_until = None
        self.measurement_window = None
        self.measurement_start_unix_ms = None
        self.state = "running"
        self.result = None
        self.path_probability_history = None
        self.error = None
        self.started = time.monotonic()
        self.finished = None  # 后台执行函数退出后写入单调时钟结束时间。

    @contextlib.contextmanager
    def socket(self, kind, family=socket.AF_INET6):
        """创建并登记受任务管理的套接字，在上下文退出时移除并关闭它。"""
        sock = socket.socket(family, kind)
        with self.lock:
            if self.stop_event.is_set():
                sock.close()
                raise RuntimeError("traffic cancelled")
            self.sockets.add(sock)
        try:
            yield sock
        finally:
            with self.lock:
                self.sockets.discard(sock)
            sock.close()

    def cancel(self):
        """设置停止事件并关闭已登记套接字，使阻塞收发尽快退出。"""
        self.stop_event.set()
        with self.lock:
            for sock in list(self.sockets):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()

    def snapshot(self):
        """持有任务锁读取状态、耗时、结果和路径概率历史，返回查询快照。"""
        with self.lock:
            return {"state": self.state, "ready": self.ready,
                    "elapsed_seconds": (self.finished or time.monotonic()) - self.started,
                    "result": self.result, "error": self.error,
                    "path_probability_history": self.path_probability_history}


_lock = threading.Lock()
_jobs = {}


def start(data, runner):
    """批量 MAB 任务在运行身份锁内登记，其他协议沿用通用注册表。"""
    if data.get("selected_network_layer") == "SEC_PATH_MAB":
        from learning.controllers.batch_run import traffic_scope
        with traffic_scope(data):
            return _start(data, runner)
    return _start(data, runner)


def _start(data, runner):
    """按实验名和角色幂等登记任务，限制并发数，并启动后台执行线程。

    参数：
        data：请求字典，experiment_name 与 role 共同标识任务。
        runner：签名为 runner(data, task) 的后台执行函数。
    返回：任务当前状态快照；返回时业务可能仍在运行。
    状态约束：相同任务标识只接受参数相同的重试；每节点最多同时运行四个任务。

    内部协作：
        `config.validation.validate_name`
        `traffic.jobs.Task`
    """
    name, role = data.get("experiment_name", ""), data.get("role")
    runtime_validate_name(name)
    if not name or len(name) > 160 or role not in ("client", "server"):
        raise ValueError("traffic requires experiment_name (1..160 characters) and client/server role")
    layer = data.get("selected_network_layer")
    if layer not in ("SRV6", "IPV6", "IP", "LIR", "SEC_PATH_MAB") and not (
            data.get("measured_unicast") is True and layer in MEASURED_NATIVE_PROTOCOLS):
        raise ValueError("unsupported traffic job network layer; fixed path protocols require measured_unicast=true")
    if type(data.get("measured_unicast", False)) is not bool:
        raise ValueError("measured_unicast must be boolean")
    key = (name, role)
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    with _lock:
        if key in _jobs:
            task, old = _jobs[key]
            if old != fingerprint:
                raise ValueError("experiment name already used with different parameters")
            return task.snapshot()
        completed = sorted((t.finished, k) for k, (t, _) in _jobs.items() if t.finished is not None)
        for _, old_key in completed[:-31]:
            del _jobs[old_key]
        if sum(t.state == "running" for t, _ in _jobs.values()) >= 4:
            raise ValueError("at most four traffic jobs may run per node")
        task = Task()
        task.layer = data.get("selected_network_layer")
        task.measured_unicast = data.get("measured_unicast", False)
        task.transport = data.get("transport_protocol", "UDP").upper()
        _jobs[key] = (task, fingerprint)

    def run():
        """调用注入的 runner，将返回值或异常写入任务，并记录最终状态和结束时间。"""
        try:
            result = runner(data, task)
            with task.lock:
                task.result = result
                task.state = "cancelled" if task.stop_event.is_set() else "completed"
        except Exception as exc:
            with task.lock:
                task.error = str(exc)
                task.state = "cancelled" if task.stop_event.is_set() else "failed"
        finally:
            with task.lock:
                task.ready = False
                task.finished = time.monotonic()

    threading.Thread(target=run, name=f"traffic-{role}-{name}", daemon=True).start()
    return task.snapshot()


def get(data):
    """按实验名与角色查找任务；不存在时抛出参数错误。"""
    with _lock:
        entry = _jobs.get((data.get("experiment_name"), data.get("role")))
    if entry is None:
        raise ValueError("unknown traffic job")
    if getattr(entry[0], "layer", None) == "SEC_PATH_MAB":
        from learning.controllers.batch_run import guard_traffic
        guard_traffic(data)
    return entry[0]


def cancel_all():
    """获取任务列表快照后逐个取消，避免持有注册表锁执行套接字关闭。"""
    with _lock:
        tasks = [task for task, _ in _jobs.values()]
    for task in tasks:
        task.cancel()


def stop_experiment(experiment, timeout):
    """取消本组任务并等待 runner 的 finally 完成；不影响其他实验，也不提前释放映射。"""
    with _lock:
        tasks = [task for (name, _), (task, _) in _jobs.items() if name == experiment]
    for task in tasks:
        with task.lock:
            running = task.finished is None
        if running:
            task.cancel()
    deadline = time.monotonic() + timeout
    while True:
        with _lock:
            active = [task for task in tasks if task.finished is None]
        if not active:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("traffic workers did not exit before reset")
        time.sleep(0.05)


def require_stopped(experiment):
    """确认指定实验不存在运行中的任务，为映射租约释放提供前置检查。"""
    with _lock:
        tasks = [task for (name, _), (task, _) in _jobs.items() if name == experiment]
    for task in tasks:
        if task.snapshot()["state"] == "running":
            raise ValueError("传输任务尚未退出，不能释放协议映射")


def finish(data):
    """为 UDP 接收端登记完成信息，使用共同截止或显式收尾时长；普通调用默认两秒。

    参数：data 中的 sent_packets 是每条 UDP 流的发送包数，供测量接收器核对。
    注意：完成通知启动接收收尾，不代表接收线程已经退出，也不会直接释放映射。

    内部协作：
        `traffic.jobs.get`
    """
    task = get(data)
    if task.layer in ("LIR", "SEC_PATH_MAB") and not task.measured_unicast:
        if data.get("role") != "server" or task.transport != "UDP":
            raise ValueError("native IPv4 finish requires a UDP server")
        now = time.monotonic()
        absolute = data.get("drain_deadline_monotonic_us")
        measurement_start = data.get("measurement_start_unix_ms")
        window = None
        if measurement_start is not None:
            duration, drain = data.get("measurement_duration_ms"), data.get("drain_seconds")
            if (task.layer != "SEC_PATH_MAB" or absolute is not None or type(measurement_start) is not int or
                    type(duration) is not int or not 0 < duration <= 120000 or
                    type(drain) is not int or not 0 <= drain <= 120):
                raise ValueError("invalid throughput receiver measurement window")
            # 与 startSync 相同的换算；同宿主机容器使用共同系统时钟。
            start = now + measurement_start / 1000 - time.time()
            if not now < start <= now + 30:
                raise ValueError("throughput measurement must be armed before the synchronized start")
            window = (start, start + duration / 1000)
            until = window[1] + drain
        elif absolute is not None:
            if type(absolute) is not int or not now < absolute / 1e6 <= now + 300:
                raise ValueError("invalid shared receiver drain deadline")
            until = absolute / 1e6
        else:
            seconds = data.get("drain_seconds", 2)
            if type(seconds) is not int or not 0 <= seconds <= 120:
                raise ValueError("receiver drain_seconds must be 0..120")
            until = now + seconds
        with task.lock:
            if window is not None:
                if task.measurement_window is not None:
                    raise ValueError("receiver measurement window is already armed")
                task.measurement_start_unix_ms = measurement_start
                task.measurement_window = window
            task.drain_until = until if task.drain_until is None else min(task.drain_until, until)
        return task.snapshot()
    counts = data.get("sent_packets")
    if data.get("role") != "server" or task.transport != "UDP" or not isinstance(counts, list) or not 1 <= len(counts) <= 32 or any(
            type(n) is not int or not 0 <= n <= 10000000 for n in counts):
        raise ValueError("finish requires one sent_packets count per UDP stream")
    with task.lock:
        if task.expected is not None and task.expected != counts:
            raise ValueError("conflicting UDP completion counts")
        task.expected = counts
        if task.drain_until is None:
            task.drain_until = time.monotonic() + 2.0
    return task.snapshot()
