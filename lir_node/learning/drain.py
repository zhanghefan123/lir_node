"""测量截止后排空推送并汇总；不保留旧反馈查询入口。"""
import time
from types import SimpleNamespace


def drain_push_feedback(sm, stream):
    """发送队列排空后封口，接收至 END 确认；尾批仅归档。"""
    stream.finish()
    results = sm.results
    paths = {path.path_id: path for path in sm.sim_graph.available_paths}
    while True:
        stream.receive()
        while stream.peek() is not None:
            feedback = stream.pop()
            if results is None:
                continue  # 页面手工任务没有实验归档，但仍需确认和回收反馈。
            epoch = feedback.epoch_id - sm.epoch_base
            row = results.batches.get(epoch)
            if row is None:
                raise RuntimeError("tail feedback has no recorded sending batch")
            if sm.simulator_params.feedback_update_mode == 'segment_level':
                from learning.feedback.segment import apply_segment_feedback, finalize_segment_batch
                if hasattr(feedback, 'segment_mask'):
                    apply_segment_feedback(sm, feedback, allow_learning=False)
                else:
                    finalize_segment_batch(sm, feedback)
                continue
            results.receive_feedback(feedback, paths[row["path_id"]], epoch, for_learning=False)
            if stream.strategy != 1 and epoch in sm.batches.pending:
                sm.batches.settle(SimpleNamespace(epoch_id=epoch))
            sm.latest_acks_epoch = epoch
        if stream.ended and stream.confirmed == stream.sequence:
            if results is not None and len(results.feedbacks) != len(results.batches):
                raise RuntimeError("feedback stream does not reconcile with recorded batches")
            return
        if sm.stop_event.is_set() or time.monotonic() >= sm.drain_deadline():
            raise RuntimeError("feedback push drain cancelled or exceeded deadline")
        stream.wait(min(0.004, max(0, sm.drain_deadline() - time.monotonic())))


def collect_tail_feedback(sm, dynamic=False, path_bandit=False):
    """反馈已由 traffic.close/run_push_learning 排空；这里只汇总最终状态。"""
    from network.kernel import configurator
    from network.native.control import mab_ack_diagnostics
    loader = configurator.kernel_config_loader
    results = sm.results
    unsettled = [epoch for epoch in results.batches if epoch not in results.feedbacks]
    if not dynamic:
        sm.traffic.ack_diagnostics = mab_ack_diagnostics(loader.netlink_client)
    for epoch in unsettled:
        results.batches[epoch]["feedback_status"] = "unsettled_at_drain_deadline"
        results.batches[epoch]["feedback_used_for_learning"] = False
    if not dynamic:
        sm.batches.cancel_remaining()
    sm.drain_summary = dict(
        measurement_seconds=sm.simulator_params.experiment_time_elapsed_ms / 1000,
        drain_seconds=sm.simulator_params.drain_seconds,
        actual_drain_seconds=max(0, time.monotonic() - sm.measurement_deadline()),
        measurement_completed=not sm.stop_event.is_set() and time.monotonic() >= sm.measurement_deadline(),
        feedback_complete=not unsettled, unsettled_feedback_batches=unsettled,
        sender_queue_drained=True,
        recorded_batches=len(results.batches),
        incomplete_sampling_batches=[epoch for epoch, row in results.batches.items() if row.get("sampling_complete") is False],
        termination_reason="cancelled" if sm.stop_event.is_set() else "drain_timeout" if unsettled else "completed")
