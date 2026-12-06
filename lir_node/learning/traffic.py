"""管理连续业务发送及内核采样反馈。

调用关系：
    固定批次通过 start 发放配额；动态批次通过 receive_dynamic_feedback 消费内核自主采样的推送。
"""
from learning.results.summary import update_summary

import copy
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from traffic import dispatch
from common import types as tm
from traffic.preparation import configure_client
from network.native.control import _command
from network.kernel.netlink import NetlinkClient
from learning.algorithms.numerics import learning_policy


class NativeMabTraffic:
    """持续业务发送的生命周期管理器，管理固定采样配额或动态反馈接收。"""
    def __init__(self, simulator):
        """绑定学习上下文，创建独立控制通道和停止事件；业务发送线程在首次 start 时才启动。"""
        from config.runtime import env_loader
        self.dynamic = env_loader.sec_path_mab_type == 2
        self.simulator = simulator
        self.info = simulator.client_detailed_info
        self.stop_event = threading.Event()
        self.pool = None
        self.future = None
        self.control = NetlinkClient()
        self.result = None
        self.closed = False
        self.prepared_info = None
        self.started = False
        self.dynamic_summary = None
        self.feedback_stream = None

    def prepare_feedback(self):
        """必须在首次采样前订阅；旧内核明确报错，不退回查询。"""
        if self.feedback_stream is not None:
            return
        from network.kernel.feedback_push import FeedbackPushStream
        status = self.status()
        if self.dynamic and status.get("mab_dynamic_continuous") != "1":
            raise RuntimeError("update and reload pvm: mab_dynamic_continuous=1 is required")
        if status.get("mab_feedback_push") != "6":
            raise RuntimeError("update and reload pvm: mab_feedback_push=6 is required")
        if (self.simulator.simulator_params.feedback_update_mode == "segment_level" and
                status.get("mab_segment_feedback") != "2"):
            raise RuntimeError("update and reload pvm: mab_segment_feedback=2 is required")
        if self.simulator.simulator_params.feedback_update_mode == "segment_level" and (
                self.simulator.sim_graph.candidate_flow is not None or self.simulator.sim_graph.padded_flow is not None):
            raise ValueError("segment_level requires an ordinary DAG")
        if self.simulator.simulator_params.sampling_mode != "independent" and (
                self.simulator.sim_graph.candidate_flow is not None or self.simulator.sim_graph.padded_flow is not None):
            raise ValueError("correlated sampling requires an ordinary DAG")
        self.feedback_stream = FeedbackPushStream(self.control, getattr(self.simulator, "run_id", None),
            segment_level=self.simulator.simulator_params.feedback_update_mode == "segment_level",
            full_correlated=self.simulator.simulator_params.sampling_mode == "full_correlated")
        self.simulator.batches.ready_order = True
        if self.simulator.results is not None:
            self.simulator.results.ready_order = True

    def receive_dynamic_feedback(self):
        """动态采样由内核关闭；用户态只消费推送，不查询或补充小批配额。"""
        from network.kernel.feedback_codec import FeedbackReader
        if self.simulator.expired():
            return None
        if getattr(self, "independent_sender", False):
            if not self.armed:
                raise RuntimeError("dynamic sender has not been armed")
        elif not self.started:
            if self.future is None:
                self.prepare()
            if getattr(self.info, "web_mab", False):
                self.simulator.sync_timestamp = time.time() * 1000
                self.simulator.sync_monotonic = time.monotonic()
            deadline = self.simulator.measurement_deadline()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self.prepared_info.duration_seconds = remaining
            self.prepared_info.mab_deadline = deadline
            self.started = True
            self.prepared_info.mab_start_event.set()
        if self.future.done():
            self.result = self.future.result()
            if not getattr(self, "independent_sender", False) and not self.simulator.expired():
                raise RuntimeError("MAB traffic ended before the learning experiment completed")
        stream = self.feedback_stream
        stream.receive()
        if stream.peek() is None:
            # 可读即唤醒；短超时用于停止检查及推送收讫确认，不查询内核状态。
            stream.wait(min(0.004, max(0, self.simulator.measurement_deadline() - time.monotonic())))
            stream.receive()
        feedback = stream.pop() if stream.peek() is not None else None
        if feedback is not None:
            FeedbackReader.check_epoch(feedback.epoch_id, self.simulator.epoch_base + self.simulator.latest_acks_epoch + 1)
        return feedback

    def prepare(self):
        """同步起点前建立映射、套接字和发送线程；业务发送由 start 放行。"""
        if self.future is not None:
            raise ValueError("continuous sender is already prepared")
        info = copy.copy(self.info)
        if info.processes != 1:
            raise ValueError("prepared MAB requires one sender")
        info.prepared_address = configure_client(info, dispatch.protocol(info.transport_protocol))
        self.prepare_feedback()
        info.stop_event = self.stop_event
        info.transmission_pattern = tm.TransmissionType.DURATION
        info.duration_seconds = self.simulator.simulator_params.experiment_time_elapsed_ms / 1000
        info.buffer_size = self.info.message_size
        info.persist_result = False
        info.mab_start_event = threading.Event()
        info.mab_ready_event = threading.Event()
        self.prepared_info = info
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.future = self.pool.submit(dispatch.start_client, info)
        deadline = time.monotonic() + info.timeout_seconds
        while not info.mab_ready_event.wait(0.01):
            if self.future.done():
                self.result = self.future.result()
                raise RuntimeError("MAB sender exited during preparation")
            if self.simulator.stop_event.is_set() or time.monotonic() >= deadline:
                self.stop_event.set()
                raise RuntimeError("MAB sender preparation cancelled or timed out")

    def dynamic_regret_accounting(self, collected_packets, unclassified_packets):
        """在业务队列排空后核对成功包、窗口归属和 regret 采集量，不把遗漏冒充窗口外。"""
        if self.dynamic_summary is None:
            raise RuntimeError("dynamic sender counters were not captured")
        counters = self.dynamic_summary
        total = counters["sampled"] + counters["unsampled"]
        reconciled = (counters["pending"] == 0 and counters["regret_unaccounted_packets"] == 0
                      and counters["unassigned"] <= counters["unsampled"]
                      and total == counters["regret_packets"] + counters["outside_window_packets"]
                      and collected_packets == counters["regret_packets"] and unclassified_packets == 0)
        if getattr(self, "independent_sender", False) or getattr(self, "auto_prepared", False):
            state = self.result or (self.future.state if self.future is not None else None) or {}
            reconciled = (reconciled and state.get("submitted") == total
                          and state.get("send_errors") == 0 and not state.get("failure"))
        return {"total_payload_packets": total, "regret_collected_packets": collected_packets,
                "regret_unclassified_packets": unclassified_packets, "counts_reconciled": reconciled}

    def write_dynamic_summary(self, output, completed, regret=None):
        """在 regret 收尾后写既有摘要，保留尾轮、换轮空隙和窗口外业务包的对账结果。"""
        if self.dynamic_summary is None:
            raise RuntimeError("dynamic sender counters were not captured")
        summary = dict(self.dynamic_summary, completed=completed,
                       accounting="successful_native_payload_submissions", transport_result=self.result)
        summary["total_payload_packets"] = summary["sampled"] + summary["unsampled"]
        summary["regret_population"] = "all_business_payloads" if regret is not None else "not_measured"
        if regret is not None:
            summary.update(self.dynamic_regret_accounting(regret.total_packets, regret.unclassified_packets))
            if not summary["counts_reconciled"]:
                summary["completed"] = False
                summary["error"] = "dynamic sender and regret counts do not reconcile"
        if getattr(self, "independent_sender", False) or getattr(self, "auto_prepared", False):
            from learning.pacing import pacing_summary, scheduled_packets, submit_gap_summary
            duration = self.simulator.simulator_params.experiment_time_elapsed_ms / 1000
            state = self.result or (self.future.state if self.future is not None else None) or {}
            submitted = state.get("submitted")
            summary.update(measurement_seconds=duration, interval_seconds=self.info.interval,
                           sending_mode="kernel_dynamic_learn_then_sample_v3" if getattr(self, "auto_prepared", False) else "async_dynamic_kernel_sampling_catchup_v2", transport="UDP",
                           send_errors=state.get("send_errors"), sender_error=state.get("failure"))
            summary.update(pacing_summary(duration, self.info.interval,
                scheduled_packets(duration, self.info.interval), submitted,
                regret.total_packets if regret is not None else None, state.get("late_max")))
            summary.update(submit_gap_summary(state))
            if submitted is not None:
                summary["unresolved_packets"] = submitted - summary["total_payload_packets"]
                summary["late_over_interval_packets"] = state["late_count"]
                summary["mean_lateness_seconds"] = state["late_sum"] / submitted if submitted else None
                for key in ("first_send", "last_send"):
                    summary[key + "_seconds"] = state[key] - self.simulator.sync_monotonic if state[key] is not None else None
        summary["learning_policy"] = learning_policy(len(self.simulator.sim_graph.available_paths), self.simulator)
        summary.update(getattr(self.simulator, "drain_summary", {}))
        if regret is not None and not summary["counts_reconciled"]:
            summary["termination_reason"] = "error"
        summary["unsampled_in_recorded_batches"] = sum(
            row.get("unsampled_packets", 0) or 0 for row in self.simulator.results.batches.values())
        summary["unsampled_not_in_recorded_batches"] = summary["unsampled"] - summary["unsampled_in_recorded_batches"]
        if summary["unsampled_not_in_recorded_batches"] < summary["unassigned"]:
            raise RuntimeError("dynamic batch counters exceed the run counters")
        if getattr(self, "auto_prepared", False):
            self._add_common_summary(summary)
        update_summary(output, "sender", summary)
        if completed and summary.get("counts_reconciled") is False:
            raise RuntimeError("dynamic sender and regret counts do not reconcile; see experiment_summary.json")

    def status(self):
        """查询并解析 native 内核状态，返回以字段名索引的字符串值字典。"""
        return dict(part.split("=", 1) for part in _command(self.control, "status").split())

    def check_batch_boundary(self, expected_epoch):
        """切换路径前校验内核轮次、封装错误和剩余采样配额，禁止跨越未完成批次。"""
        status = self.status()
        if "mab_epoch" not in status:
            raise RuntimeError("update the kernel module: MAB status requires mab_epoch")
        if int(status["mab_epoch"]) != expected_epoch:
            raise RuntimeError(f"MAB sending epoch mismatch: expected {expected_epoch}, got {status['mab_epoch']}")
        if int(status["last_error"]):
            raise RuntimeError(f"pv0 encapsulation failed: {status['last_error']}")
        if int(status["mab_remaining"]):
            raise RuntimeError("cannot change MAB path while the previous batch still has samples to send")

    def start(self, require_complete=False, expected_epoch=None):
        """首次启动持续业务流，随后逐批补充采样预算，并等待实际封装包耗尽配额或出现停止条件。

        参数：
            require_complete：固定批次要求完整采样时为 True；尾批未采满不会伪装为完整批次。
            expected_epoch：完整固定批次预期的内核轮次，用于防止并发换轮误配。
        返回：配额耗尽时为 True，明确停止时可为 False；非完整模式超时关批后可隐式返回 None。
        计数口径：配额按 pv0 实际封装的数据包计数，不按 Python send 调用次数计数。
        边界：采样完成允许推进发送批次，但旧批 ACK 反馈仍可能等待超时后才到达。

        内部协作：
            `network.native.control._command`
            `traffic.preparation.configure_client`
            `learning.traffic.NativeMabTraffic.status`
        """
        if self.simulator.expired():
            return False
        count = self.info.batch_size
        if type(count) is not int or not 1 <= count <= 60000:
            raise ValueError("MAB batch size must be 1..60000 actual data packets")
        if self.prepared_info is not None and not self.started:
            deadline = self.simulator.sync_monotonic + self.simulator.simulator_params.experiment_time_elapsed_ms / 1000
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.prepared_info.duration_seconds = remaining
            self.prepared_info.mab_deadline = deadline
            _command(self.control, f"mab-budget {count}")
            self.started = True
            self.prepared_info.mab_start_event.set()
        elif self.future is None:
            remaining = (self.simulator.sync_timestamp + self.simulator.simulator_params.experiment_time_elapsed_ms) / 1000 - time.time()
            if not 0 < remaining <= 120:
                raise ValueError("MAB native experiment must have 0..120 seconds remaining after synchronization")
            info = copy.copy(self.info)
            info.prepared_address = configure_client(info, dispatch.protocol(info.transport_protocol))
            self.prepare_feedback()
            if getattr(info, "web_mab", False):
                # 页面任务的测量时长从接入准备完成开始，不把控制面等待算作发送时间。
                self.simulator.sync_timestamp = time.time() * 1000
            remaining = (self.simulator.sync_timestamp + self.simulator.simulator_params.experiment_time_elapsed_ms) / 1000 - time.time()
            if remaining <= 0:
                raise RuntimeError("MAB experiment deadline expired while preparing pv0; increase duration")
            info.stop_event = self.stop_event
            info.transmission_pattern = tm.TransmissionType.DURATION
            info.duration_seconds = remaining
            info.buffer_size = self.info.message_size
            self.pool = ThreadPoolExecutor(max_workers=1)
            _command(self.control, f"mab-budget {count}")
            self.future = self.pool.submit(dispatch.start_client, info)
        else:
            if self.future.done():
                self.result = self.future.result()
                if self.simulator.expired():
                    return False
                raise RuntimeError("MAB traffic ended before the learning experiment completed")
            _command(self.control, f"mab-budget {count}")
        # 无业务进展也必须结束等待；实际采样不足时明确失败，不能伪造完整批次。
        deadline = time.monotonic() + min(self.info.timeout_seconds, 5)
        while time.monotonic() < deadline:
            if self.feedback_stream is not None:
                self.feedback_stream.receive()
            if not require_complete and self.simulator.expired():
                return False
            status = self.status()
            if require_complete:
                if int(status.get("mab_epoch", -1)) != expected_epoch:
                    raise RuntimeError("MAB epoch changed while sending a fixed batch")
                if int(status["last_error"]):
                    raise RuntimeError(f"pv0 encapsulation failed: {status['last_error']}")
            if int(status["mab_remaining"]) == 0:
                if int(status["last_error"]):
                    raise RuntimeError(f"pv0 encapsulation failed: {status['last_error']}")
                return True
            if require_complete and self.simulator.expired():
                # 尾批未发满时只停止采样，不缩小 batch_size 后用于学习。
                _command(self.control, "mab-budget 0")
                return False
            if self.future.done():
                self.result = self.future.result()
                if require_complete and self.simulator.expired():
                    _command(self.control, "mab-budget 0")
                    return False
                break
            self.simulator.stop_event.wait(0.01)
        _command(self.control, "mab-budget 0")
        if require_complete:
            raise RuntimeError("fixed MAB batch did not finish its sampling quota before the send deadline")
        # 仅关闭已有实际样本的轮次；学习代码会跳过未观测到的链路。
        _command(self.control, "mab-close")

    def close(self):
        """幂等停止采样和业务线程，回收控制通道；保留原异常并报告清理失败。

        内部协作：
            `network.native.control._command`
        """
        if self.closed:
            return self.result
        self.closed = True
        original_error = sys.exc_info()[1]
        # 独立发送进程在截止时自行停止提交；正常收尾不能用取消信号中断其队列排空。
        normal_drain = (getattr(self, "independent_sender", False) and self.armed and
                        time.monotonic() >= self.simulator.measurement_deadline() and
                        not self.simulator.stop_event.is_set() and original_error is None)
        if not normal_drain:
            self.stop_event.set()
        errors = []
        if self.future is not None:
            if not self.dynamic:
                try:
                    _command(self.control, "mab-budget 0")
                except Exception as exc:
                    errors.append(exc)
            try:
                timeout = (max(0, self.simulator.drain_deadline() - time.monotonic())
                           if getattr(self, "independent_sender", False) and self.armed else self.info.timeout_seconds * 2 + 5)
                self.result = self.future.result(timeout=timeout)
            except Exception as exc:
                errors.append(exc)
        try:
            if self.pool is not None:
                self.pool.shutdown(wait=True)
        except Exception as exc:
            errors.append(exc)
        try:
            if getattr(self.simulator, "prepared_dynamic_batch", False) or getattr(self.simulator, "dynamic_sender_prepared", False):
                deadline = (self.simulator.drain_deadline() if hasattr(self.simulator, "sync_monotonic")
                            else time.monotonic() + self.simulator.simulator_params.drain_seconds)
                while True:
                    counters = {key: int(value) for key, value in
                        (part.split("=", 1) for part in _command(self.control, "mab-dynamic-status").split())}
                    required = {"sampled", "unsampled", "unassigned", "pending", "regret_packets",
                                "outside_window_packets", "regret_unaccounted_packets"}
                    if (counters.get("schema") != 2 or not required <= counters.keys()
                            or any(counters[key] < 0 for key in required)):
                        raise RuntimeError("invalid dynamic sender counters")
                    if not counters["pending"]:
                        self.dynamic_summary = counters
                        if getattr(self, "independent_sender", False):
                            native = self.status()
                            if int(native["last_error"]):
                                raise RuntimeError(f"pv0 encapsulation failed: {native['last_error']}")
                        break
                    if time.monotonic() >= deadline:
                        raise RuntimeError("dynamic sender queue did not drain before accounting")
                    time.sleep(0.01)
        except Exception as exc:
            errors.append(exc)
        if self.feedback_stream is not None:
            try:
                if original_error is None and not errors and not self.simulator.stop_event.is_set():
                    # 发包已停止，先排空 native TX 再封口，不能将队列中的样本漏到尾批之外。
                    deadline = self.simulator.drain_deadline()
                    while True:
                        self.feedback_stream.receive()
                        counters = dict(part.split("=", 1) for part in
                                        _command(self.control, "mab-dynamic-status").split())
                        if not int(counters["pending"]):
                            break
                        if time.monotonic() >= deadline:
                            raise RuntimeError("sender queue did not drain before feedback finish")
                        self.feedback_stream.wait(min(0.004, max(0, deadline - time.monotonic())))
                    from learning.drain import drain_push_feedback
                    drain_push_feedback(self.simulator, self.feedback_stream)
            except Exception as exc:
                errors.append(exc)
            finally:
                try:
                    self.feedback_stream.close()
                except Exception as exc:
                    errors.append(exc)
        try:
            self.control.close()
        except Exception as exc:
            errors.append(exc)
        if errors:
            if original_error is None:
                raise RuntimeError(f"MAB traffic cleanup failed: {errors[0]}") from errors[0]
            logging.getLogger(__name__).error("MAB cleanup failed while preserving original error %s: %s",
                                              original_error, errors)
        return self.result
