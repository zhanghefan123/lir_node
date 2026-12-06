"""维护进程内唯一的监听端口就绪集合。

调用关系：
    各接收器绑定或关闭端口时调用 set_ready；HTTP trafficStatus 调用 ready 查询。
"""
import threading

_lock = threading.Lock()
_listeners = set()


def set_ready(transport, ports, ready):
    """在锁保护下批量添加或移除指定协议的就绪端口。"""
    with _lock:
        for port in ports:
            if ready:
                _listeners.add((transport, port))
            else:
                _listeners.discard((transport, port))


def ready(transport, port, processes):
    """检查从指定端口开始的连续进程端口是否全部登记为就绪。"""
    with _lock:
        return all((transport, port + i) in _listeners for i in range(processes))
