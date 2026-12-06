"""注册实验初始化、启动、完整故障计划加载和时间同步接口。

调用关系：
    HTTP 请求 → 本模块 → learning.controllers.control；长时间运行的实验在线程池执行。
"""
from learning.controllers.control import init_osmd_core, start_osmd_core
from learning.controllers.control import start_sync_core
import json
from flask import request
from api.http import responses as jrm
from datetime import datetime
from gevent import get_hub
from api.http.application import flask_instance
from learning.controllers import batch_run

@flask_instance.route("/initOsmd", methods=["POST"])
def flask_init_osmd():
    """解析实验参数并创建、初始化学习上下文。"""
    data = json.loads(request.data)

    current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print("格式化时间:", current_time)

    get_hub().threadpool.apply(batch_run.invoke, ("initialize", data, lambda managed: init_osmd_core(data, prepared=managed)))

    response_data = {
        "status": "success"
    }

    return jrm.get_json_response_from_map(response_data, 200)


@flask_instance.route("/startOsmd", methods=["POST"])
def flask_start_osmd():
    """在线程池运行已初始化的学习实验，完成后返回成功响应。"""
    def start_run(data):
        """把预算不足或发送子进程错误原样交给统一错误响应。"""
        return batch_run.start(data, lambda managed: start_osmd_core(managed=managed))
    return _batch_response(start_run)


@flask_instance.route("/startSync", methods=["POST"])
def start_sync():
    """绑定共同时间基准，并将时钟或计划不一致的具体原因返回控制端。"""
    def synchronize(data):
        """在本组状态锁内完成同步，异常交给统一响应层记录。"""
        return batch_run.invoke("synchronize", data, lambda managed: start_sync_core(data))
    return _batch_response(synchronize)


def _batch_response(handler):
    """在线程池执行组间操作，将具体异常返回控制端，完整调用栈写入节点日志。"""
    data = request.get_json()
    if not isinstance(data, dict):
        return jrm.get_json_response_from_map(
            {"status": "error", "message": "MAB run request must be a JSON object"}, 400)
    try:
        result = get_hub().threadpool.apply(handler, (data,))
    except Exception as exc:
        flask_instance.logger.exception("MAB run operation %s failed", handler.__name__)
        return jrm.get_json_response_from_map({
            "status": "error", "operation": handler.__name__,
            "error_type": type(exc).__name__, "message": str(exc),
        }, 500)
    return jrm.get_json_response_from_map({"status": "success", "result": result}, 200)


@flask_instance.route("/prepareMabRun", methods=["POST"])
def prepare_mab_run():
    """准备本组身份和内核轮次；所有节点成功后控制端才初始化算法。"""
    return _batch_response(batch_run.prepare)


@flask_instance.route("/prepareMabSender", methods=["POST"])
def prepare_mab_sender():
    """正式同步前准备首批路径和有限发送器，返回就绪状态。"""
    return _batch_response(batch_run.prepare_sender)


@flask_instance.route("/stopMabRun", methods=["POST"])
def stop_mab_run():
    """等待本组学习、发送和接收工作退出，完成停止屏障。"""
    return _batch_response(batch_run.stop)


@flask_instance.route("/resetMabRun", methods=["POST"])
def reset_mab_run():
    """在停止屏障后撤销映射、恢复故障并释放本组学习资源。"""
    return _batch_response(batch_run.reset)


@flask_instance.route("/mabRunStatus", methods=["POST"])
def mab_run_status():
    """返回轮次身份和状态，供后端核对拓扑能否进入下一组。"""
    return _batch_response(batch_run.status)


@flask_instance.route("/loadMabFaultPlan", methods=["POST"])
def load_mab_fault_plan():
    """完整加载并回读故障计划；加载阶段不启动业务。"""
    return _batch_response(batch_run.load_fault_plan)


@flask_instance.route("/mabFaultPlanStatus", methods=["POST"])
def mab_fault_plan_status():
    """返回计划哈希、加载状态和宿主机内核时钟。"""
    return _batch_response(batch_run.fault_plan_status)


@flask_instance.route("/exportMabRun", methods=["POST"])
def export_mab_run():
    """所有节点停止后统一导出内存结果，运行期间拒绝此操作。"""
    return _batch_response(batch_run.export)
