"""采样模式的准入和固定预算；动态共享样本数由内核封口后返回。"""
from common.mab_limits import MAX_SAMPLE_NODES
from typing import List


def calc_uniform_sample_counts(total_packets, num_targets) -> List[int]:
    """Distribute the packet budget uniformly, preserving the original rounding rule."""
    if type(total_packets) is not int or total_packets < 0:
        raise ValueError("total_packets must be a nonnegative integer")
    if type(num_targets) is not int or num_targets < 1:
        raise ValueError("num_targets must be a positive integer")
    counts = [round(total_packets / num_targets)] * num_targets
    difference = total_packets - sum(counts)
    for index in range(abs(difference)):
        counts[index] += 1 if difference > 0 else -1
    return counts


def validate_options(params, *, automatic_fixed, automatic_dynamic=False):
    mode = params.sampling_mode
    if mode not in ("independent", "full_correlated"):
        raise ValueError("sampling_mode must be independent or full_correlated")
    b, full = params.fixed_batch_packets, params.full_correlated_samples_per_batch
    if any(type(v) is not int for v in (b, full)):
        raise ValueError("sampling packet budgets must be integers")
    if mode == "independent":
        if b or full:
            raise ValueError("correlated budgets require a correlated sampling mode")
        return
    if (not (automatic_fixed or automatic_dynamic) or params.feedback_update_mode != "batch_level" or
            params.osmd_mode != "standard" or params.learning_rate_mode != "constant" or
            params.learning_loss_source != "sampled"):
        raise ValueError("correlated sampling requires automatic fixed/dynamic-batch UDP, batch_level, standard, constant and sampled")
    if automatic_dynamic:
        if b or full:
            raise ValueError("dynamic correlated sampling uses ACK thresholds and max_sampling_packets, not fixed B/N quotas")
        if (type(params.min_ack_for_rtt_estimation) is not int or
                not 1 <= params.min_ack_for_rtt_estimation <= 60000):
            raise ValueError("dynamic correlated ACK threshold must be an integer in 1..60000")
        return
    if not 1 <= full <= b <= 60000:
        raise ValueError("correlated sampling requires 1 <= N <= B <= 60000")


def sampled_packets(params, hops):
    if params.sampling_mode == "full_correlated":
        return params.full_correlated_samples_per_batch
    return hops * params.number_of_pkts_per_link_or_batch_size


def batch_packets(params, hops):
    if not 1 <= hops <= MAX_SAMPLE_NODES:
        raise ValueError("unsupported sampling path length")
    if params.sampling_mode == "independent":
        return sampled_packets(params, hops)
    if not 1 <= sampled_packets(params, hops) <= params.fixed_batch_packets <= 60000:
        raise ValueError("sampled packets must fit the business batch budget")
    return params.fixed_batch_packets
