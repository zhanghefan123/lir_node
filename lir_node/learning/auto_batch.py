"""内核自动切批控制及概率量化；控制请求只在父进程执行。"""
import struct
from common.mab_limits import MAX_SAMPLE_NODES

from learning.algorithms.numerics import SAMPLING_MASS
from network.native.control import _command


TX_DROP_REASONS = ("invalid", "stopping", "queue_full", "flow_mismatch", "flow_failed",
                   "flow_queue_full", "packet_invalid", "alloc_failed", "encap_failed", "purged")


def parse_batch_status(text):
    """拒绝缺字段的旧内核或截断诊断；未知计数不能当作零。"""
    status = {key: int(value) for key, value in (part.split("=", 1) for part in text.split())}
    required = {"stopped", "batches", "sampled", "cutoff", "rejected", "pending", "error",
                "tx_diag", "pending_tx", "pending_flow", "pending_rx", "queued_bytes", "local_drops"}
    required.update("tx_drop_" + reason for reason in TX_DROP_REASONS)
    if not required <= status.keys() or status["tx_diag"] != 1:
        raise RuntimeError("update and reload pvm: automatic sender TX diagnostics v1 required")
    if (any(status[key] < 0 for key in required - {"error"}) or
            status["stopped"] not in (0, 1) or
            status["pending"] != status["pending_tx"] + status["pending_flow"] or
            status["local_drops"] != sum(status["tx_drop_" + reason] for reason in TX_DROP_REASONS)):
        raise RuntimeError("inconsistent automatic sender TX diagnostics")
    return status


def kernel_snapshot(snapshot):
    """沿用学习端的 52 位整数概率网格，不再次舍入或改变探索下限。"""
    # 普通 DAG 已生成不可变整数质量；直接复用，合法性统一在发布边界校验。
    if snapshot.get("masses") is not None:
        return snapshot
    weights = snapshot["weights"]
    if SAMPLING_MASS != 1 << 52:
        raise ValueError("kernel policy requires the 52-bit sampling grid")
    # 其他模型仍需转换浮点概率，并确认转换没有改变发送分布。
    masses = tuple(int(weight * SAMPLING_MASS) for weight in weights)
    if (len(masses) != len(weights) or sum(masses) != SAMPLING_MASS or
            any(type(mass) is not int or mass < 0 or mass / SAMPLING_MASS != weight
                for mass, weight in zip(masses, weights))):
        raise ValueError("kernel policy must preserve the exact sampling distribution")
    return dict(snapshot, masses=masses)


def publish_policy(control, snapshot):
    """一次传递完整整数分布；内核校验后原子生效，请求失败不盲目重试。"""
    version = snapshot["state_id"]
    masses = snapshot["masses"]
    if (type(version) is not int or not 0 <= version <= 0xffffffff or
            not 1 <= len(masses) <= 4096 or
            any(type(mass) is not int or not 0 <= mass <= SAMPLING_MASS for mass in masses) or
            sum(masses) != SAMPLING_MASS):
        raise ValueError("invalid complete kernel policy")
    # 小端 schema/version/count/reserved，后接 count 个 u64；不经过十进制字符串。
    payload = struct.pack("<4I", 1, version, len(masses), 0)
    payload += struct.pack(f"<{len(masses)}Q", *masses)
    reply = control.publish_mab_policy(payload)
    if not isinstance(reply, str) or not reply.startswith("published_us="):
        raise RuntimeError("kernel policy commit has no publication timestamp")
    key, value = reply.split("=", 1)
    if key != "published_us" or not value.isascii() or not value.isdecimal():
        raise RuntimeError("kernel policy commit has no publication timestamp")
    return int(value) / 1e6


def read_batches(control, cursor):
    """按偏移幂等读取最多八个已封口批次；没有破坏性 pop 或确认丢失窗口。"""
    parts = _command(control, f"mab-auto-events {cursor}").split(";")
    status = parse_batch_status(parts[0])
    records = []
    for part in parts[1:]:
        values = tuple(map(int, part.split(",")))
        if len(values) not in (7, 9):
            raise RuntimeError("invalid automatic batch record")
        record = dict(zip(("epoch", "path_index", "state_id", "sampled", "start_us", "end_us", "selection_us"), values[:7]))
        if len(values) == 9:
            record.update(sample_packets=values[7], ack_requests=values[8])
            if not 0 <= values[7] <= values[3] <= 60000 or not values[7] <= values[8] <= MAX_SAMPLE_NODES * values[7]:
                raise RuntimeError("invalid correlated batch counters")
        records.append(record)
    return status, records
