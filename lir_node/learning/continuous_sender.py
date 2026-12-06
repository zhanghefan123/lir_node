"""在线 UDP 共用的独立发送进程；未托管的动态入口仍用 ContinuousSender 适配器。"""
import time

from learning.pacing import AbsolutePacer, scheduled_packets


def run_continuous_sender(config, connection, commands, stop):
    """等待共同起点，沿当前路径按绝对时间表发送；迟到立即补发，截止后停止。"""
    state = dict(submitted=0, send_errors=0, first_send=None, last_send=None,
                 late_count=0, late_sum=0.0, late_max=0.0, failure=None)
    last_parent_check = 0.0
    cancelled_by_parent = False
    monitor = None

    def cancelled(deadline):
        """每轮检查截止，每 10 ms 检查取消及父通道，避免忙等中反复获取进程锁。"""
        nonlocal last_parent_check, cancelled_by_parent
        now = time.monotonic()
        if now - last_parent_check >= 0.01:
            last_parent_check = now
            cancelled_by_parent = stop.is_set()
            if commands.poll():
                try:
                    commands.recv()
                except EOFError:
                    pass
                cancelled_by_parent = True
                stop.set()
        return cancelled_by_parent or now >= deadline

    try:
        connection.setblocking(False)
        payload = b"f" * config["message_size"]
        address = (config["address"], config["port"])
        from traffic.queue_monitor import UDPSubmitWindow
        monitor = UDPSubmitWindow()
        commands.send({"kind": "ready"})
        while not commands.poll(0.05):
            if stop.is_set():
                return
        message = commands.recv()
        if message.get("kind") != "start":
            raise RuntimeError("continuous sender expected start")
        start, deadline = message["start"], message["deadline"]
        limit = scheduled_packets(message["duration"], config["interval"])
        pacer = AbsolutePacer(start, deadline, config["interval"], state, cancelled, stop,
            submit=lambda sock, data, addr: monitor.submit(sock, data, addr, deadline, lambda: cancelled(deadline)))
        while limit is None or state["submitted"] < limit:
            if not pacer.send(connection, payload, address):
                break
        monitor.finish(timeout=max(0, message["drain_deadline"] - time.monotonic()), cancelled=stop.is_set)
    except BaseException as exc:
        state["failure"] = f"{type(exc).__name__}: {exc}"
    finally:
        connection.close()
        if monitor is not None:
            state.update(monitor.result)
            try:
                monitor.close()
            except Exception as exc:
                state["failure"] = state["failure"] or f"queue monitor cleanup: {exc}"
        try:
            commands.send({"kind": "finished", "state": state})
        except (BrokenPipeError, EOFError, OSError):
            pass
        commands.close()


class ContinuousSender:
    """提供与现有 Future 相同的 done/result 接口，父进程无需增设监控线程。"""
    def __init__(self, context, config, connection, stop):
        """创建 spawn 子进程；子端不继承父进程的 Netlink 通道和线程锁。"""
        self.commands, child = context.Pipe()
        self.state = None
        self.stop = stop
        self.message_size = config["message_size"]
        self.worker = context.Process(target=run_continuous_sender,
            args=(config, connection, child, stop), name="mab-continuous-sender", daemon=True)
        try:
            self.worker.start()
        except BaseException:
            self.commands.close()
            raise
        finally:
            child.close()

    def ready(self, timeout, cancelled):
        """等待子进程准备，取消、提前退出或超时均阻止实验启动。"""
        deadline = time.monotonic() + timeout
        while not self.commands.poll(0.02):
            if cancelled.is_set() or not self.worker.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError("continuous sender did not become ready")
        if self.commands.recv().get("kind") != "ready":
            raise RuntimeError("continuous sender preparation failed")

    def arm(self, start, duration, drain_deadline):
        """在采集器准备完成后下发统一单调时间；开始前不提交业务包。"""
        self.commands.send(dict(kind="start", start=start, duration=duration, deadline=start + duration, drain_deadline=drain_deadline))

    def done(self):
        """非阻塞接收最终状态；进程异常退出且无摘要时保存显式错误。"""
        if self.state is None and self.commands.poll():
            try:
                message = self.commands.recv()
                if message.get("kind") != "finished":
                    raise RuntimeError("unexpected continuous sender response")
                self.state = message["state"]
            except EOFError:
                self.state = {"failure": "continuous sender closed without final counters"}
        if self.state is None and not self.worker.is_alive():
            # poll 与进程退出之间可能恰好写入最终摘要，退出后再检查一次。
            if self.commands.poll():
                return self.done()
            self.state = {"failure": "continuous sender exited without final counters"}
        return self.state is not None

    def result(self, timeout=None):
        """等待最终计数；永久发送错误向学习控制器传播，不能标记成正常完成。"""
        deadline = time.monotonic() + (timeout if timeout is not None else 5)
        while not self.done():
            if time.monotonic() >= deadline:
                raise RuntimeError("continuous sender stop timed out")
            self.worker.join(timeout=0.01)
        if self.state.get("failure"):
            raise RuntimeError(self.state["failure"])
        return dict(transport="UDP", sent_datagrams=self.state["submitted"],
                    sent_payload_bytes=self.state["submitted"] * self.message_size, **self.state)

    def close(self, timeout=1):
        """回收进程和管道；无法正常停止时强制回收并报告失败。"""
        self.stop.set()
        try:
            self.worker.join(timeout=min(1, max(0, timeout)))
            forced = self.worker.is_alive()
            if forced:
                self.worker.terminate()
                self.worker.join(timeout=1)
            if self.worker.is_alive():
                self.worker.kill()
                self.worker.join(timeout=1)
            if forced or self.worker.exitcode != 0:
                raise RuntimeError("continuous sender did not exit cleanly")
        finally:
            self.commands.close()
