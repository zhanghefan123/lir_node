"""全目标共享样本的整批估计；共享计数不重复消费 ACK。"""
from common.mab_limits import MAX_SAMPLE_NODES


def observations(feedback, path):
    nodes = len(path.edges)
    expected, received = feedback.expected_ack_counts, feedback.retrieved_ack_counts
    n, business = feedback.sampled_data_packets, feedback.business_packets
    dynamic = hasattr(feedback, "number_of_sampling_packets")
    # 动态模式最多采样 60000 包，但反馈等待期间的非采样业务仍可继续。
    if dynamic:
        unsampled = feedback.number_of_unsamping_packets
        if (type(unsampled) is not int or not 0 <= unsampled <= 0xffffffff or
                feedback.number_of_sampling_packets != n or business != n + unsampled):
            raise ValueError("dynamic full-correlated data counters mismatch")
    if (not 1 <= nodes <= MAX_SAMPLE_NODES or feedback.number_of_sample_nodes != nodes or
            len(expected) != nodes or len(received) != nodes or
            type(n) is not int or type(business) is not int or not 0 <= n <= 60000 or
            business < n or (not dynamic and business > 60000)):
        raise ValueError("full-correlated path or data counters mismatch")
    if any(type(m) is not int or type(y) is not int or m != n or not 0 <= y <= n
           for m, y in zip(expected, received)):
        raise ValueError("full-correlated targets must share the actual sample count")
    result, rows = {}, []
    for position, edge in enumerate(path.edges):
        upstream = n if position == 0 else received[position - 1]
        downstream = received[position]
        state = "invalid" if downstream > upstream else "unknown" if upstream == 0 else "observed"
        if state == "observed":
            result[edge.description] = 1 - downstream / upstream
        rows.append(dict(segment_position=position, edge_id=edge.description, expected_samples=n,
                         up_slot=None if position == 0 else position - 1, down_slot=position,
                         up_received=upstream, down_received=downstream, state=state,
                         estimated_loss=result.get(edge.description)))
    return result, rows


def export(recorder, output, partial):
    """实验结束后导出；运行期间仅保存逐段汇总到内存。"""
    import csv
    from learning.results.summary import require_export, update_summary
    require_export(output)
    rows = recorder.full_correlated_rows
    columns = ("epoch", "path_id", "segment_position", "edge_id", "expected_samples", "up_slot",
               "down_slot", "up_received", "down_received", "state", "estimated_loss")
    with (output / "full_correlated_feedback.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    update_summary(output, "full_correlated", dict(partial=partial, segments=len(rows),
        business_packet_scope="recorded_batches_only; excludes_between_batch_unassigned_traffic",
        observed_segments=sum(r["state"] == "observed" for r in rows),
        unknown_segments=sum(r["state"] == "unknown" for r in rows),
        invalid_segments=sum(r["state"] == "invalid" for r in rows),
        business_packets=sum(b.get("business_packets", 0) for b in recorder.batches.values()),
        sampled_data_packets=sum(b.get("sample_packets", 0) for b in recorder.batches.values()),
        ack_requests=sum(b.get("ack_requests", 0) for b in recorder.batches.values())))
