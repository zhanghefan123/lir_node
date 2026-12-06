"""汇总学习进程耗时；只存累计值和每秒积压，不保存逐次计时明细。"""
from contextlib import contextmanager, nullcontext
import time


class LearningTiming:
    """单学习线程拥有的嵌套计时器；子阶段从父阶段独占耗时中扣除。"""

    def __init__(self, start, duration):
        """绑定共同单调起点，只在测量窗口内采集每秒批次积压快照。"""
        self.start, self.duration = start, duration
        self.active = True
        self.stages, self.counters, self.windows = {}, {}, {}
        self.stack = []

    @contextmanager
    def phase(self, name):
        """同时测量经过时间与当前线程 CPU 时间，异常路径也登记已发生的开销。"""
        path = self.stack[-1][0] + "/" + name if self.stack else name
        frame = [path, 0, 0]
        self.stack.append(frame)
        wall_start, cpu_start = time.perf_counter_ns(), time.thread_time_ns()
        try:
            yield
        finally:
            cpu = time.thread_time_ns() - cpu_start
            wall = time.perf_counter_ns() - wall_start
            self.stack.pop()
            row = self.stages.setdefault(path, dict(calls=0, wall_ns=0, cpu_ns=0,
                exclusive_wall_ns=0, exclusive_cpu_ns=0, max_wall_ns=0))
            row["calls"] += 1
            row["wall_ns"] += wall
            row["cpu_ns"] += cpu
            row["exclusive_wall_ns"] += max(0, wall - frame[1])
            row["exclusive_cpu_ns"] += max(0, cpu - frame[2])
            row["max_wall_ns"] = max(row["max_wall_ns"], wall)
            if self.stack:
                self.stack[-1][1] += wall
                self.stack[-1][2] += cpu

    def count(self, name, value=1):
        """登记查询返回批数、锁冲突等事件，不改变反馈和发布流程。"""
        self.counters[name] = self.counters.get(name, 0) + value

    def observe(self, simulator, retrieved):
        """记录已知发送批次相对已学习批次的积压；不是 ACK 网络时延。"""
        elapsed = time.monotonic() - self.start
        if not 0 <= elapsed < self.duration:
            return
        second = int(elapsed)
        sent = simulator.latest_sending_epoch
        learned = len(simulator.results.applied_feedbacks)
        received = len(simulator.results.feedbacks)
        if simulator.simulator_params.feedback_update_mode == 'segment_level':
            state = getattr(simulator, 'segment_feedback', {})
            row = self.windows.setdefault(second, dict(start_seconds=second,
                end_seconds=min(second + 1, self.duration), observations=0,
                max_unfinalized_batches=0, max_queued_feedback_records=0))
            row['observations'] += 1
            row['max_unfinalized_batches'] = max(row['max_unfinalized_batches'], max(0, sent - received))
            row['max_queued_feedback_records'] = max(row['max_queued_feedback_records'], retrieved)
            row.update(last_observed_seconds=elapsed, last_registered_sent_epoch=sent,
                finalized_batch_count=received, model_update_count=simulator.results.state_id,
                batches_with_learning=len(state.get('learned_batches', ())),
                processed_segment_count=len(state.get('events', ())))
            return  # 推送记录含段事件和最终批次，不能把记录数当作已取回批数。
        row = self.windows.setdefault(second, dict(start_seconds=second,
            end_seconds=min(second + 1, self.duration), observations=0,
            max_unlearned_batches=0, max_unretrieved_batches=0,
            max_retrieved_pending_batches=0))
        row["observations"] += 1
        row["max_unlearned_batches"] = max(row["max_unlearned_batches"], sent - learned)
        row["max_unretrieved_batches"] = max(row["max_unretrieved_batches"],
            max(0, sent - received - retrieved))
        row["max_retrieved_pending_batches"] = max(row["max_retrieved_pending_batches"], retrieved)
        row.update(last_observed_seconds=elapsed, last_registered_sent_epoch=sent,
                   last_learned_epoch=simulator.results.last_feedback_epoch,
                   learned_batch_count=learned, received_feedback_count=received)

    def summary(self):
        """输出含子阶段及独占口径，防止将父子累计耗时相加而重复统计。"""
        stages = {}
        for name, row in self.stages.items():
            stages[name] = dict(calls=row["calls"],
                total_wall_seconds=row["wall_ns"] / 1e9,
                total_thread_cpu_seconds=row["cpu_ns"] / 1e9,
                exclusive_wall_seconds=row["exclusive_wall_ns"] / 1e9,
                exclusive_thread_cpu_seconds=row["exclusive_cpu_ns"] / 1e9,
                mean_wall_ms=row["wall_ns"] / row["calls"] / 1e6,
                max_wall_ms=row["max_wall_ns"] / 1e6)
        return dict(schema_version=2, scope="async_parent_learning_loop_entry_to_exit",
            clocks=dict(wall="perf_counter_ns", cpu="thread_time_ns"),
            notes=["Totals include nested stages; use exclusive values to avoid double counting.",
                   "Wall time includes scheduling and blocking; thread CPU is not function-only CPU under cooperative scheduling.",
                   "Loop timing includes any pre-start wait and final sender join handled by this loop; feedback_drain is a separate root stage; CSV export is excluded.",
                   "Backlog is sampled once per loop during measurement; missing seconds have no observation, not zero backlog.",
                   "Push feedback_receive includes decode and receipt confirmations; event_wait blocks for events without querying feedback."],
            stages=stages, counters=dict(self.counters),
            backlog_by_second=[self.windows[key] for key in sorted(self.windows)])


def stage(simulator, name):
    """其他策略及收尾阶段不启用计时，保持共用算法函数的调用方式。"""
    timing = getattr(simulator, "learning_timing", None)
    return timing.phase(name) if timing is not None and timing.active else nullcontext()
