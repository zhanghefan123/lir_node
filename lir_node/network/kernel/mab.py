"""编码 MAB 策略指令并将内核反馈解码为策略数据对象。

调用关系：
    KernelConfigurator 继承 MabCommands 并提供同一个 netlink_client；strategies 通过配置实例调用这些方法。
"""
from __future__ import annotations
import struct
from typing import List, TYPE_CHECKING
from common import types as tm
from common.nodes import SimEndHost
from config import runtime as elm
from network.kernel.feedback_codec import FeedbackStatus, FeedbackReader, MabFeedbackError
from network.kernel import feedback as rfm

if TYPE_CHECKING:
    from learning.models import sim_path as sppm


class MabCommands:
    """供 KernelConfigurator 继承的 MAB 指令编码和反馈解析方法集合。"""

    def __init__(self):
        self.netlink_client = None

    def set_sec_path_mab_route_for_fixed_batch(self, current_epoch_selected_path: sppm.SimPath, batch_size: int,
                                               counts: List[int]):
        """编码真实路径、总采样包数和逐位置配额，下发新的固定批次路径。"""
        source_end_host = current_epoch_selected_path.node_list[0].actual_node
        destination_end_host = current_epoch_selected_path.node_list[-1].actual_node

        if isinstance(source_end_host, SimEndHost):
            source_id = source_end_host.index
        else:
            raise ValueError("source not end host")
        if isinstance(destination_end_host, SimEndHost):
            destination_id = destination_end_host.index
        else:
            raise ValueError("destinatio not end host")

        link_identifiers_count = len(current_epoch_selected_path.pv_routers) + 1
        node_ids_count = len(current_epoch_selected_path.pv_routers) + 1
        sample_count = len(counts)

        header_list = [current_epoch_selected_path.path_id, source_id, destination_id,
                       batch_size, link_identifiers_count, node_ids_count, sample_count]
        header_fmt = f"<{len(header_list)}I"
        header_bytes = struct.pack(header_fmt, *header_list)

        payload_list = []
        for interface in current_epoch_selected_path.interfaces:
            payload_list.append(interface.link_identifier)

        for node in current_epoch_selected_path.pv_routers:
            payload_list.append(node.index)
        payload_list.append(destination_id)

        for count in counts:
            payload_list.append(count)
        payload_format = f"<{len(payload_list)}I"
        payload_bytes = struct.pack(payload_format, *payload_list)

        self.netlink_client.send_netlink_data_and_retrieve_string(header_bytes + payload_bytes,
                                                                  tm.NetlinkMessageType.CMD_SET_SEC_PATH_MAB_ROUTE)

    def set_sec_path_mab_route_for_dynamic_batch(self, current_epoch_selected_path: sppm.SimPath, max_sampling_packets: int):
        """编码真实路径及单轮采样包数上限，开启内核自主采样的动态批次。"""
        path_id = current_epoch_selected_path.path_id
        source_end_host = current_epoch_selected_path.node_list[0].actual_node
        destination_end_host = current_epoch_selected_path.node_list[-1].actual_node
        if isinstance(source_end_host, SimEndHost):
            source_id = source_end_host.index
        else:
            raise ValueError("source not end host")
        if isinstance(destination_end_host, SimEndHost):
            destination_id = destination_end_host.index
        else:
            raise ValueError("destinatio not end host")
        link_identifiers = len(current_epoch_selected_path.pv_routers) + 1
        sample_nodes_count = len(current_epoch_selected_path.pv_routers) + 1
        header_list = [path_id, source_id, destination_id, max_sampling_packets, link_identifiers, sample_nodes_count]
        header_fmt = f"<{len(header_list)}I"
        header_bytes = struct.pack(header_fmt, *header_list)

        payload_list = []
        # 按路径顺序追加输出链路标识。
        for interface in current_epoch_selected_path.interfaces:
            payload_list.append(interface.link_identifier)

        # 按采样顺序追加节点编号。
        for node in current_epoch_selected_path.pv_routers:
            payload_list.append(node.index)
        payload_list.append(destination_id)
        payload_format = f"<{len(payload_list)}I"
        payload_bytes = struct.pack(payload_format, *payload_list)
        self.netlink_client.send_netlink_data_and_retrieve_string(header_bytes + payload_bytes,
                                                                  tm.NetlinkMessageType.CMD_SET_SEC_PATH_MAB_ROUTE)

    def set_sec_path_mab_route_for_path_mab(self, current_epoch_selected_path: sppm.SimPath, batch_size: int):
        """编码路径编号、真实跳序列与总包数，下发路径级 bandit 批次。"""
        source_end_host = current_epoch_selected_path.node_list[0].actual_node
        destination_end_host = current_epoch_selected_path.node_list[-1].actual_node

        if isinstance(source_end_host, SimEndHost):
            source_id = source_end_host.index
        else:
            raise ValueError("source not end host")
        if isinstance(destination_end_host, SimEndHost):
            destination_id = destination_end_host.index
        else:
            raise ValueError("destinatio not end host")

        link_identifiers_count = len(current_epoch_selected_path.pv_routers) + 1
        node_ids_count = len(current_epoch_selected_path.pv_routers) + 1

        header_list = [current_epoch_selected_path.path_id, source_id, destination_id,
                       batch_size, link_identifiers_count, node_ids_count, node_ids_count]
        header_fmt = f"<{len(header_list)}I"
        header_bytes = struct.pack(header_fmt, *header_list)

        payload_list = []
        for interface in current_epoch_selected_path.interfaces:
            payload_list.append(interface.link_identifier)

        for node in current_epoch_selected_path.pv_routers:
            payload_list.append(node.index)
        payload_list.append(destination_id)

        payload_format = f"<{len(payload_list)}I"
        payload_bytes = struct.pack(payload_format, *payload_list)

        self.netlink_client.send_netlink_data_and_retrieve_string(header_bytes + payload_bytes,
                                                                  tm.NetlinkMessageType.CMD_SET_SEC_PATH_MAB_ROUTE)

    def reset_sec_path_mab_route_for_fixed_batch(self, batch_size: int, counts: List[int]):
        """保持当前路径，以指定总包数和各位置配额开启新的固定批次。"""
        result_list = [batch_size]
        for count in counts:
            result_list.append(count)
        payload_format = f"<{len(result_list)}I"
        payload_bytes = struct.pack(payload_format, *result_list)
        self.netlink_client.send_netlink_data_and_retrieve_string(payload_bytes,
                                                                  tm.NetlinkMessageType.CMD_RESET_SEC_PATH_MAB_ROUTE)

    def reset_sec_path_mab_route_for_dynamic_batch(self, max_sampling_packets: int):
        """保持当前路径，以指定采样包数上限开启下一动态批次。"""
        result_list = [max_sampling_packets]
        payload_format = f"<I"
        payload_bytes = struct.pack(payload_format, *result_list)
        self.netlink_client.send_netlink_data_and_retrieve_string(payload_bytes,
                                                                  tm.NetlinkMessageType.CMD_RESET_SEC_PATH_MAB_ROUTE)

    def set_sec_path_mab_type(self):
        """仅在启用 MAB 时，将用户态策略编号转换为内核 ABI 编号并下发。"""
        if elm.env_loader.enable_sec_path_mab != "true":
            return
        # 用户态策略编号为 1/2/3；内核 ABI (sec_path_mab_types.h) 为 0/1/2。
        # 只在 Netlink 边界转换，不能改变 Python 算法分支使用的编号。
        kernel_strategies = {
            tm.SecPathMabType.SEC_PATH_MAB_STRATEGY_FIXED_BATCH: 0,
            tm.SecPathMabType.SEC_PATH_MAB_STRATEGY_DYNAMIC_BATCH: 1,
            tm.SecPathMabType.SEC_PATH_MAB_STRATEGY_PATH_BANDIT: 2,
        }
        strategy = elm.env_loader.sec_path_mab_type
        if type(strategy) is not int or strategy not in kernel_strategies:
            raise ValueError(f"unsupported SecPathMAB strategy for kernel: {strategy!r}")
        final_string = str(kernel_strategies[strategy])
        self.netlink_client.send_netlink_data_and_retrieve_string(final_string,
                                                                  tm.NetlinkMessageType.CMD_SET_SEC_PATH_MAB_TYPE)

    @staticmethod
    def decode_fixed_feedback(reply, expected_epoch=None, *, ready_order=False):
        """解析主动推送中的固定批次记录。"""
        if expected_epoch is not None:
            FeedbackReader.check_epoch(reply.epoch, expected_epoch)
        if reply.status != FeedbackStatus.READY:
            return [], reply.status, reply.wait_us
        reader = FeedbackReader(reply.data)
        count, = reader.integers(1)
        if not 1 <= count <= (len(reply.data) - 4) // 20:
            raise MabFeedbackError("MAB fixed feedback invalid record count")
        feedbacks = []
        for index in range(count):
            epoch, elapsed, nodes = reader.integers(3)
            reader.check_epoch(epoch, epoch if ready_order else reply.epoch + index)
            if (index == 0 and epoch != reply.epoch) or any(item.epoch_id == epoch for item in feedbacks):
                raise MabFeedbackError("MAB fixed feedback duplicate or mismatched first epoch")
            if reply.full_correlated:
                business, sampled = reader.integers(2)
                if not 0 <= sampled <= business <= 60000:
                    raise MabFeedbackError("invalid correlated data counters")
            received, expected = reader.ack_counts(nodes)
            feedback = rfm.RetrievedFixedBatchFeedback(epoch, elapsed, nodes, received, expected)
            if reply.full_correlated:
                feedback.sampling_mode = "full_correlated"
                feedback.business_packets, feedback.sampled_data_packets = business, sampled
                if any(m != sampled for m in expected):
                    raise MabFeedbackError("full-correlated targets disagree with actual shared sample count")
            feedback.oracle = reply.oracle.get(epoch)
            if feedback.oracle is not None and sum(feedback.oracle["version_packet_counts"].values()) != (business if reply.full_correlated else sum(expected)):
                raise MabFeedbackError("Oracle packet counts disagree with fixed-batch ACK expectations")
            feedback.timing = reply.timings.get(epoch)
            if feedback.timing is not None and len(feedback.timing["rto_initial_us"]) != nodes:
                raise MabFeedbackError("RTO diagnostic sampling dimensions disagree with feedback")
            feedbacks.append(feedback)
        reader.finish()
        return feedbacks, reply.status, reply.wait_us

    @staticmethod
    def decode_dynamic_feedback(reply, expected_epoch=None):
        """解析推送中的动态单轮计数与采样关闭原因。"""
        if expected_epoch is not None:
            FeedbackReader.check_epoch(reply.epoch, expected_epoch)
        if reply.status != FeedbackStatus.READY:
            return rfm.RetrievedDynamicBatchFeedback(epoch_id=reply.epoch,
                                                     status=reply.status, wait_us=reply.wait_us)
        reader = FeedbackReader(reply.data)
        epoch, collected, timeout, sampled, unsampled, nodes = reader.integers(6)
        reader.check_epoch(epoch, reply.epoch)
        received, expected = reader.ack_counts(nodes)
        reader.finish()
        if sampled > 60000 or (any(count != sampled for count in expected) if reply.full_correlated else sum(expected) != sampled):
            raise MabFeedbackError("MAB dynamic feedback sample count mismatch")
        feedback = rfm.RetrievedDynamicBatchFeedback(epoch_id=epoch,
                                                     collect_enough_ack_time_elapsed=collected,
                                                     reach_timeout_time_elapsed=timeout,
                                                     number_of_sampling_packets=sampled,
                                                     number_of_unsamping_packets=unsampled,
                                                     retrieved_ack_counts=received, expected_ack_counts=expected,
                                                     retrieved=True, status=reply.status)
        if reply.full_correlated:
            # 每个实际采样包请求所有目标；ACK 总数不能冒充采样数据包数。
            feedback.sampling_mode = "full_correlated"
            feedback.number_of_sample_nodes = nodes
            feedback.sampled_data_packets = sampled
            feedback.business_packets = sampled + unsampled
        feedback.timing = reply.timings.get(epoch)
        feedback.sampling = reply.sampling
        if feedback.timing is not None and len(feedback.timing["rto_initial_us"]) != nodes:
            raise MabFeedbackError("RTO diagnostic sampling dimensions disagree with feedback")
        return feedback

    @staticmethod
    def decode_path_feedback(reply, expected_epoch=None, *, ready_order=True):
        """解析推送中的路径级反馈。"""
        if expected_epoch is not None:
            FeedbackReader.check_epoch(reply.epoch, expected_epoch)
        if reply.status != FeedbackStatus.READY:
            return [], reply.status, reply.wait_us
        reader = FeedbackReader(reply.data)
        count, = reader.integers(1)
        if not 1 <= count <= (len(reply.data) - 4) // 20:
            raise MabFeedbackError("MAB path feedback invalid record count")
        feedbacks = []
        for index in range(count):
            epoch, elapsed, nodes, received, expected = reader.integers(5)
            reader.check_epoch(epoch, epoch if ready_order else reply.epoch + index)
            if (index == 0 and epoch != reply.epoch) or any(item.epoch_id == epoch for item in feedbacks):
                raise MabFeedbackError("MAB path feedback duplicate or mismatched first epoch")
            reader.check_nodes(nodes)
            if received > expected:
                raise MabFeedbackError("MAB path feedback ACK count exceeds expected count")
            feedback = rfm.RetrievedPathMabFeedback(epoch, elapsed, nodes, received, expected)
            feedback.timing = reply.timings.get(epoch)
            if feedback.timing is not None and len(feedback.timing["rto_initial_us"]) != nodes:
                raise MabFeedbackError("RTO diagnostic sampling dimensions disagree with feedback")
            feedbacks.append(feedback)
        reader.finish()
        return feedbacks, reply.status, reply.wait_us

    def set_min_ack_for_rtt_estimation(self, value):
        """设置内核开始 RTT 估计所需的最少 ACK 数。"""
        final_string = f"{value}"
        self.netlink_client.send_netlink_data_and_retrieve_string(final_string,
                                                                  tm.NetlinkMessageType.CMD_SET_MIN_ACK_FOR_RTT_ESTIMATION)

    def set_topology_information(self) -> str:
        """下发显式跳数与候选路径数量，并检查内核支持对应拓扑 ABI。"""
        if elm.env_loader.enable_sec_path_mab != "true":
            return ""
        from pyroute2.netlink.exceptions import NetlinkError

        # 显式区分真实路径数与旧版每跳候选数，避免两种含义被静默混用。
        final_string = f"v2,{elm.env_loader.number_of_hops},{elm.env_loader.number_of_candidate_paths}"
        try:
            response = self.netlink_client.send_netlink_data_and_retrieve_string(
                final_string, tm.NetlinkMessageType.CMD_SET_TOPOLOGY_INFORMATION)
        except NetlinkError as exc:
            raise RuntimeError(
                "kernel rejected explicit MAB topology dimensions; update the kernel module "
                f"and recreate topology (Netlink error: {exc})") from exc
        if not response or not response.startswith("CMD_SET_TOPOLOGY_INFORMATION v2:"):
            raise RuntimeError(
                "kernel lacks explicit MAB path count support; update the kernel module and recreate topology")
        return response

    def set_experiment_type(self):
        """将 regret 或 throughput 实验类型写入内核。"""
        final_string = f"{elm.env_loader.experiment_type}"
        return self.netlink_client.send_netlink_data_and_retrieve_string(final_string,
                                                                         tm.NetlinkMessageType.CMD_SET_EXPERIMENT_TYPE)
