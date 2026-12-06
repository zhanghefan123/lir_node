"""查询网络命名空间中的接口索引和流量计数。

调用关系：
    KernelConfigurator 补齐 ifindex；UDP 接收统计读取接口字节增量。
"""
import socket
from typing import List
from config.interfaces import Interface

def get_interfaces_data():
    """读取 /proc/net/dev，返回非回环接口的收发字节、包数和错误计数。"""
    dev = {}
    with open('/proc/net/dev', 'r') as f:
        for line in f:
            if ':' in line:
                line = line.split(':')
                if_name = line[0].strip()
                line = line[1].split()
                if if_name == "lo":
                    continue
                dev[if_name] = {
                    'rx_bytes': int(line[0]),
                    'rx_packets': int(line[1]),
                    'rx_errors': int(line[2]),
                    'rx_dropped': int(line[3]),
                    'rx_fifo': int(line[4]),
                    'rx_frame': int(line[5]),
                    'rx_compressed': int(line[6]),
                    'rx_multicast': int(line[7]),
                    'tx_bytes': int(line[8]),
                    'tx_packets': int(line[9]),
                    'tx_errors': int(line[10]),
                    'tx_dropped': int(line[11]),
                    'tx_fifo': int(line[12]),
                    'tx_collisions': int(line[13]),
                    'tx_carrier': int(line[14]),
                    'tx_compressed': int(line[15])
                }
    return dev


def get_interface_rx_bytes(interface_name: str):
    """返回指定接口当前累计接收字节数。"""
    dev = get_interfaces_data()
    return dev[interface_name]['rx_bytes']


def get_interface_names():
    """返回当前非回环接口名称集合的键视图。"""
    return get_interfaces_data().keys()


def load_lir_interface_ifindexes(lir_interfaces: List[Interface]):
    """查询实际接口索引并就地补齐配置接口对象，返回同一接口列表。"""
    mapping = get_current_interface_to_ifindex_mapping()
    for lir_interface in lir_interfaces:
        lir_interface.ifindex = mapping[lir_interface.interface_name]
    return lir_interfaces


def get_current_interface_to_ifindex_mapping():
    """返回操作系统当前接口名称到 ifindex 的映射。"""
    available_interfaces = socket.if_nameindex()
    return {item[1]: item[0] for item in available_interfaces}
