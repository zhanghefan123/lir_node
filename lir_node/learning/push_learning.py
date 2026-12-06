"""主动反馈的父进程事件循环；接收、账本、学习和发布均有界执行。"""
import time
from types import SimpleNamespace

from learning.sender_bridge import model_snapshot
from learning.strategies.fixed_batch_normal import update_fixed_batch_normal


def run_push_learning(traffic, timing, *, drain=False):
    from learning.strategies.fixed_batch_path_mab import update_fixed_batch_path_mab
    sm, stream = traffic.simulator, traffic.feedback_stream
    segment_level = sm.simulator_params.feedback_update_mode == 'segment_level'
    update = update_fixed_batch_path_mab if traffic.path_bandit else update_fixed_batch_normal
    paths = {path.path_id: path for path in sm.sim_graph.available_paths}
    next_publish = 0.0
    published_state = 0
    next_health_check = 0.0
    dead_since = None
    if not drain:
        with timing.phase('initialize_records'):
            sm.results.initialize()
    while True:
        timing.count('drain_loop_iterations' if drain else 'loop_iterations')
        if sm.stop_event.is_set():
            traffic.stop_event.set()
            raise RuntimeError('feedback push run cancelled')
        with timing.phase('feedback_receive'):
            before = stream.counters['records']
            stream.receive()
            timing.count('drain_feedback_records_retrieved' if drain else 'feedback_records_retrieved',
                         stream.counters['records'] - before)
        with timing.phase('sender_events'):
            if (not traffic.finished or traffic.completed_events != traffic.batch_count or
                    time.monotonic() >= next_health_check):
                traffic.receive_events()
                next_health_check = time.monotonic() + 0.1
        with timing.phase('sender_state'):
            traffic.receive_state()
        timing.observe(sm, stream.records)
        if traffic.failure:
            raise RuntimeError(traffic.failure)
        if traffic.finished and traffic.completed_events == traffic.batch_count:
            if sm.latest_sending_epoch != traffic.complete_batches:
                raise RuntimeError('sender and recorded batches disagree')
            stream.finish()
            if not drain and sm.expired():
                return  # 尾部接收在独立计时阶段完成，不混入原 learning_loop 口径。
        # 在批次边界让出执行；单次更新本身不可抢占，最多 8 批或约 2 ms。
        budget_end = time.monotonic() + 0.002
        for _ in range(8):
            feedback = stream.peek()
            if feedback is None:
                break
            epoch = feedback.epoch_id - sm.epoch_base
            row = sm.results.batches.get(epoch)
            if row is None:
                traffic.next_ledger_query = 0.0
                break  # 先补齐内核实际路径/模型版本，不能猜测发送事实。
            feedback = stream.pop()
            if segment_level:
                from learning.feedback.segment import apply_segment_feedback, finalize_segment_batch
                if hasattr(feedback, 'segment_mask'):
                    with timing.phase('segment_learning'):
                        changed = apply_segment_feedback(sm, feedback, allow_learning=not drain)
                    timing.count('segment_feedback_events')
                    if changed:
                        timing.count('segment_model_updates')
                        break  # 本次就绪段已更新，马上发布，不等待其它段或 5ms。
                else:
                    with timing.phase('feedback_record'):
                        finalize_segment_batch(sm, feedback)
                    timing.count('settled_segment_batches')
                if time.monotonic() >= budget_end:
                    break
                continue
            if traffic.dynamic:
                feedback.number_of_sample_nodes = len(feedback.expected_ack_counts)
                feedback.sending_time_elapsed = row.get("send_elapsed_us", 0)
            if sm.expired() or not row.get('sampling_complete'):
                with timing.phase('feedback_record'):
                    sm.results.receive_feedback(feedback, paths[row['path_id']], epoch, for_learning=False)
                    if epoch in sm.batches.pending:
                        sm.batches.settle(SimpleNamespace(epoch_id=epoch))
                    sm.latest_acks_epoch = epoch
                timing.count('drain_archived_without_learning' if drain else 'archived_without_learning')
            else:
                with timing.phase('feedback_record'):
                    feedbacks = sm.apply_fixed_batch_feedback([feedback])
                previous = sm.results.state_id
                with timing.phase('learning_updates'):
                    update(sm, feedbacks)
                    if not traffic.path_bandit:
                        from learning.feedback.link import trim_model_history
                        trim_model_history(sm)
                timing.count('learned_batches', sm.results.state_id - previous)
                timing.count('archived_without_learning', len(feedbacks) - (sm.results.state_id - previous))
            if time.monotonic() >= budget_end:
                break
        # 整批 fixed/path 最短 5ms；段级每次更新后立即尝试发布；dynamic 提交后授权下一批。
        dirty = sm.results.state_id != published_state
        if dirty and not traffic.finished and not sm.expired() and (segment_level or traffic.dynamic or time.monotonic() >= next_publish):
            with timing.phase('model_snapshot'):
                snapshot = model_snapshot(sm, traffic.path_bandit, sm.results.state_id, sm.results.last_feedback_epoch)
            with timing.phase('model_publish'):
                at = traffic.publish_snapshot(snapshot)
                sm.results.publish_model(snapshot['state_id'], monotonic_at=at)
                timing.count('model_publications')
            published_state = snapshot['state_id']
            next_publish = time.monotonic() + 0.005
            if traffic.dynamic and not sm.expired():
                # 该版本已确认发布、上一批反馈已消费后，才授权内核抽签开启下一批。
                from network.native.control import _command
                _command(traffic.control, f"mab-auto-next {snapshot['state_id']}")
            dirty = False
        if stream.ended and not stream.records:
            if not traffic.finished or len(sm.results.feedbacks) != traffic.batch_count:
                raise RuntimeError('feedback final sequence does not reconcile with batch ledger')
            if stream.confirmed == stream.sequence:
                return
        now = time.monotonic()
        if now >= sm.drain_deadline():
            raise RuntimeError(traffic.diagnostic_error('feedback push drain exceeded shared deadline'))
        if not traffic.sender_finished and not traffic.worker.is_alive():
            dead_since = now if dead_since is None else dead_since
            if now - dead_since > 1:
                raise RuntimeError('sender exited without final counters')
        if stream.peek() is not None:
            # 包括尚待登记的批次：下一轮读取分页账本，不在此忙等内核反馈。
            continue
        wake = [now + 0.01, sm.drain_deadline()]
        if not traffic.finished:
            wake.append(traffic.next_ledger_query)
        if stream.sequence > stream.confirmed:
            wake.append(stream.confirm_at + 0.004)
        if dirty and not sm.expired() and not traffic.finished:
            wake.append(next_publish)
        with timing.phase('event_wait'):
            stream.wait(max(0, min(wake) - now), None if traffic.sender_finished else traffic.commands)
