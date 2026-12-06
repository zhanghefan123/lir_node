"""为节点主流程安装进程退出信号处理。

调用关系：
    Starter.main_logic 使用 signal_decorator 包装；信号处理与主流程处于同一进程。
"""
import signal


def signal_decorator(func):
    """返回包装函数，在调用节点主流程前注册退出信号处理器。"""

    def signal_decorated(*args):
        """注册 SIGTERM、SIGINT 退出回调并调用原函数；包装器不传回原函数返回值。"""
        signal.signal(signal.SIGTERM, lambda signum, frame: exit())
        signal.signal(signal.SIGINT, lambda signum, frame: exit())
        func(*args)

    return signal_decorated
