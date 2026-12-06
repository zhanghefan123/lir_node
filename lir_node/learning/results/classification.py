"""导出时汇总采样二元标签与同批 Oracle 标签；不参与在线学习。"""


def _binary(value):
    return type(value) in (int, float) and value in (0, 1)


def summarize_classification(batches, applied_feedbacks, *, oracle_tracking, segment_level=False):
    """只比较完整且已应用反馈的批次；缺失标签不能补零或计为正确。"""
    result = dict(
        available=False, reason=None, unit="batch_segment",
        scope="complete_applied_batches", prediction="sampled_losses",
        reference="oracle_losses", positive_label=1, negative_label=0,
        counts=None, rates=None)
    if segment_level:
        result.update(scope='learned_segments_with_final_batch_oracle', prediction='learning_losses')
    if not oracle_tracking:
        result["reason"] = "oracle_tracking_disabled"
        return result

    counts = dict(total_batches=len(batches), included_batches=0,
                  excluded_incomplete_batches=0, excluded_not_applied_batches=0,
                  eligible_segments=0, compared_segments=0,
                  missing_oracle_labels=0, missing_sampled_labels=0, invalid_labels=0,
                  tp=0, tn=0, fp=0, fn=0)
    if segment_level:
        counts['excluded_unlearned_segments'] = 0
    for epoch, batch in batches.items():
        # 两类排除互斥：未发满的批次先归入 incomplete。
        if not batch.get("sampling_complete"):
            counts["excluded_incomplete_batches"] += 1
            continue
        if epoch not in applied_feedbacks:
            counts["excluded_not_applied_batches"] += 1
            continue
        counts["included_batches"] += 1
        sampled = batch.get("learning_losses" if segment_level else "sampled_losses") or {}
        oracle = batch.get("oracle_losses") or {}
        for edge in batch["path_edges"]:
            if segment_level and edge not in sampled:
                counts['excluded_unlearned_segments'] += 1
                continue
            counts["eligible_segments"] += 1
            truth, predicted = oracle.get(edge), sampled.get(edge)
            if truth is None:
                counts["missing_oracle_labels"] += 1
            elif not _binary(truth):
                counts["invalid_labels"] += 1
            elif predicted is None:
                counts["missing_sampled_labels"] += 1
            elif not _binary(predicted):
                counts["invalid_labels"] += 1
            else:
                counts["compared_segments"] += 1
                key = ("tp" if predicted == 1 else "fn") if truth == 1 else (
                    "fp" if predicted == 1 else "tn")
                counts[key] += 1

    counts["errors"] = counts["fp"] + counts["fn"]
    counts["correct"] = counts["tp"] + counts["tn"]
    # normal / bad 的分母只包括有双方有效标签的段，覆盖缺口在上方单列。
    counts["normal"] = counts["tn"] + counts["fp"]
    counts["bad"] = counts["tp"] + counts["fn"]

    def ratio(numerator, denominator):
        return numerator / denominator if denominator else None

    result.update(
        available=counts["compared_segments"] > 0,
        reason=None if counts["compared_segments"] else "no_comparable_labels",
        counts=counts,
        rates=dict(error_rate=ratio(counts["errors"], counts["compared_segments"]),
                   false_positive_rate=ratio(counts["fp"], counts["normal"]),
                   false_negative_rate=ratio(counts["fn"], counts["bad"]),
                   comparison_coverage=ratio(counts["compared_segments"], counts["eligible_segments"])))
    return result
