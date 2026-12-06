"""校验 MAB Netlink 回复头与二进制反馈字段。

调用关系：
    feedback_push.decode_push 调用 decode_reply；MabCommands 解析 ACK 和轮次信息。
"""
from dataclasses import dataclass, field
from enum import IntEnum
import struct
from common.mab_limits import MAX_SAMPLE_NODES


class FeedbackStatus(IntEnum):
    """内核反馈状态码，区分就绪及各类等待状态。"""
    READY = 0
    WAIT_SAMPLES = 1
    WAIT_ACK = 2
    WAIT_RTO = 3
    STATE_ERROR = 4


class FeedbackReason(IntEnum):
    """内核反馈附带的原因编号。"""
    NONE = 0
    NO_SETTINGS = 1
    NO_STATISTICS_TABLE = 2
    NO_ACK_TABLE = 3
    NO_EPOCH_STATISTICS = 4
    NO_EPOCH_ACK_CACHE = 5
    INVALID_STRATEGY = 6
    INVALID_COUNTERS = 7
    INVALID_DIMENSIONS = 8


class MabFeedbackError(RuntimeError):
    """内核 MAB 反馈结构、计数或轮次不符合协议时抛出的异常。"""


@dataclass(frozen=True)
class FeedbackReply:
    """统一反馈头及原始载荷的数据对象，供策略专用解码继续处理。"""
    status: FeedbackStatus
    epoch: int
    wait_us: int
    data: bytes
    timings: dict = field(default_factory=dict)
    sampling: dict = field(default_factory=dict)
    oracle: dict = field(default_factory=dict)
    full_correlated: bool = False


def decode_timing(raw, first_epoch, count, epochs=None, *, segment_level=False):
    """校验可选结算诊断；单位为微秒，数组按采样位置排列，零表示该位置未采样。"""
    if raw is None:
        return {}
    header, target = struct.Struct("<6I3Q"), struct.Struct("<5I")
    if not isinstance(raw, (bytes, bytearray)):
        raise MabFeedbackError("invalid MAB timing payload")
    result, offset = {}, 0
    for index in range(count):
        if len(raw) - offset < header.size:
            raise MabFeedbackError("truncated MAB timing header")
        schema, epoch, reason, nodes, missing, reserved, deadline, settled, wait = header.unpack_from(raw, offset)
        offset += header.size
        expected_epoch = epochs[index] if epochs is not None else first_epoch + index
        if (schema != 2 or epoch != expected_epoch or not 1 <= nodes <= MAX_SAMPLE_NODES or reserved or
                reason not in ((4,) if segment_level else (1, 2, 3)) or wait > settled or
                (reason == 1 and missing) or (reason == 2 and (not missing or settled <= deadline)) or
                len(raw) - offset < nodes * target.size):
            raise MabFeedbackError("invalid MAB feedback timing metadata")
        values = [target.unpack_from(raw, offset + i * target.size) for i in range(nodes)]
        offset += nodes * target.size
        initial, final, srtt, samples, history = map(list, zip(*values))
        # 内核允许未结算目标按 RTT 上下调 RTO，初值和末值不要求单调。
        # 超时结算仍由上面的 settled > deadline 校验约束。
        if any(h not in (0, 1) for h in history):
            raise MabFeedbackError("invalid MAB RTO history flag")
        result[epoch] = dict(feedback_reason={1: "all_acks_received", 2: "timeout", 3: "legacy_timeout",
                                            4: "segment_targets_ready"}[reason],
            feedback_missing_acks=missing, feedback_deadline_monotonic_us=deadline,
            feedback_settled_monotonic_us=settled, feedback_wait_us=wait,
            rto_initial_us=initial, rto_final_us=final, rtt_srtt_us=srtt, rtt_samples=samples,
            rto_source=[("history" if h else "initial") if f else "unsampled" for h, f in zip(history, final)])
    if offset != len(raw):
        raise MabFeedbackError("MAB timing has trailing records")
    return result


def decode_oracle(raw, first_epoch, count, epochs=None):
    """校验发送版本计数扩展；只解码事实，不提前计算或应用学习损失。"""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 104:
        raise MabFeedbackError("invalid Oracle count payload")
    schema, records = struct.unpack_from("<2I", raw)
    run_id, plan_hash = raw[8:40], raw[40:104]
    if (schema != 1 or records != count or
            any(c not in b"0123456789abcdef" for c in run_id + plan_hash)):
        raise MabFeedbackError("invalid Oracle schema, identity or count")
    result, offset = {}, 104
    for index in range(count):
        if len(raw) - offset < 8:
            raise MabFeedbackError("truncated Oracle epoch header")
        epoch, rows = struct.unpack_from("<2I", raw, offset)
        offset += 8
        expected_epoch = epochs[index] if epochs is not None else first_epoch + index
        if epoch != expected_epoch or rows > 4096 or len(raw) - offset < rows * 8:
            raise MabFeedbackError("invalid Oracle epoch or rows")
        versions, previous, total = {}, 0, 0
        for _ in range(rows):
            version, packets = struct.unpack_from("<2I", raw, offset)
            offset += 8
            if not previous < version <= 4096 or not 1 <= packets <= 60000:
                raise MabFeedbackError("invalid Oracle version packet count")
            versions[version] = packets
            previous, total = version, total + packets
        if total > 60000:
            raise MabFeedbackError("Oracle packet total exceeds batch limit")
        result[epoch] = dict(run_id=run_id.decode("ascii"), plan_hash=plan_hash.decode("ascii"),
                             epoch=epoch, version_packet_counts=versions)
    if offset != len(raw):
        raise MabFeedbackError("unexpected trailing Oracle data")
    return result


def decode_reply(message, strategy, *, ready_order=False, segment_level=False, full_correlated=False):
    """检查回复版本、策略、状态及必要属性，返回统一反馈回复对象。

    内部协作：
        `network.kernel.feedback_codec.FeedbackReply`
        `network.kernel.feedback_codec.MabFeedbackError`
        `network.kernel.feedback_codec.FeedbackStatus`
    """
    def required(name):
        """读取当前 Netlink 消息的必需属性，缺失时抛出反馈协议错误。"""
        value = message.get_attr(name)
        if type(value) is not int or not 0 <= value <= 0xffffffff:
            raise MabFeedbackError(f"MAB feedback missing or invalid attribute: {name}")
        return value

    if full_correlated and (strategy not in (0, 1) or segment_level or
                            (strategy == 0 and not ready_order) or (strategy == 1 and ready_order)):
        raise MabFeedbackError("invalid correlated feedback mode")
    if ready_order and strategy not in (0, 2):
        raise MabFeedbackError("ready-order feedback only supports fixed/path batches")
    if message.get_attr('RLINK_ATTR_MAB_VERSION') != (2 if ready_order else 1):
        raise MabFeedbackError("MAB 反馈接口版本不匹配，请同步更新内核模块和节点镜像并重建拓扑")
    try:
        status = FeedbackStatus(required('RLINK_ATTR_MAB_STATUS'))
        reason = FeedbackReason(required('RLINK_ATTR_MAB_REASON'))
    except ValueError as exc:
        raise MabFeedbackError("MAB feedback has unknown status or reason code") from exc
    epoch = required('RLINK_ATTR_MAB_EPOCH')
    actual_strategy = required('RLINK_ATTR_MAB_STRATEGY')
    wait_us = required('RLINK_ATTR_MAB_WAIT_US')
    length = required('RLINK_ATTR_LEN')
    raw = message.get_attr('RLINK_ATTR_DATA')
    data = b'' if raw is None else raw
    if not isinstance(data, (bytes, bytearray)) or len(data) != length:
        raise MabFeedbackError(f"MAB feedback epoch {epoch}: payload length mismatch")
    if status == FeedbackStatus.STATE_ERROR:
        raise MabFeedbackError(f"MAB 内核状态错误：epoch={epoch}, reason={reason.name}({int(reason)})")
    if reason != FeedbackReason.NONE or actual_strategy != strategy or not 1 <= epoch <= 65535:
        raise MabFeedbackError(f"MAB feedback epoch {epoch}: inconsistent strategy, reason or epoch")
    allowed = {FeedbackStatus.READY, FeedbackStatus.WAIT_RTO,
               FeedbackStatus.WAIT_ACK if strategy == 1 else FeedbackStatus.WAIT_SAMPLES}
    if status not in allowed or (status == FeedbackStatus.READY) != bool(data):
        raise MabFeedbackError(f"MAB feedback epoch {epoch}: invalid status/payload combination")
    if status != FeedbackStatus.WAIT_RTO and wait_us:
        raise MabFeedbackError(f"MAB feedback epoch {epoch}: unexpected wait time")
    raw_timing = message.get_attr('RLINK_ATTR_MAB_TIMING')
    epochs = None
    if status != FeedbackStatus.READY:
        if raw_timing is not None:
            raise MabFeedbackError("unexpected timing metadata in waiting response")
        timings = {}
    else:
        if len(data) < 4:
            raise MabFeedbackError("MAB feedback lacks record header")
        count = 1 if strategy == 1 else struct.unpack_from('<I', data)[0]
        if not 1 <= count <= 204:
            raise MabFeedbackError("invalid MAB timing count")
        if ready_order:
            # 从实际载荷建立编号顺序，诊断和 Oracle 扩展必须逐条匹配，不能仅比较集合。
            reader, epochs = FeedbackReader(data), []
            reader.integers(1)
            if count > 16 or raw_timing is None:
                raise MabFeedbackError("ready-order feedback requires at most 16 timed records")
            for _ in range(count):
                record_epoch, _, nodes = reader.integers(3)
                reader.check_nodes(nodes)
                if full_correlated:
                    reader.integers(2)  # 业务包数、采样数据包数
                reader.integers(nodes * 2 if strategy == 0 else 2)
                if not 1 <= record_epoch <= 65535 or record_epoch in epochs:
                    raise MabFeedbackError("invalid or duplicate ready-order feedback epoch")
                epochs.append(record_epoch)
            reader.finish()
            reader.check_epoch(epochs[0], epoch)
        timings = decode_timing(raw_timing, epoch, count, epochs, segment_level=segment_level)
    sampling = {}
    raw_sampling = message.get_attr('RLINK_ATTR_MAB_SAMPLING')
    if raw_sampling is not None:
        if (strategy != 1 or status != FeedbackStatus.READY or
                not isinstance(raw_sampling, (bytes, bytearray)) or len(raw_sampling) != 16):
            raise MabFeedbackError("invalid dynamic sampling diagnostic")
        schema, sample_epoch, reason, limit = struct.unpack('<4I', raw_sampling)
        if schema != 1 or sample_epoch != epoch or reason not in (1, 2, 3, 4) or not 1 <= limit <= 120000000:
            raise MabFeedbackError("invalid dynamic sampling metadata")
        sampling = dict(sampling_close_reason={1: "ack_threshold", 2: "sampling_timeout", 3: "forced_close", 4: "sample_limit"}[reason],
                        sampling_timeout_us=limit)
    oracle = {}
    raw_oracle = message.get_attr('RLINK_ATTR_MAB_ORACLE')
    if raw_oracle is not None:
        if strategy != 0 or status != FeedbackStatus.READY:
            raise MabFeedbackError("Oracle counts only belong to ready fixed-batch feedback")
        oracle = decode_oracle(raw_oracle, epoch, count, epochs)
    return FeedbackReply(status, epoch, wait_us, bytes(data), timings, sampling, oracle, full_correlated)


class FeedbackReader:
    """带边界和语义校验的 MAB 二进制反馈读取器。"""
    def __init__(self, data):
        """保存反馈字节串并将读取游标置于起点。"""
        self.data = data
        self.offset = 0

    def integers(self, count):
        """从当前游标读取指定数量的整数，先校验剩余数据长度。"""
        size = count * 4
        if count < 0 or self.offset + size > len(self.data):
            raise MabFeedbackError("MAB feedback payload is truncated")
        values = struct.unpack_from(f'<{count}I', self.data, self.offset)
        self.offset += size
        return values

    def ack_counts(self, nodes):
        """按采样节点数读取实际及预期 ACK 数组，并验证计数关系。"""
        self.check_nodes(nodes)
        values = self.integers(nodes * 2)
        received, expected = list(values[::2]), list(values[1::2])
        if any(r > e for r, e in zip(received, expected)):
            raise MabFeedbackError("MAB feedback ACK count exceeds expected count")
        return received, expected

    @staticmethod
    def check_nodes(nodes):
        """检查采样节点数量是否落在协议允许范围内。"""
        if not 1 <= nodes <= MAX_SAMPLE_NODES:
            raise MabFeedbackError(f"MAB feedback invalid sample node count: {nodes}")

    @staticmethod
    def check_epoch(actual, expected):
        """检查实际轮次是否等于预期轮次，不一致时拒绝错误配对。"""
        if actual != expected or not 1 <= actual <= 65535:
            raise MabFeedbackError(f"MAB feedback epoch mismatch: expected {expected}, received {actual}")

    def finish(self):
        """确认反馈数据已完整读取，拒绝剩余字节或结构不匹配的回复。"""
        if self.offset != len(self.data):
            raise MabFeedbackError("MAB feedback payload has trailing bytes")
