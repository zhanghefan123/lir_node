"""管理 HTTP 自动实验的学习上下文创建和运行入口。

调用关系：
    control.init_osmd_core → init_by_http；control.start_osmd_core → start_by_http → start → experiment.start_real。
"""
from learning.controllers import experiment as rm
from learning import context as sem
from learning.controllers import initialize as ism
from traffic.models import client as cdim


def start(sm: sem.Simulator):
    """执行一次实际学习实验，并在退出时关闭已经创建的学习业务流。"""
    try:
        rm.start_real(sm)
    finally:
        if sm.traffic is not None:
            sm.traffic.close()


def init_by_http(simulator_params: sem.SimulatorParams, client_detailed_info: cdim.ClientDetailedInfo):
    """创建并保存当前 Simulator 实例，然后加载学习图和候选路径。"""
    # 进行  simulator 的创建
    sem.simulator_instance = sem.Simulator(
        simulator_params=simulator_params,
        client_detailed_info=client_detailed_info,
    )
    # simulator 的初始化
    ism.initialize(sem.simulator_instance)


def start_by_http():
    """运行已初始化的全局学习实例；尚未初始化时仅打印提示。"""
    # simulator_instance 的运行
    if sem.simulator_instance is None:
        print("simulator instance is None", flush=True)
    else:
        start(sem.simulator_instance)
