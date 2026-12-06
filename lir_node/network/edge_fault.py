"""协调自动实验、页面学习和手动边故障的控制所有权。

调用关系：
    HTTP 网络路由与学习控制器调用本模块；实际故障读写通过 KernelConfigurator 完成。
"""
import threading

from config.capabilities import mab_enabled
from config import runtime as elm
from network.kernel import configurator as kcm

_lock = threading.RLock()
_owner = None
_learning_owner = None


def claim_learning(owner):
    """申请指定标识的学习所有权，拒绝与其他活动学习任务冲突。"""
    global _learning_owner
    if elm.env_loader.node_config["node"].get("chainmaker_p2p") == "SEC_PATH_MAB" and owner != "chainmaker-p2p":
        raise ValueError("ChainMaker 正在独占路径学习，不能启动页面或实验学习任务")
    with _lock:
        if _learning_owner is not None:
            raise ValueError("已有路径学习控制器，请先结束当前任务")
        _learning_owner = owner


def release_learning(owner):
    """仅释放与当前登记标识匹配的学习所有权。"""
    global _learning_owner
    with _lock:
        if _learning_owner == owner:
            _learning_owner = None


def start_learning(prepared, running):
    """将指定已准备所有权转换为运行态，拒绝已失效或冲突的启动。"""
    global _learning_owner
    with _lock:
        if _learning_owner != prepared:
            raise ValueError("学习控制器尚未初始化或已经运行")
        _learning_owner = running


def claim(owner):
    """申请自动或手动故障控制权，并检查当前控制模式是否兼容。"""
    global _owner
    if elm.env_loader.node_config["node"].get("chainmaker_p2p") == "SEC_PATH_MAB" and owner != "manual":
        raise ValueError("ChainMaker MAB 使用手动链路配置，不能启动自动故障调度")
    with _lock:
        if _owner not in (None, owner):
            raise ValueError("链路故障已由另一种控制方式接管；请重建拓扑后切换手动配置/自动故障调度")
        _owner = owner


def release_automatic():
    """组间重置已回收故障计划并恢复所有本地边后，撤销自动故障控制权。"""
    global _owner
    with _lock:
        if _owner == "automatic":
            _owner = None


def handle(path, data):
    """按故障接口路径读取能力、申请所有权或读写边故障，返回操作结果。

    内部协作：
        `config.capabilities.mab_enabled`
        `network.edge_fault.claim`
    """
    if not isinstance(data, dict):
        raise ValueError("edge fault request must be an object")
    if not mab_enabled(elm.env_loader.node_config["node"]):
        raise ValueError("节点未启用 SEC_PATH_MAB")
    with _lock:
        if path == "/edgeFaultStatus":
            return {"manual_available": _owner != "automatic"}
        if path == "/claimManualEdgeFault":
            claim("manual")
            return {"manual_available": True}
        loader = kcm.kernel_config_loader
        if loader is None:
            raise ValueError("内核接口尚未就绪")
        edge_id = data.get("edge_id")
        if not isinstance(edge_id, str) or not edge_id:
            raise ValueError("edge_id is required")
        # 先读取真实策略，也保证旧内核在写入前即报错。
        fault = loader.get_edge_fault(edge_id)
        if path == "/setEdgeFault":
            rate = data.get("corrupt_ppm")
            if type(rate) is not int or not 0 <= rate <= 1000000:
                raise ValueError("corrupt_ppm must be an integer in 0..1000000")
            claim("manual")
            # 页面只编辑篡改概率，保留原有主动丢包概率。
            loader.set_edge_fault(edge_id, fault["drop_ppm"], rate)
            fault = loader.get_edge_fault(edge_id)
            if fault["corrupt_ppm"] != rate:
                raise ValueError("链路策略回读与请求不一致，请刷新后重试")
        return {"edge_id": edge_id, "fault": fault, "manual_available": _owner != "automatic"}
