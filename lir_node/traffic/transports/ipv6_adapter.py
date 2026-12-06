"""将同步入口的枚举参数适配为共享 IPv6 收发参数。

调用关系：
    traffic.dispatch → 本模块 → traffic.transports.ipv6；复制参数对象，避免改写调用方的枚举字段。
"""
from copy import copy
from common import types as tm
from traffic.transports import ipv6 as shared
from traffic.info import traffic_info
from traffic.transports.ipv6 import route_status


def _adapt(info, server=False):
    """浅复制参数对象，将网络层、IP 版本或发送模式枚举转换为共享引擎使用的字符串。"""
    adapted = copy(info)
    adapted.selected_network_layer = tm.NetworkLayer.turn_type_into_str(info.selected_network_layer)
    if server:
        adapted.selected_ip_version = tm.IpVersion.turn_type_into_str(info.selected_ip_version)
    else:
        adapted.transmission_pattern = tm.TransmissionType.turn_type_into_str(info.transmission_pattern)
    return adapted


def start_client(info):
    """适配客户端参数并调用共享 IPv6/SRv6 发送器。"""
    return shared.start_client(_adapt(info))


def start_server(info):
    """适配服务端参数并调用共享 IPv6/SRv6 接收器。"""
    return shared.start_server(_adapt(info, server=True))
