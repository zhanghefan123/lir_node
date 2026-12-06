"""按故障版本保存路径排名，并将内核路径计数折算为排名后悔值。

调用关系：
    experiment 启动采集；在线实验预存 timeline 的全部排名，由内核时间推进版本；
    独立手动调用仍通过 publish_version 发布版本；运行期间只在内存保存排名，finish 停止内核计数后统一读取、核对和写文件。
"""
import csv
from pathlib import Path
import struct
import threading
import time

from common import types as tm
from network.kernel.netlink import NetlinkClient
from learning.algorithms.numerics import learning_policy
from learning.pacing import scheduled_packets
from config import runtime as env
from network.native.control import _command
from learning.results.summary import LAYOUT, update_summary, write_json

HEADER = struct.Struct("<IIII6QII")
RECORD = struct.Struct("<8Q4I")
MAGIC = 0x3152474D
COUNT_PATH, COUNT_PACKET, COUNT_VERSION, COUNT_SEGMENT_END = range(4)
WINDOW_END = 1
EXPORT_SECONDS = 120
MEMORY_LIMIT = 128 * 1024 * 1024
MANUAL_VERSION_CAPACITY = 1024


def validate_regret_options(window_ms, packet_trace):
    """校验统计窗口毫秒数与逐包明细开关。"""
    if type(window_ms) is not int or not 10 <= window_ms <= 10000:
        raise ValueError("regret_window_ms must be an integer in 10..10000")
    if type(packet_trace) is not bool:
        raise ValueError("regret_packet_trace must be boolean")


class RegretCollector:
    """按故障排名版本解读内核计数并汇总统计窗口的实验结束后导出器。"""
    def __init__(self, simulator, output_dir):
        """保存同步时间和统计配置，初始化版本快照、流游标、窗口累计量及导出状态。

        内部协作：
            `learning.results.regret.validate_regret_options`
        """
        self.simulator = simulator
        self.dynamic = env.env_loader.sec_path_mab_type == tm.SecPathMabType.SEC_PATH_MAB_STRATEGY_DYNAMIC_BATCH
        self.params = simulator.simulator_params
        validate_regret_options(self.params.regret_window_ms, self.params.regret_packet_trace)
        self.start_realtime_us = int(round(simulator.sync_timestamp * 1000))
        self.output = Path(output_dir)
        self.schedule = {"schema_version": 1, "paths": {}, "snapshots": [], "events": []}
        self.control = None
        # 图更新先持有 regret_oracle_lock，再进入此锁；结束导出使用相同锁顺序。
        self.lock = threading.RLock()
        self.storage = {}
        self.export_seconds = 0.0
        self.files = []
        self.cursors = [0, 0]
        self.missing_packet_records = 0
        self.errors = []
        self.versions = {}
        self.version = 0  # 已激活的故障排名版本；故障变化可在一个统计窗口内多次推进此编号。
        self.total_packets = self.unclassified_packets = 0
        self.known_regret = self.accounted_packets = 0
        self.prefix_complete = True
        self.segment = None  # 同一窗口内保持同一故障版本的计数分段。
        self.window = None  # 按 regret_window_ms 划分的时间窗口，可汇总多个版本分段。
        self.last_window = 0
        self.detail_regret = 0
        self.detail_packet_index = 0
        self.started = self.completed = self.sealed = False
        self.accept_versions = True
        self.fault_plan = getattr(simulator, "fault_plan", None)
        self.fault_offsets = [row["offset_ms"] * 1000 for row in self.fault_plan["snapshots"]] if self.fault_plan else []

    def _csv(self, name, columns):
        """在结果目录创建 CSV，写入表头并登记待关闭文件。"""
        from learning.results.summary import require_export
        require_export(self.output)
        stream = (self.output / name).open("w", newline="", encoding="utf-8")
        self.files.append(stream)
        writer = csv.writer(stream)
        writer.writerow(columns)
        return writer

    def _command(self, value, allow_inactive=False):
        """发送 regret 统计控制命令，检查成功响应或调用方允许的非活动状态。"""
        result = self.control.send_netlink_data_and_retrieve_string(value, tm.NetlinkMessageType.CMD_MAB_REGRET_STATS)
        if allow_inactive and result == "INACTIVE":
            return False
        if result != "OK":
            raise RuntimeError(f"regret command failed: {result}")
        return True

    def _journal(self, value):
        """将计划快照与实际生效事件保存在内存，结束时统一写 JSON。"""
        value = dict(value)
        if value.get("state") == "prepared":
            self.schedule["paths"].update(value.pop("paths", {}))
            self.schedule["snapshots"].append(value)
        else:
            self.schedule["events"].append(value)

    def _prepare_version(self):
        """校验路径排名并在内存保存故障与排名快照，返回尚待内核激活的新版本号。

        内部协作：
            `learning.results.regret.RegretCollector._journal`
        """
        version = self.version + 1
        paths = self.simulator.sim_graph.available_paths
        ranks = {path.path_id: path.regret_value for path in paths}
        if (set(ranks) != set(range(1, len(paths) + 1)) or
                any(type(rank) is not int or rank < 0 for rank in ranks.values()) or
                ranks.get(self.simulator.packet_best_path_id) != 0):
            raise ValueError("invalid regret path IDs or ranks")
        snapshot = {"state": "prepared", "version": version,
                    "best_path_id": self.simulator.packet_best_path_id,
                    "ranks": ranks,
                    "scores": {path.path_id: path.score for path in paths},
                    "faults": [{"edge_id": edge.description, "drop_ppm": edge.drop_ppm,
                                "corrupt_ratio_start": edge.corrupt_ratio_start,
                                "corrupt_ratio_end": edge.corrupt_ratio_end}
                               for edge in self.simulator.sim_graph.edge_mapping.values()]}
        if version == 1:
            # 路径定义在一次实验内不变，只存一次；各版本保留评分和故障快照。
            snapshot["paths"] = {path.path_id: [edge.description for edge in path.edges] for path in paths}
        self._journal(snapshot)
        self.versions[version] = {"ranks": ranks, "best_path_id": snapshot["best_path_id"]}
        return version

    def publish_version(self):
        """在调用方持有图锁的前提下发布新排名快照，再通知内核切换统计版本。

        前置条件：调用方持有 simulator.regret_oracle_lock，且已同步故障真值与路径排名。
        顺序：在内存保存 prepared 快照 → 通知内核切换版本 → 写入 activated 记录。
        版本用途：version 标识一套故障真值及路径排名，不表示学习概率更新。
        """
        # 调用者持有图锁，故障状态、路径评分和快照属于同一次更新。
        with self.lock:
            if self.fault_plan is not None:
                raise RuntimeError("preloaded fault timeline forbids manual oracle version updates")
            if not self.accept_versions:
                return
            try:
                version = self._prepare_version()
                if not self._command(f"version-v3 {version}", allow_inactive=True):
                    self.accept_versions = False
                    self._journal({"state": "inactive", "version": version})
                    return
                self.version = version
                self._journal({"state": "activated", "version": version})
            except Exception as error:
                self._fail(error)
                raise

    def _open_files(self):
        """只在计数封存后创建导出文件。"""
        self.output.mkdir(parents=True, exist_ok=True)
        self.windows = self._csv("window_average_regret.csv", [
            "start_seconds", "end_seconds", "packet_count", "regret_sum", "mean_regret",
            "cumulative_packets", "cumulative_regret", "oracle_version_at_end", "sequence"])
        self.counts = self._csv("window_path_counts.csv", [
            "window_id", "segment_id", "start_seconds", "end_seconds",
            "oracle_version", "path_id", "packet_count", "path_rank", "regret_sum"])
        self.packets = None
        if self.params.regret_packet_trace:
            self.packets = self._csv("packet_regret.csv", [
                "time_seconds", "path_id", "best_path_id", "regret", "packet_index", "cumulative_regret", "oracle_version", "sequence"])
        else:
            (self.output / "packet_regret.csv").unlink(missing_ok=True)

    def start(self):
        """准备内存排名和控制通道，预分配内核整场存储并激活初始版本。

        内部协作：
            `network.kernel.netlink.NetlinkClient`
            `learning.results.regret.RegretCollector._prepare_version`
        """
        try:
            self.control = NetlinkClient()
            capability = self.control.send_netlink_data_and_retrieve_string("version", tm.NetlinkMessageType.CMD_MAB_REGRET_STATS)
            if capability != "mab-counts-v3":
                raise RuntimeError("regret statistics requires mab-counts-v3; update kernel and lir_node together")
            if self.dynamic:
                native = dict(part.split("=", 1) for part in _command(self.control, "status").split())
                if native.get("mab_dynamic_regret_all") != "1":
                    raise RuntimeError("dynamic regret requires mab_dynamic_regret_all=1; update kernel and lir_node together")
            if self.fault_plan is not None:
                snapshots = self.simulator.fault_oracle_snapshots
                if not snapshots or self.fault_plan["duration_ms"] != self.params.experiment_time_elapsed_ms:
                    raise ValueError("fault oracle is missing or has a different duration")
                # 全部排名预存内存；运行期间不序列化、不写入文件。
                for snapshot in snapshots:
                    record = dict(snapshot)
                    self.schedule["paths"].update(record.pop("paths", {}))
                    self.schedule["snapshots"].append(record)
                    self.versions[snapshot["version"]] = {"ranks": snapshot["ranks"], "best_path_id": snapshot["best_path_id"]}
                version, start_command = 1, "start-plan-v3"
            else:
                version, start_command = self._prepare_version(), "start-v3"
            version_capacity = len(self.fault_offsets) if self.fault_plan else MANUAL_VERSION_CAPACITY
            packet_capacity = 0
            if self.params.regret_packet_trace:
                packet_capacity = scheduled_packets(self.params.experiment_time_elapsed_ms / 1000,
                                                     self.simulator.client_detailed_info.interval)
                if packet_capacity is None:
                    raise ValueError("post-run packet trace requires a finite sending interval")
            windows = (self.params.experiment_time_elapsed_ms + self.params.regret_window_ms - 1) // self.params.regret_window_ms
            count_capacity = (windows + version_capacity) * (len(self.simulator.sim_graph.available_paths) + 1) + version_capacity
            # 内核还会计入辅助数组和结构体，再独立验证 128 MiB 上限。
            if (count_capacity + packet_capacity) * RECORD.size > MEMORY_LIMIT:
                raise ValueError("regret storage exceeds 128 MiB; increase window_ms or disable packet_trace")
            self._command(f"{start_command} {self.start_realtime_us} {self.params.experiment_time_elapsed_ms} "
                          f"{self.params.regret_window_ms} {int(self.params.regret_packet_trace)} {version} "
                          f"{packet_capacity} {version_capacity}")
            self.started = True
            self.version = version
            if self.fault_plan is not None:
                self._journal({"state": "scheduled", "plan_hash": self.fault_plan["hash"],
                               "clock_id": self.simulator.fault_clock_id,
                               "start_monotonic_us": self.simulator.fault_start_us,
                               "snapshots": len(self.fault_offsets)})
            else:
                self._journal({"state": "activated", "version": version})
        except Exception as error:
            self._fail(error)
            if self.started:
                try:
                    self._command("stop-v3")
                except Exception as stop_error:
                    self._remember_error(stop_error)
            self._close_files()
            raise

    def _cumulative_regret(self):
        """累计前缀完整时返回已知后悔值；发生无法补齐的记录缺口时返回 None。"""
        return self.known_regret if self.prefix_complete else None

    def _consume_segment(self, row):
        """按该分段故障版本累加各路径包数乘排名，核验分段完整性后汇入所在统计窗口。

        输入：row 是内核统计记录，包含窗口编号、分段编号、故障版本、路径编号和包数。
        统计：每个路径计数乘以该版本下的路径排名；同一窗口可汇入多个版本分段。
        完整性：只有连续且包数可核对的分段才构成完整累计前缀，缺失数据不会按零后悔值处理。

        内部协作：
            `learning.results.regret.RegretCollector._cumulative_regret`
        """
        seq, begin, end, packets, window_id, total, segment_id, version, kind, path, flags, _ = row
        key = (window_id, segment_id, begin, end, version, total)
        if self.segment is None or self.segment["key"] != key:
            if self.segment is not None:
                self.prefix_complete = False
            self.segment = {"key": key, "packets": 0, "regret": 0, "paths": set()}
        segment = self.segment
        if kind == COUNT_PATH:
            if path in segment["paths"]:
                raise ValueError("duplicate path in a regret segment")
            segment["paths"].add(path)
            segment["packets"] += packets
            segment["regret"] += packets * self.versions[version]["ranks"][path]
            return
        valid = segment["packets"] == packets
        if not valid:
            self.prefix_complete = False
        else:
            self.accounted_packets += packets
            self.known_regret += segment["regret"]
        # 丢失整个分段时也不能凭剩余记录恢复累计 regret。
        if self.accounted_packets != total:
            self.prefix_complete = False
        if self.window is None or self.window["id"] != window_id:
            if self.window is not None or window_id != self.last_window + 1:
                self.prefix_complete = False
            grid_start = (window_id - 1) * self.params.regret_window_ms * 1000
            self.window = {"id": window_id, "start": grid_start, "end": grid_start,
                           "packets": 0, "regret": 0, "valid": True}
        window = self.window
        window["valid"] = window["valid"] and valid and begin == window["end"]
        if not window["valid"]:
            self.prefix_complete = False
        window["packets"] += packets
        window["regret"] += segment["regret"]
        window["end"] = end
        self.segment = None
        if flags & WINDOW_END:
            complete = window["valid"]
            self.windows.writerow([f"{window['start'] / 1e6:.6f}", f"{end / 1e6:.6f}",
                                   window["packets"] if complete else None,
                                   window["regret"] if complete else None,
                                   window["regret"] / window["packets"] if complete and window["packets"] else None,
                                   total, self._cumulative_regret(), version, seq])
            self.last_window = window_id
            self.window = None

    def _read(self, stream):
        """按游标读取并校验一条内核统计流，归档路径计数或逐包明细并推进窗口累计。

        内部协作：
            `learning.results.regret.RegretCollector._consume_segment`
        """
        data, description = self.control.send_netlink_data_and_retrieve_bytes_and_string(
            f"read-v3 {stream} {self.cursors[stream]}", tm.NetlinkMessageType.CMD_MAB_REGRET_STATS)
        if description != "mab-counts-v3" or data is None or len(data) < HEADER.size:
            raise ValueError("invalid count reply; update kernel and lir_node together")
        magic, version, actual_stream, count, start_us, start_real, first, next_sequence, packets, unclassified, active, window = HEADER.unpack_from(data)
        if (magic != MAGIC or version != 3 or actual_stream != stream or count > 32 or
                start_real != self.start_realtime_us or window != self.params.regret_window_ms or
                len(data) != HEADER.size + count * RECORD.size or next_sequence < first or first != 1 or
                active != 0 or unclassified > packets):
            raise ValueError("invalid count statistics header")
        self.total_packets, self.unclassified_packets = packets, unclassified
        if self.fault_plan is not None and start_us != self.simulator.fault_start_us:
            raise ValueError("regret and fault injection use different monotonic starts")
        cursor = self.cursors[stream]
        expected = cursor + 1
        rows = []
        for index in range(count):
            row = RECORD.unpack_from(data, HEADER.size + index * RECORD.size)
            seq, begin, end, packet_count, window_id, total, segment_id, oracle, kind, path, flags, reserved = row
            if (seq != expected + index or seq >= next_sequence or end < begin or reserved or
                    not window_id or not segment_id or oracle not in self.versions or
                    kind not in ({COUNT_PATH, COUNT_VERSION, COUNT_SEGMENT_END} if stream == 0 else {COUNT_PACKET}) or
                    flags not in (0, WINDOW_END) or (flags and kind != COUNT_SEGMENT_END)):
                raise ValueError("invalid count record sequence, version or type")
            if kind in (COUNT_PATH, COUNT_PACKET):
                if path not in self.versions[oracle]["ranks"] or not packet_count:
                    raise ValueError("unknown path or empty path count")
            elif path:
                raise ValueError("unexpected path in count marker")
            if self.fault_plan is not None:
                lower = self.fault_offsets[oracle - 1]
                upper = self.fault_offsets[oracle] if oracle < len(self.fault_offsets) else self.params.experiment_time_elapsed_ms * 1000
                if begin < lower or end > upper or (kind == COUNT_PACKET and end >= upper):
                    raise ValueError("regret record crosses its fault version boundary")
                if kind == COUNT_VERSION and (begin != lower or end != lower):
                    raise ValueError("fault version was not activated at its planned boundary")
            rows.append(row)
        if not rows and expected < next_sequence:
            raise ValueError("empty count page with unread records")
        if unclassified:
            self.prefix_complete = False
        for row in rows:
            seq, begin, end, packet_count, window_id, total, segment_id, oracle, kind, path, flags, _ = row
            snapshot = self.versions[oracle]
            if kind == COUNT_PATH:
                rank = snapshot["ranks"][path]
                self.counts.writerow([window_id, segment_id, f"{begin / 1e6:.6f}", f"{end / 1e6:.6f}",
                                      oracle, path, packet_count, rank, packet_count * rank])
            if kind in (COUNT_PATH, COUNT_SEGMENT_END):
                self._consume_segment(row)
            elif kind == COUNT_VERSION:
                if self.fault_plan is not None:
                    self.version = oracle
                self._journal({"state": "activated", "version": oracle, "effective_offset_us": begin,
                               "plan_hash": self.fault_plan["hash"] if self.fault_plan else None})
            elif kind == COUNT_PACKET:
                rank = snapshot["ranks"][path]
                if packet_count != 1 or total != self.detail_packet_index + 1:
                    self.missing_packet_records = 1
                self.detail_packet_index = total
                self.detail_regret += rank
                self.packets.writerow([f"{end / 1e6:.6f}", path, snapshot["best_path_id"], rank,
                                       total, self.detail_regret if not self.missing_packet_records else None, oracle, seq])
        if rows:
            self.cursors[stream] = rows[-1][0]
        return self.cursors[stream] + 1 < next_sequence

    def _drain(self, deadline):
        """封存后读完所有页；导出使用独立预算，不占学习反馈 drain 时间。"""
        for stream in ([0, 1] if self.params.regret_packet_trace else [0]):
            while True:
                if time.monotonic() >= deadline:
                    raise RuntimeError("regret export exceeded its independent 120s deadline")
                if not self._read(stream):
                    break

    def _remember_error(self, error):
        """只在内存记录采集错误，最终统一写入摘要。"""
        message = str(error)
        if len(self.errors) < 20:
            self.errors.append(message)

    def _fail(self, error):
        """登记采集失败，停止版本发布及学习实验。"""
        self._remember_error(error)
        self.prefix_complete = False
        self.accept_versions = False
        self.simulator.stop_event.set()
        if hasattr(self.simulator, "drain_summary"):
            self.simulator.drain_summary["termination_reason"] = "error"

    def _save_summary(self):
        """将当前包数、后悔值、完整性和错误状态写入临时摘要，再替换正式摘要。

        内部协作：
            `learning.results.regret.RegretCollector._cumulative_regret`
        """
        summary = {
            "schema_version": 3, "metric": "path_score_rank", "window_ms": self.params.regret_window_ms,
            "result_layout": LAYOUT,
            "collection_mode": "post_run", "storage": self.storage,
            "export_seconds": self.export_seconds, "export_budget_seconds": EXPORT_SECONDS,
            "learning_policy": learning_policy(len(self.simulator.sim_graph.available_paths), self.simulator),
            "packet_trace": self.params.regret_packet_trace, "start_realtime_us": self.start_realtime_us,
            "counting_scope": "successfully_submitted_business_payload_packets_within_measurement_window",
            "regret_population": "all_business_payloads",
            "cumulative_packets": self.total_packets, "cumulative_regret": self._cumulative_regret() if self.completed else None,
            "known_segment_regret": self.known_regret, "accounted_packets": self.accounted_packets,
            "unclassified_packets": self.unclassified_packets,
            # v3 不覆盖记录；序号异常或容量溢出作为采集错误报告，保留旧结果字段。
            "missing_window_or_event_records": 0, "missing_packet_records": self.missing_packet_records,
            "completed": self.completed, "collection_errors": self.errors,
            "window_curve_complete": self.completed and self.prefix_complete and not self.errors,
            "packet_trace_complete": self.completed and self.params.regret_packet_trace and not self.missing_packet_records and
                                     self.detail_packet_index == self.total_packets and not self.unclassified_packets,
            "zero_packet_window_mean": None,
        }
        summary.update(getattr(self.simulator, "drain_summary", {}))
        if self.fault_plan is not None:
            summary["fault_plan"] = {"schema_version": 1, "hash": self.fault_plan["hash"],
                                     "snapshots": len(self.fault_offsets), "clock_id": self.simulator.fault_clock_id,
                                     "start_monotonic_us": self.simulator.fault_start_us,
                                     "mode": "preloaded_kernel_timeline"}
        self.output.mkdir(parents=True, exist_ok=True)
        write_json(self.output / "fault_schedule.json", self.schedule, durable=True)
        update_summary(self.output, "regret", summary)

    def seal(self):
        """停止并封存内核计数，不读整场记录、不创建任何结果文件。"""
        if self.sealed or not self.started:
            return
        with self.simulator.regret_oracle_lock, self.lock:
            self.simulator.regret_collector = None
            self.accept_versions = False
            self._command("stop-v3")
            status = self.control.send_netlink_data_and_retrieve_string(
                "status-v3", tm.NetlinkMessageType.CMD_MAB_REGRET_STATS)
            self.storage = {key: int(value) for key, value in (part.split("=", 1) for part in status.split())}
            if self.storage.get("schema") != 3 or self.storage.get("sealed") != 1:
                raise RuntimeError("regret storage was not sealed")
            if self.storage["error"]:
                self._fail(RuntimeError(f"kernel regret storage failed: errno={self.storage['error']}"))
            self.sealed = True

    def finish(self, experiment_completed=True):
        """停止并封存内核统计，读取全部记录、写入最终文件并释放通道。

        内部协作：
            `learning.results.regret.RegretCollector._command`
            `learning.results.regret.RegretCollector._fail`
            `learning.results.regret.RegretCollector._save_summary`
        """
        export_started = time.monotonic()
        # 摘除手动版本发布者后封存；新推送学习反馈已由上层收尾。
        with self.simulator.regret_oracle_lock, self.lock:
            self.simulator.regret_collector = None
            self.accept_versions = False
            try:
                if self.started:
                    self.seal()
                    self._open_files()
                    # 容量溢出或实验失败也读取已保留的前缀，不能跳过全部统计。
                    self._drain(export_started + EXPORT_SECONDS)
                    if (self.segment is not None or self.window is not None or
                            self.accounted_packets != self.total_packets):
                        self.prefix_complete = False
                    expected_windows = (self.params.experiment_time_elapsed_ms + self.params.regret_window_ms - 1) // self.params.regret_window_ms
                    if experiment_completed and self.last_window != expected_windows:
                        self.prefix_complete = False
                    if self.dynamic and experiment_completed:
                        accounting = self.simulator.traffic.dynamic_regret_accounting(
                            self.total_packets, self.unclassified_packets)
                        if not accounting["counts_reconciled"]:
                            raise RuntimeError("dynamic sender and regret counts do not reconcile")
                    self.completed = bool(experiment_completed) and not self.errors
                    if (self.params.regret_packet_trace and
                            (self.missing_packet_records or self.detail_packet_index != self.total_packets)):
                        raise RuntimeError("incomplete regret packet trace; see experiment_summary.json")
                    if not self.prefix_complete or self.errors:
                        raise RuntimeError("incomplete regret collection; see experiment_summary.json")
            except Exception as error:
                self._fail(error)
                self.completed = False
                raise
            finally:
                try:
                    self._close_files()
                except Exception as error:
                    self.completed = False
                    self._fail(error)
                    raise
                finally:
                    self.export_seconds = time.monotonic() - export_started
                    self._save_summary()

    def _close_files(self):
        """关闭已打开的统计文件和 Netlink 控制通道。"""
        resources = self.files + ([self.control] if self.control is not None else [])
        self.files, self.control = [], None
        first_error = None
        for resource in resources:
            try:
                resource.close()
            except Exception as error:
                first_error = first_error or error
        if first_error is not None:
            raise first_error
