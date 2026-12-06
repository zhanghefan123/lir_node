"""集中校验普通流量和学习任务共用的参数边界。

调用关系：
    HTTP、CLI 和收发实现复用；无效参数统一抛出 ValueError。
"""
import os

def validate_limits(processes, port, timeout):
    """校验并发数、连续端口范围和超时秒数，防止越界或无界任务。"""
    if type(processes) is not int or not 1 <= processes <= 32:
        raise ValueError("processes must be 1..32")
    if type(port) is not int or not 1 <= port <= 65536 - processes:
        raise ValueError("invalid port range")
    if not isinstance(timeout, (int, float)) or not 1 <= timeout <= 120:
        raise ValueError("timeout_seconds must be 1..120")


def validate_name(name):
    """校验实验名可安全用作文件名，拒绝目录、空字节和特殊路径名称。"""
    if not isinstance(name, str) or name != os.path.basename(name) or name in (".", "..") or "\\" in name or "\0" in name:
        raise ValueError("experiment_name must be a filename without directories")


def validate_mtu(mtu):
    """校验 native MTU 为 576 至 1200 字节的整数。"""
    if type(mtu) is not int or not 576 <= mtu <= 1200:
        raise ValueError("native_mtu must be 576..1200")
