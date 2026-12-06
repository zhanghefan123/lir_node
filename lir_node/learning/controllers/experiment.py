"""为自动实验组装策略、统一结果记录及可选 regret 采集。

调用关系：
    lifecycle.start → start_real → strategies；结束时封存内存统计；全节点停止后统一导出结果。
"""
import sys
import time

from config import runtime as elm
from common import types as dtm
from learning.models import types as tm
from learning.strategies import fixed_batch as fbm, fixed_batch_path_mab as fbpm, dynamic_batch as dbm
from learning import context as sem
from learning.results.recorder import ResultRecorder


def start_real(sm: sem.Simulator):
    """按配置选择 fixed-batch、dynamic-batch 或 path_mab，并管理结果记录器及 regret 采集生命周期。

    内部协作：
        `learning.results.recorder.ResultRecorder`
        `learning.algorithms.osmd.recalculate_score_and_find_best_path`
        `learning.results.regret.RegretCollector`
    """
    from learning.results.regret import RegretCollector
    from learning.algorithms import osmd as osmd_step
    from traffic.dispatch import protocol

    if protocol(sm.client_detailed_info.transport_protocol) != "UDP":
        raise ValueError("MAB regret and throughput experiments support UDP only")

    output = getattr(sm, "output_directory", f"/configuration/{elm.env_loader.container_name}/output")
    # 吞吐量模式不生成 regret 文件，但仍输出并归档统一批次和学习状态结果。
    from learning.results.summary import begin_memory, export_files
    begin_memory(output)
    sm.output_directory = output
    sm.results = ResultRecorder(sm, path_bandit=elm.env_loader.sec_path_mab_type ==
                               dtm.SecPathMabType.SEC_PATH_MAB_STRATEGY_PATH_BANDIT)
    collector = None
    completed = False
    sm.drain_summary = dict(measurement_seconds=sm.simulator_params.experiment_time_elapsed_ms / 1000,
                            drain_seconds=sm.simulator_params.drain_seconds, measurement_completed=False,
                            feedback_complete=False, sender_queue_drained=False, termination_reason="error")
    unified = getattr(sm.traffic, "auto_prepared", False)
    dynamic = elm.env_loader.sec_path_mab_type == dtm.SecPathMabType.SEC_PATH_MAB_STRATEGY_DYNAMIC_BATCH
    dynamic_udp = dynamic and elm.env_loader.experiment_type == 0
    if dynamic and not unified and getattr(sm, "run_id", None) and not getattr(sm, "dynamic_sender_prepared", False):
        raise RuntimeError("prepareMabSender is required before starting online dynamic-batch")
    if dynamic_udp and not unified and not getattr(sm, "dynamic_sender_prepared", False):
        # 独立调用也必须预备发送进程，不能静默退回相对等待的线程发送器。
        dbm.prepare_dynamic_batch(sm)
    if getattr(sm, "fault_plan", None) is not None and time.monotonic() >= sm.sync_monotonic:
        raise RuntimeError("experiment missed the common kernel fault start; prepare a new run")
    if unified and getattr(sm.traffic, "prepared_epoch", None) is None:
        raise RuntimeError("prepareMabSender is required before starting unified online MAB")
    if unified and time.monotonic() >= sm.sync_monotonic:
        raise RuntimeError("unified online MAB missed its synchronized start; prepare a new run")
    try:
        if elm.env_loader.experiment_type == tm.SecPathMabExperimentType.TYPE_REGRET:
            # 初始快照与故障更新互斥；发送前在内存保存排名，再预分配内核计数存储。
            with sm.regret_oracle_lock:
                best = osmd_step.recalculate_score_and_find_best_path(sm)
                sm.packet_best_path_id = best.path_id
                collector = RegretCollector(sm, output)
                collector.start()
                sm.regret_collector = collector
                sm.result_collector = collector
        elif elm.env_loader.experiment_type != tm.SecPathMabExperimentType.TYPE_THROUGHPUT:
            raise ValueError(f"unsupported experiment_type {elm.env_loader.experiment_type}")
        if (unified or dynamic_udp or getattr(sm, "fault_plan", None) is not None) and time.monotonic() >= sm.sync_monotonic:
            raise RuntimeError("regret collector preparation missed the synchronized start")
        if unified or dynamic_udp:
            sm.traffic.arm()
        # 同步请求携带未来起点；所有策略都禁止在正式起点之前发业务包。
        remaining = getattr(sm, "sync_monotonic", time.monotonic()) - time.monotonic()
        if remaining > 0:
            sm.stop_event.wait(remaining)
        if unified:
            sm.traffic.run()
        elif elm.env_loader.sec_path_mab_type == dtm.SecPathMabType.SEC_PATH_MAB_STRATEGY_FIXED_BATCH:
            fbm.start_fixed_batch(sm)
        elif elm.env_loader.sec_path_mab_type == dtm.SecPathMabType.SEC_PATH_MAB_STRATEGY_DYNAMIC_BATCH:
            dbm.start_dynamic_batch(sm)
        else:
            fbpm.start_fixed_batch_path_mab(sm)
        if sm.stop_event.is_set():
            raise RuntimeError("MAB experiment was interrupted before normal completion")
        completed = True
    finally:
        # 保留原始失败；每个收尾动作独立尝试，避免一个异常跳过剩余内存结果。
        primary_error = sys.exc_info()[1]
        cleanup_errors = []
        if sm.stop_event.is_set():
            sm.drain_summary["termination_reason"] = "error" if collector is not None and collector.errors else "cancelled"

        def cleanup(action):
            nonlocal completed
            try:
                action()
            except Exception as error:
                completed = False
                sm.drain_summary["termination_reason"] = "error"
                cleanup_errors.append(error)

        if sm.traffic is not None:
            cleanup(sm.traffic.close)
        if completed:
            from learning.drain import collect_tail_feedback
            cleanup(lambda: collect_tail_feedback(sm, dynamic=dynamic,
                path_bandit=elm.env_loader.sec_path_mab_type == dtm.SecPathMabType.SEC_PATH_MAB_STRATEGY_PATH_BANDIT))
        if collector is not None and collector.control is not None:
            cleanup(collector.seal)

        def export():
            nonlocal completed
            # 此闭包保留本组内存，只有控制端完成全节点停止屏障后才能调用。
            with export_files(output):
                from learning.results.summary import update_summary
                update_summary(output, "execution", dict(
                    framework="unified_kernel_batches_v1" if unified else "manual_native",
                    statistics_storage="memory_until_global_stop", export_after_stop=True,
                    regret_statistics_enabled=collector is not None,
                    memory_record_limit=getattr(sm, "result_record_limit", None),
                    primary_error=str(primary_error) if primary_error is not None else None,
                    cleanup_errors=[str(error) for error in cleanup_errors]))
                if collector is not None and collector.control is not None:
                    cleanup(lambda: collector.finish(completed))
                if unified:
                    cleanup(lambda: sm.traffic.write_summary(output, completed))
                if (dynamic and not unified and getattr(sm, "dynamic_sender_prepared", False)
                        and sm.traffic.dynamic_summary is not None):
                    cleanup(lambda: sm.traffic.write_dynamic_summary(output, completed, collector))
                was_complete = completed
                cleanup(lambda: sm.results.write(output, partial=not completed))
                if was_complete and not completed:
                    cleanup(lambda: sm.results.write(output, partial=True))
            if cleanup_errors:
                raise cleanup_errors[0]

        sm.pending_export = export
        sm.output_directory = output
        if not getattr(sm, "run_id", None):
            # 独立入口无跨节点运行屏障；至少等到统一收尾截止再导出。
            remaining = sm.drain_deadline() - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            export()
            from learning.results.summary import release_memory
            release_memory(output)
            sm.pending_export = None
        if cleanup_errors:
            if primary_error is None:
                raise cleanup_errors[0]
            sm.cleanup_errors = [str(error) for error in cleanup_errors]
