"""选择普通 IP/SRv6 或 native 协议的 UDP 客户端适配器。

调用关系：
    traffic.dispatch → start_client → UdpIpClient 或 UdpOtherClient；适配器负责补齐交互参数。
"""
from traffic.models import client as cdim
from common import types as tm
from traffic.transports.udp import ip_client as uihm
from api.cli import native_client as ulhm


def start_client(client_detailed_info: cdim.ClientDetailedInfo):
    """根据网络层协议创建相应 UDP 客户端适配器并启动发送。"""
    # 如果网络层选择为 ip 或者 srv6
    if client_detailed_info.selected_network_layer == tm.NetworkLayer.IP or client_detailed_info.selected_network_layer == tm.NetworkLayer.SRV6:
        udp_ip_handler = uihm.UdpIpClient(client_detailed_info)
        return udp_ip_handler.start()
    # 如果网络层选择为 lir
    else:
        udp_lir_handler = ulhm.UdpOtherClient(client_detailed_info)
        return udp_lir_handler.start()
