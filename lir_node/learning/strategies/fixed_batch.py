"""固定批次吞吐实验入口；regret 由独立发送器和内核自动切批。

调用关系：
    experiment.start_real → start_fixed_batch → throughput 分支。
"""
from learning.strategies import fixed_batch_normal_throughput as fbntm
from learning import context as sem
from config import runtime as elm
from learning.models.types import SecPathMabExperimentType


def start_fixed_batch(sm: sem.Simulator):
    """根据实验类型选择固定批次循环，拒绝不支持的类型。"""
    if SecPathMabExperimentType.TYPE_REGRET == elm.env_loader.experiment_type:
        raise RuntimeError("fixed regret requires prepareMabSender and KernelBatchTraffic.run()")
    elif SecPathMabExperimentType.TYPE_THROUGHPUT == elm.env_loader.experiment_type:
        fbntm.start_fixed_batch_normal_throughput(sm)
    else:
        raise ValueError(f"unsupported experiment type: {elm.env_loader.experiment_type}")
