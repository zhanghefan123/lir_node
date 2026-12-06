"""公共 UDP 发送和内核批次执行器；策略只决定何时开启下一批及如何学习。"""
from learning.results.summary import read_summary, update_summary

import logging
import json
import multiprocessing
import socket
import sys
import time
from contextlib import ExitStack

from learning.traffic import NativeMabTraffic
from learning.algorithms.numerics import learning_policy
from learning.pacing import pacing_summary, scheduled_packets, submit_gap_summary
from learning.auto_batch import kernel_snapshot, publish_policy, read_batches
from network.native.control import _command, mab_ack_diagnostics, worker_diagnostics
from traffic.preparation import configure_client
from traffic.transports.socket_scope import open_socket


class KernelBatchTraffic(NativeMabTraffic):
    """发包进程不执行学习；背压由公共 pv0 队列处理，收尾核对本地队列。"""
    def __init__(self, simulator):
        super().__init__(simulator)
        self.stack = ExitStack()
        self.connection = None
        self.prepared_epoch = None
        self.auto_prepared = False
        self.ready_order = True
        simulator.batches.ready_order = True
        self.submitted = self.send_errors = 0
        self.first_send = self.last_send = None
        self.late_count = 0
        self.late_sum = self.late_max = 0.0
        self.final_status = self.ack_diagnostics = None
        self.batch_count = self.complete_batches = self.completed_events = 0
        self.failure = None
        self.process_context = multiprocessing.get_context("spawn")
        self.stop_event = self.process_context.Event()
        self.commands = self.child_commands = self.worker = None
        self.finished = self.sender_finished = self.armed = False
        self.snapshots = {}
        self.native_status = None
        self.native_status_at = None
        self.failure_diagnostics = None
        self.diagnostics_error = None
        self.worker_diagnostics = None
        self.next_ledger_query = 0.0
        self.ledger_queries = 0
        self.feedback_stream = None

    def prepare(self, epoch):
        """共同起点之前预装路线、初始分布及有界账本，不发送预热包。"""
        if self.connection is not None:
            raise RuntimeError("kernel batch sender has already been prepared")
        sm = self.simulator
        status = self.status()
        if status.get("mab_auto_batch") != "1":
            raise RuntimeError("update and reload pvm: mab_auto_batch=1 is required")
        if status.get("mab_tx_diagnostics") != "1":
            raise RuntimeError("update and reload pvm: mab_tx_diagnostics=1 is required")
        if status.get("mab_auto_policy_binary") != "1":
            raise RuntimeError("update and reload pvm: mab_auto_policy_binary=1 is required")
        if status.get("mab_unified_batches") != "1":
            raise RuntimeError("update and reload pvm: mab_unified_batches=1 is required")
        if not self.dynamic:
            _command(self.control, "mab-sampling-only")
        try:
            self.address = configure_client(self.info, "UDP")
            self.connection = self.stack.enter_context(open_socket(self.info, socket.SOCK_DGRAM))
            self.connection.setblocking(False)
            self.prepared_epoch = epoch
            if not self.dynamic:
                self.check_batch_boundary(epoch)
            from learning.sender_bridge import encode_routes, model_snapshot
            from learning.continuous_sender import run_continuous_sender
            from config.runtime import env_loader
            if status.get("native_queue_backpressure") != "1":
                raise RuntimeError("update and reload pvm: native_queue_backpressure=1 is required")
            self.path_bandit = env_loader.sec_path_mab_type == 3
            self.batch_size, routes = encode_routes(sm, self.path_bandit, self.dynamic)
            planned = scheduled_packets(sm.simulator_params.experiment_time_elapsed_ms / 1000, self.info.interval)
            if planned is not None and planned < 1:
                raise ValueError("unified online sender requires a positive duration")
            required_epochs = (65535 - epoch if planned is None else
                               min(planned, 65535 - epoch) if self.dynamic else
                               (planned + self.batch_size - 1) // self.batch_size)
            if epoch + required_epochs - 1 > 65534:
                raise ValueError("single-run epoch budget exceeds 65534")
            from learning.results.recorder import validate_memory_budget
            validate_memory_budget(sm, required_epochs if planned is not None else None, self.path_bandit)
            if self.dynamic or planned is None:
                required_epochs = min(required_epochs, sm.result_record_limit)
            _command(self.control, f"mab-auto-init {len(routes)} {self.batch_size} {required_epochs} {epoch}")
            self.auto_prepared = True
            mode = sm.simulator_params.sampling_mode
            if mode != "independent":
                capability = "mab_dynamic_full_correlated" if self.dynamic else "mab_full_correlated"
                if status.get(capability) != "1":
                    raise RuntimeError(f"update and reload pvm: {capability}=1 is required")
                command = "mab-auto-full-correlated"
                # 动态模式的 0 表示统一按 ACK 阈值封口，不预设共享样本配额。
                quota = 0 if self.dynamic else sm.simulator_params.full_correlated_samples_per_batch
                _command(self.control, f"{command} {quota}")
            for index, route in enumerate(routes):
                _command(self.control, f"mab-auto-route {index} {route.hex()}")
            self.publish_snapshot(model_snapshot(sm, self.path_bandit, 0, 0))
            self.prepare_feedback()
            _command(self.control, "mab-auto-start")
            config = dict(interval=self.info.interval, message_size=self.info.message_size,
                          address=self.address, port=self.info.destination_port)
            self.commands, self.child_commands = self.process_context.Pipe()
            self.worker = self.process_context.Process(target=run_continuous_sender,
                args=(config, self.connection, self.child_commands, self.stop_event),
                name="mab-paced-sender", daemon=True)
            self.worker.start()
            self.child_commands.close()
            deadline = time.monotonic() + 30
            while not self.commands.poll(0.05):
                if self.stop_event.is_set() or not self.worker.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("sender process did not become ready")
            message = self.commands.recv()
            if message.get("kind") != "ready":
                raise RuntimeError(f"sender preparation failed: {message}")
            self.stack.close()
        except Exception:
            self.close()
            raise

    def publish_snapshot(self, snapshot):
        encoded = kernel_snapshot(snapshot)
        # 先保存不可变历史再提交，确保内核实际使用的每个版本都可追溯。
        self.snapshots[snapshot["state_id"]] = snapshot
        at = publish_policy(self.control, encoded)
        return at

    def arm(self):
        if self.armed or self.worker is None:
            raise RuntimeError("sender is not ready to arm")
        sm = self.simulator
        self.commands.send(dict(kind="start", start=sm.sync_monotonic,
                                deadline=sm.measurement_deadline(), drain_deadline=sm.drain_deadline(),
                                duration=sm.simulator_params.experiment_time_elapsed_ms / 1000))
        self.armed = True

    def start(self, require_complete=False, expected_epoch=None):
        raise RuntimeError("kernel batch sender must use run()")

    def run(self):
        from learning.sender_bridge import run_learning
        if not self.armed:
            raise RuntimeError("sender has not been armed")
        try:
            run_learning(self)
        except Exception as exc:
            from learning.sender_bridge import sender_diagnostics
            self.failure_diagnostics = sender_diagnostics(self)
            self.failure = self.failure or str(exc)
            self.stop_event.set()
            raise

    def diagnostic_error(self, message):
        from learning.sender_bridge import sender_diagnostics
        return message + ": " + json.dumps(sender_diagnostics(self), separators=(",", ":"))

    def read_native_events(self):
        """独立保存观测时刻，错误和清理路径也能保留最后一份诊断。"""
        native, records = read_batches(self.control, self.completed_events)
        self.native_status = native
        self.native_status_at = time.monotonic()
        self.batch_count = native["batches"]
        self.ledger_queries += 1
        return records

    def receive_events(self):
        """分页读取内核批次事实，不根据用户态发送计数推测路径。"""
        from learning.sender_bridge import apply_batch_record
        if not self.sender_finished and not self.simulator.expired() and time.monotonic() < self.next_ledger_query:
            return
        for _ in range(4):
            records = self.read_native_events()
            if self.native_status["local_drops"]:
                raise RuntimeError(self.diagnostic_error("automatic sender local TX drop"))
            if self.native_status["error"] or self.native_status["rejected"]:
                raise RuntimeError(self.diagnostic_error("automatic kernel sender failed"))
            for record in records:
                apply_batch_record(self, record)
            if len(records) < 8:
                break
        self.next_ledger_query = time.monotonic() + min(0.01, max(0.002, self.batch_size * self.info.interval))

    def receive_sender_state(self):
        """仅接收子进程最终计数；异常清理时也调用，不依赖内核停止成功。"""
        if not self.sender_finished and self.commands is not None and self.commands.poll():
            try:
                message = self.commands.recv()
            except EOFError:
                raise RuntimeError("sender closed without final counters")
            if message.get("kind") != "finished":
                raise RuntimeError("unexpected sender control message")
            previous_failure = self.failure
            for name, value in message["state"].items():
                setattr(self, name, value)
            self.failure = previous_failure or self.failure
            self.sender_finished = True

    def receive_state(self):
        """发送进程结束后只做一次整场排空确认，随后封口尾批。"""
        if self.finished:
            return
        self.receive_sender_state()
        if self.failure:
            raise RuntimeError(self.failure)
        if self.sender_finished and self.native_status is not None:
            native = self.native_status
            processed = native["sampled"] + native.get("unsampled", 0) + native["cutoff"] + native["rejected"]
            if processed > self.submitted:
                raise RuntimeError("kernel processed more packets than the sender submitted")
            if processed == self.submitted and native["pending"] == 0:
                _command(self.control, "mab-auto-stop")
                self.final_status = self.status()
                self.finished = True

    def capture_dynamic_summary(self):
        if self.dynamic:
            self.dynamic_summary = {key: int(value) for key, value in
                (part.split("=", 1) for part in _command(self.control, "mab-dynamic-status").split())}
            self.result = dict(transport="UDP", submitted=self.submitted, send_errors=self.send_errors,
                               sent_datagrams=self.submitted, sent_payload_bytes=self.submitted * self.info.message_size,
                               failure=self.failure, late_max=self.late_max, late_count=self.late_count,
                               late_sum=self.late_sum, first_send=self.first_send, last_send=self.last_send,
                               **{key: value for key, value in vars(self).items() if key.startswith("submit_gap_")})

    def close(self):
        """先停止发送进程，再释放控制和套接字资源。"""
        if self.closed:
            return self.result
        self.closed = True
        original_error = sys.exc_info()[1]
        cleanup_error = None
        self.stop_event.set()
        try:
            self.stack.close()
            if self.worker is not None and self.worker.pid is not None:
                self.worker.join(timeout=1)
                if self.worker.is_alive():
                    self.worker.terminate()
                    self.worker.join(timeout=1)
                    if self.worker.is_alive():
                        self.worker.kill()
                        self.worker.join(timeout=1)
                    raise RuntimeError("sender did not stop cleanly and was terminated")
                if self.worker.exitcode != 0:
                    raise RuntimeError(f"sender exited with code {self.worker.exitcode}")
            self.receive_sender_state()
            if self.auto_prepared and not self.finished:
                _command(self.control, "mab-auto-stop")
            if self.final_status is None:
                self.final_status = self.status()
            self.capture_dynamic_summary()
        except Exception as exc:
            self.failure = self.failure or str(exc)
            cleanup_error = exc
        finally:
            # 即使 stop 遇到 EBUSY，也保留队列、计数和已退出子进程的最终状态。
            diagnostic_errors = []
            try:
                self.receive_sender_state()
            except Exception as exc:
                diagnostic_errors.append("sender: " + str(exc))
            try:
                if self.auto_prepared:
                    self.read_native_events()
            except Exception as exc:
                diagnostic_errors.append("batch_status: " + str(exc))
            try:
                self.final_status = self.status()
                self.capture_dynamic_summary()
            except Exception as exc:
                diagnostic_errors.append("native_status: " + str(exc))
            if diagnostic_errors:
                self.diagnostics_error = "; ".join(diagnostic_errors)
                logging.getLogger(__name__).error("sender final diagnostics failed: %s", self.diagnostics_error)
            self.ack_diagnostics = mab_ack_diagnostics(self.control)
            # 子进程已停止后只取一次；摘要仍留在内存，统一导出时才写文件。
            self.worker_diagnostics = worker_diagnostics(self.control)
            if self.feedback_stream is not None:
                try:
                    self.feedback_stream.close()
                except Exception as exc:
                    self.failure = self.failure or str(exc)
                    cleanup_error = cleanup_error or exc
            if self.commands is not None:
                self.commands.close()
            if self.child_commands is not None:
                self.child_commands.close()
            self.control.close()
        if cleanup_error is not None:
            if original_error is None:
                raise cleanup_error
            logging.getLogger(__name__).error("sender cleanup failed: %s", cleanup_error)
        return self.result

    def _add_common_summary(self, data):
        """三种在线策略共用反馈、账本和发送诊断，策略特有计数另行保存。"""
        data["feedback_order"] = "ready_deadline_push_v2"
        if self.feedback_stream is not None:
            data["feedback_push"] = dict(self.feedback_stream.counters,
                final_sequence=self.feedback_stream.sequence,
                confirmed_sequence=self.feedback_stream.confirmed,
                stream_complete=self.feedback_stream.ended,
                queued_records=self.feedback_stream.records,
                kernel=getattr(self.feedback_stream, "kernel_summary", None))
        data["batch_packet_scope"] = ("business_packets_include_sampled_and_unsampled; ACK_requests_are_separate"
            if self.simulator.simulator_params.sampling_mode != "independent" else
            "kernel_admitted_samples; deadline_discards_are_run_level")
        data["batch_ledger_queries"] = self.ledger_queries
        for key in ("send_backpressure", "native_tx_baseline", "native_tx_snapshot", "native_tx_progress", "qdisc_baseline", "qdisc_final", "sender_queue_drained", "queue_drain_seconds", "queue_error"):
            data[key] = getattr(self, key, None)
        data.update(submit_gap_summary(vars(self)))
        data.update(getattr(self.simulator, "drain_summary", {}))
        data["sender_queue_drained"] = getattr(self, "sender_queue_drained", False)
        from learning.sender_bridge import sender_diagnostics
        data["drain_diagnostics"] = sender_diagnostics(self)
        data["failure_diagnostics"] = self.failure_diagnostics
        data["diagnostics_error"] = self.diagnostics_error
        # 设备级异常计数只作失败证据，不冒充本应用成功包或抵消未解释的差额。
        data["local_tx_drops"] = self.native_status["local_drops"] if self.native_status is not None else None
        data["batches"] = self.batch_count
        data["complete_batches"] = self.complete_batches
        data["batch_sample_packets"] = sum(
            row.get("sample_packets", 0) for row in self.simulator.results.batches.values())
        data["ack_diagnostics"] = self.ack_diagnostics
        data["worker_diagnostics"] = self.worker_diagnostics
        if self.dynamic:
            data["batch_control"] = "learn_publish_then_authorize_next"
            data["batch_packet_scope"] = "kernel_admitted_samples; unsampled_are_separate"
            if self.simulator.simulator_params.sampling_mode == "full_correlated":
                data["sampling_control"] = "all_target_ack_threshold_or_sample_cap_or_timeout"
                data["batch_ack_requests"] = sum(
                    row.get("ack_requests", 0) for row in self.simulator.results.batches.values())
            data["counts_reconciled"] = (
                data.get("counts_reconciled", True) and data.get("unresolved_packets") == 0
                and data["local_tx_drops"] == 0 and self.diagnostics_error is None
                and self.send_errors == 0 and not self.failure
                and data["batch_sample_packets"] == data["sampled"])
            if not data["counts_reconciled"]:
                data.update(completed=False, termination_reason="error",
                            error=data.get("error") or "dynamic sender packet counts do not reconcile")

    def write_summary(self, output, completed):
        """记录目标、应用提交和内核处理三个口径；未计入窗口的边界包单独呈现。"""
        if self.simulator.learning_timing is not None:
            update_summary(output, "learning_timing", self.simulator.learning_timing.summary())
        if self.dynamic:
            collector = getattr(self.simulator, "result_collector", None)
            self.write_dynamic_summary(output, completed, collector)
            return
        duration = self.simulator.simulator_params.experiment_time_elapsed_ms / 1000
        interval = self.info.interval
        native = self.final_status or {}
        sampled = int(native.get("mab_packets", 0))
        correlated = self.simulator.simulator_params.sampling_mode != "independent"
        unsampled = int(native.get("mab_unsampled_packets", 0)) if correlated else 0
        business = sampled + unsampled
        cutoff = int(native.get("mab_cutoff_packets", 0))
        rejected = int(native.get("mab_rejected_packets", 0))
        regret = read_summary(output).get("regret", {})
        counted = regret.get("cumulative_packets")
        target = scheduled_packets(duration, interval)
        data = dict(schema_version=1, sending_mode="kernel_auto_batches_catchup_v2", transport="UDP",
                    measurement_seconds=duration, interval_seconds=interval,
                    start_realtime_ms=self.simulator.sync_timestamp, payload_bytes=self.info.message_size,
                    achieved_sample_pps=sampled / duration,
                    target_packets=target, submitted_packets=self.submitted, send_errors=self.send_errors,
                    native_sample_packets=sampled, native_unsampled_packets=unsampled, native_business_packets=business, regret_packets=counted,
                    deadline_discarded_packets=cutoff, rejected_packets=rejected,
                    unresolved_packets=(self.submitted - business - cutoff - rejected
                                        if self.sender_finished and self.final_status is not None else None),
                    window_boundary_packets=business - counted if counted is not None else None,
                    target_shortfall=max(0, target - self.submitted) if target is not None else None,
                    batches=self.batch_count, complete_batches=self.complete_batches,
                    late_over_interval_packets=self.late_count, max_lateness_seconds=self.late_max,
                    mean_lateness_seconds=self.late_sum / self.submitted if self.submitted else None,
                    first_send_seconds=self.first_send - self.simulator.sync_monotonic if self.first_send is not None else None,
                    last_send_seconds=self.last_send - self.simulator.sync_monotonic if self.last_send is not None else None,
                    completed=completed, error=self.failure)
        data.update(pacing_summary(duration, interval, target, self.submitted, counted, self.late_max))
        data["batch_control"] = "kernel_latest_committed_policy"
        data["regret_population"] = "all_business_payloads" if counted is not None else "not_measured"
        self._add_common_summary(data)
        data["learning_policy"] = learning_policy(len(self.simulator.sim_graph.available_paths), self.simulator)
        data["counts_reconciled"] = (data["unresolved_packets"] == 0 and data["local_tx_drops"] == 0
                                     and self.diagnostics_error is None
                                     and rejected == 0 and self.send_errors == 0
                                     and data["batch_sample_packets"] == sampled
                                     and (not correlated or sum(row.get("unsampled_packets", 0) for row in self.simulator.results.batches.values()) == unsampled)
                                     and (getattr(self.simulator, "result_collector", None) is None
                                          or counted is not None and 0 <= counted <= business))
        if completed and not data["counts_reconciled"]:
            data["completed"] = False
            data["termination_reason"] = "error"
            data["error"] = data["error"] or "strict sender packet counts do not reconcile"
        update_summary(output, "sender", data)
        if completed and not data["counts_reconciled"]:
            raise RuntimeError("strict sender packet counts do not reconcile; see experiment_summary.json")
