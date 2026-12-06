"""由发送历史计算所选路径的真实失败率，再按原阈值生成段损失。

只在真实反馈结算后调用；不生成 ACK、不读取当前版本替代历史，也不发布模型。
"""
from learning.algorithms import osmd
from learning.algorithms.link_feedback import feedback_observations
from learning.models import types


def loss_diagnostics(sm, feedback, path):
    """两种来源共用诊断成本；Oracle 覆盖所选路径全部段，缺失样本仍留在 sampled 中。"""
    if not sm.simulator_params.oracle_tracking:
        return None
    if sm.rectified_loss_calculating_type == types.RectifiedLossCalculateType.TYPE_DELIVERY_RATIO:
        raise ValueError("Oracle ablation requires the binary threshold loss")
    plan = getattr(sm, "fault_plan", None)
    payload = getattr(feedback, "oracle", None)
    if (plan is None or payload is None or payload["run_id"] != getattr(sm, "run_id", None) or
            payload["run_id"] != getattr(sm, "fault_plan_owner", None) or payload["plan_hash"] != plan["hash"]):
        raise ValueError("Oracle feedback identity/plan mismatch or missing counts; update kernel and node")
    counts = payload["version_packet_counts"]
    total = sum(counts.values())
    expected_packets = (feedback.business_packets if getattr(feedback, "sampling_mode", "independent") != "independent"
                        else sum(feedback.expected_ack_counts))
    if total != expected_packets:
        raise ValueError("Oracle version counts differ from actual sampling packets")
    # 每份已校验计划只保存一次精确整数失败质量，逐批仍按实际版本包数加权。
    cache = getattr(sm, "oracle_policy_cache", None)
    if cache is None or cache[0] != plan["hash"]:
        cache = (plan["hash"], [
            {e["edge_id"]: e["drop_ppm"] * 1000000 + (1000000 - e["drop_ppm"]) * e["corrupt_ppm"]
             for e in row["edges"]} for row in plan["snapshots"]])
        sm.oracle_policy_cache = cache
    if any(not 1 <= version <= len(cache[1]) for version in counts):
        raise ValueError("Oracle feedback references an unknown fault version")
    rates = {}
    if total:
        for edge in path.edges:
            weighted = 0
            for version, packets in counts.items():
                failure_mass = cache[1][version - 1].get(edge.description)
                if failure_mass is None:
                    raise ValueError("selected edge is absent from the fault plan")
                weighted += packets * failure_mass
            rates[edge.description] = weighted / (total * 1000000000000)
    observations = feedback_observations(feedback, path)
    sampled = {edge: osmd.calculate_observed_loss(sm, value) for edge, value in observations.items()}
    oracle = {edge: osmd.calculate_observed_loss(sm, value) for edge, value in rates.items()}
    return dict(fault_version_packet_counts=counts, oracle_failure_rates=rates,
                sampled_losses=sampled, oracle_losses=oracle)
