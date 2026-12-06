"""段事件只更新一次；完整反馈负责对账与回收，不重复学习。运行期只写内存。"""
import bisect
import csv
import time
from types import SimpleNamespace

from learning.algorithms import osmd
from learning.algorithms.link_feedback import parse_link_feedback
from learning.feedback.link import update_link_model, trim_model_history


def _state(sm):
    if not hasattr(sm, 'segment_feedback'):
        sm.segment_feedback = dict(pending={}, events=[], learned_batches=set(), duplicates=0, completed=0)
    return sm.segment_feedback


def _batch(sm, epoch):
    row = sm.results.batches[epoch]
    if row.get('sampling_complete'):
        return sm.batches.ready(epoch)
    # 自动发送账本登记尾批，但原学习账本只登记完整批次；尾批只能归档。
    path = next(path for path in sm.sim_graph.available_paths if path.path_id == row['path_id'])
    snapshot = sm.traffic.snapshots[row['model_state_id']]
    return SimpleNamespace(path=path, probabilities=snapshot['sending_probabilities'])


def apply_segment_feedback(sm, feedback, *, allow_learning=True):
    """计数均由内核冻结。查发送账本，不能因一段成熟而 settle 整批。"""
    state, results = _state(sm), sm.results
    epoch = feedback.epoch_id - sm.epoch_base
    if epoch in results.feedbacks:
        raise ValueError('segment event after batch finalization')
    batch = _batch(sm, epoch)
    path = batch.path
    path.validate_feedback(feedback.expected_ack_counts, feedback.retrieved_ack_counts,
                           feedback.number_of_sample_nodes)
    item = state['pending'].setdefault(epoch, dict(mask=0, targets={}))
    # 后续事件可以增加迟到计数，但不能更改已冻结的 M/Y、原因和时刻。
    for i, target in enumerate(feedback.targets):
        if not target[2]:
            continue
        frozen = target[:3] + target[4:]
        if i in item['targets'] and item['targets'][i] != frozen:
            raise ValueError('frozen target statistics changed')
        item['targets'][i] = frozen
    mask = feedback.segment_mask & ~item['mask']
    state['duplicates'] += bin(feedback.segment_mask & item['mask']).count('1')
    if not mask:
        return False
    selected = [i for i in range(len(path.edges)) if mask & (1 << i)]
    parsed = parse_link_feedback(path, feedback.expected_ack_counts, feedback.retrieved_ack_counts)
    observations = {path.edges[i].description: parsed[path.edges[i].description]
                    for i in selected if path.edges[i].description in parsed}
    received_at = feedback.received_monotonic
    learn = allow_learning and not sm.expired() and results.batches[epoch].get('sampling_complete', False)
    before = {path.edges[i].description: path.edges[i].explore_probabilities[-1] for i in selected}
    if learn and observations:
        started = time.monotonic()
        update_link_model(sm, observations, batch.probabilities)
        results.update([(epoch, observations)], time.monotonic() - started, segment_update=True)
        trim_model_history(sm)
        state['learned_batches'].add(epoch)
    model = results.state_id if learn and observations else None
    row = results.batches[epoch]
    for i in selected:
        edge, target = path.edges[i], feedback.targets[i]
        upstream = feedback.targets[i-1] if i else None
        observed = observations.get(edge.description)
        learned = model is not None and observed is not None
        label = (osmd.calculate_observed_loss(sm, observed)
                 if observed is not None else None)
        if learned:
            row.setdefault('learning_losses', {})[edge.description] = label
        state['events'].append(dict(epoch=epoch, position=i+1, segment_id=edge.description,
            expected=target[0], received=target[1], upstream_expected=upstream[0] if upstream else None,
            upstream_received=upstream[1] if upstream else None,
            reason=target[2], deadline_monotonic_us=target[5], target_ready_monotonic_us=target[4],
            upstream_ready_monotonic_us=upstream[4] if upstream else None,
            segment_ready_monotonic_us=max(target[4], upstream[4] if upstream else 0),
            received_seconds=results.relative_seconds(received_at),
            status='learned' if learned else 'unobservable' if observed is None else 'archived',
            observed_loss=observed, loss=label, send_probability=batch.probabilities[edge.description],
            probability_before=before[edge.description], probability_after=edge.explore_probabilities[-1],
            state_id=model if learned else None))
    item['mask'] |= mask
    return model is not None


def finalize_segment_batch(sm, feedback):
    """最后一条完整反馈带 Oracle/RTO 诊断，只对账、归档、释放发送快照。"""
    state, results = _state(sm), sm.results
    epoch = feedback.epoch_id - sm.epoch_base
    batch = _batch(sm, epoch)
    item = state['pending'].get(epoch)
    if item is None or item['mask'] != (1 << len(batch.path.edges)) - 1:
        raise ValueError('final feedback arrived before all segment events')
    for i, (expected, received) in enumerate(zip(feedback.expected_ack_counts, feedback.retrieved_ack_counts)):
        if item['targets'][i][:2] != (expected, received):
            raise ValueError('final feedback differs from frozen target counts')
    learned = epoch in state['learned_batches']
    results.receive_feedback(feedback, batch.path, epoch, for_learning=learned)
    if learned:
        results.applied_feedbacks.add(epoch)
    if epoch in sm.batches.pending:
        sm.batches.settle(SimpleNamespace(epoch_id=epoch))
    sm.latest_acks_epoch = epoch
    del state['pending'][epoch]
    state['completed'] += 1


def export_segments(sm, output, partial):
    """只在原结果导出阶段调用；后续版本包含该更新，按首次实际选路关联。"""
    from learning.results.summary import update_summary
    state, results = _state(sm), sm.results
    if not partial and (state['pending'] or state['completed'] != len(results.feedbacks)):
        raise ValueError('segment feedback does not reconcile with batch results')
    sends = sorted(results.batches.values(), key=lambda row: row['epoch'])
    versions = [row['model_state_id'] for row in sends]
    if versions != sorted(versions):
        raise ValueError('sending model versions moved backwards')
    columns = ['epoch', 'position', 'segment_id', 'expected', 'received', 'upstream_expected', 'upstream_received',
        'reason', 'deadline_monotonic_us', 'target_ready_monotonic_us', 'upstream_ready_monotonic_us',
        'segment_ready_monotonic_us', 'received_seconds', 'status', 'observed_loss', 'loss', 'oracle_loss', 'send_probability',
        'probability_before', 'probability_after', 'state_id', 'learned_seconds', 'published_seconds',
        'first_applied_batch_id', 'first_applied_selection_seconds', 'ready_to_selection_ms']
    learned = used = 0
    with (output / 'segment_feedback.csv').open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for event in state['events']:
            row = dict(event)
            row['oracle_loss'] = (results.batches[row['epoch']].get('oracle_losses') or {}).get(row['segment_id'])
            model = row['state_id']
            if model is not None:
                learned += 1
                times = results.model_times[model]
                row.update(learned_seconds=times['model_updated_seconds'],
                           published_seconds=times['model_published_seconds'])
                index = bisect.bisect_left(versions, model)
                if index < len(sends):
                    used += 1
                    first = sends[index]
                    row.update(first_applied_batch_id=first['epoch'],
                        first_applied_selection_seconds=first['selection_at_seconds'],
                        ready_to_selection_ms=(first['selection_at_seconds'] + sm.sync_monotonic -
                                               row['segment_ready_monotonic_us'] / 1e6) * 1000)
            writer.writerow(row)
    update_summary(output, 'segment_feedback', dict(events=len(state['events']), learned_segments=learned,
        segments_used_by_later_batches=used, completed_batches=state['completed'],
        pending_batches=len(state['pending']), duplicate_segments=state['duplicates'],
        late_target_acks=getattr(sm.traffic.feedback_stream, 'kernel_summary', {}).get('late_target_acks'),
        aggregation='one_ready_epoch_mask_per_update', publication='no_fixed_wait',
        classification_scope='learned_segments_with_final_batch_oracle'))
