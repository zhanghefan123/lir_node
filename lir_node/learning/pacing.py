"""UDP regret 共用绝对时间节拍；固定、动态和路径批次迟到时立即补发，直到追上计划。

调用关系：固定批次和动态批次的子进程 → AbsolutePacer；结果控制器 → pacing_summary。
"""
import math
import time
from traffic.transports.udp.datagram import submit_datagram, wait_writable


def scheduled_packets(duration, interval):
    """计算左闭右开测量窗口内的发送时隙数；零间隔表示不限速，无有限目标。"""
    if not math.isfinite(interval) or interval < 0 or not math.isfinite(duration) or duration <= 0:
        raise ValueError("invalid UDP pacing duration or interval")
    if interval == 0:
        return None
    step = round(interval * 1e9)
    if step < 1:
        raise ValueError("UDP pacing interval must be at least one nanosecond")
    return (round(duration * 1e9) + step - 1) // step


class AbsolutePacer:
    """共用发送时钟；调用方提供取消检查和可中断等待，不涉及路由及采样配额。"""
    def __init__(self, start, deadline, interval, state, cancelled, stop, *, submit=None):
        """绑定共同单调起点及可累积的发送计数，跨批次不重新计时。"""
        scheduled_packets(deadline - start, interval)
        self.start_ns = round(start * 1e9)
        self.interval_ns = round(interval * 1e9)
        self.deadline = deadline
        self.state, self.cancelled, self.stop = state, cancelled, stop
        self.last_submit_ns = None
        self.submit = submit or submit_datagram

    def send(self, connection, payload, address):
        """提交一个计划包；暂时不可写重试同一序号，截止返回 False，永久错误抛出。"""
        # 时间表始终以实验起点为准；目标已过去时立即发送，不额外等待 interval。
        target_ns = self.start_ns + self.state["submitted"] * self.interval_ns
        while self._wait_until(target_ns):
            try:
                submit_ns = time.monotonic_ns()
                accepted = self.submit(connection, payload, address)
                if not accepted:
                    wait_writable(connection, self.deadline)
                    continue
            except OSError:
                self.state["send_errors"] += 1
                raise
            now = time.monotonic_ns()
            self._record_submit(submit_ns, now)
            return True
        return False

    def _wait_until(self, target_ns):
        """等到发送时刻；剩余超过 200 μs 时先休眠，最后一段循环检查时钟。"""
        spin_window = 0.0002
        while not self.cancelled(self.deadline):
            remaining_seconds = (target_ns - time.monotonic_ns()) / 1e9
            if remaining_seconds <= 0:
                # 等待结束后再检查截止，避免已过实验窗口仍发包。
                return not self.cancelled(self.deadline)
            if remaining_seconds > spin_window:
                self.stop.wait(min(remaining_seconds - spin_window, 0.01))
        return False

    def _record_submit(self, submit_ns, completed_ns):
        """记录实际提交间隔和相对原计划的落后时间，不调整下一次发送时刻。"""
        if self.last_submit_ns is not None:
            gap = submit_ns - self.last_submit_ns
            self.state["submit_gap_min_ns"] = min(self.state.get("submit_gap_min_ns", gap), gap)
            self.state["submit_gap_max_ns"] = max(self.state.get("submit_gap_max_ns", gap), gap)
            self.state["submit_gap_sum_ns"] = self.state.get("submit_gap_sum_ns", 0) + gap
        self.last_submit_ns = submit_ns
        planned_ns = self.start_ns + self.state["submitted"] * self.interval_ns
        late = max(0, completed_ns - planned_ns) / 1e9
        self.state["first_send"] = completed_ns / 1e9 if self.state["first_send"] is None else self.state["first_send"]
        self.state["last_send"] = completed_ns / 1e9
        self.state["late_count"] += int(self.interval_ns > 0 and late * 1e9 > self.interval_ns)
        self.state["late_sum"] += late
        self.state["late_max"] = max(self.state["late_max"], late)
        self.state["submitted"] += 1


def pacing_summary(duration, interval, planned, submitted, counted, late_max):
    """统一摘要字段；平均速率使用完整测量时长，应用提交与内核窗口计数分别报告。"""
    return dict(pacing_policy="absolute_schedule_catchup_v1" if interval > 0 else "unlimited_v1",
                target_pps=1 / interval if interval else None,
                rate_schedule_packets=scheduled_packets(duration, interval), planned_packets=planned,
                submitted_packets=submitted, achieved_submit_pps=submitted / duration if submitted is not None else None,
                achieved_regret_pps=counted / duration if counted is not None else None,
                unsent_planned_packets=max(0, planned - submitted) if planned is not None and submitted is not None else None,
                max_lateness_seconds=late_max)


def submit_gap_summary(state):
    """将成功提交的间隔计数转换为微秒；缺少样本时保留空值。"""
    summary = dict(submit_gap_scope="successful_userspace_send_call_start; not_wire_departure")
    for label in ("min", "max"):
        value = state.get("submit_gap_" + label + "_ns")
        summary["submit_gap_" + label + "_us"] = value / 1000 if value is not None else None
    submitted, gap_sum = state.get("submitted"), state.get("submit_gap_sum_ns")
    summary["submit_gap_mean_us"] = (gap_sum / (submitted - 1) / 1000
        if submitted is not None and submitted > 1 and gap_sum is not None else None)
    return summary
