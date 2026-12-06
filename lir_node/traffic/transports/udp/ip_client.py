"""保留普通 IP/SRv6 UDP 的交互式发送入口。

调用关系：
    udp_client → UdpIpClient.start → create_socket/send_data → traffic.patterns。
"""
import socket
from PyInquirer import prompt
from api.cli import questions as qm
from traffic import patterns as sm
from traffic.models import client as cdim
from traffic.models.client import ClientDetailedInfo
from common import types as tm


class UdpIpClient:
    """普通 IP/SRv6 UDP 的交互式配置与发送协调器。"""
    def __init__(self, client_detailed_info: cdim.ClientDetailedInfo):
        """保存客户端参数并初始化目的地址、发送模式及套接字列表。"""
        self.socket = None
        self.selected_destination_ip = None
        self.number_of_processes = None
        self.transmission_pattern = None
        self.destination_port = None
        self.sockets = []
        self.client_detailed_info = client_detailed_info

    def create_socket(self):
        """按 IP 或 SRv6 网络层创建 IPv4 或 IPv6 UDP 套接字。"""
        if self.client_detailed_info.selected_network_layer == tm.NetworkLayer.IP:
            udp_ip_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        elif self.client_detailed_info.selected_network_layer == tm.NetworkLayer.SRV6:
            udp_ip_socket = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        else:
            raise Exception("unsupported network layer")
        return udp_ip_socket

    @classmethod
    def get_number_of_processes(cls, number_of_processes: int = -1):
        """返回指定发送进程数；未指定时从交互输入读取。"""
        if -1 == number_of_processes:
            question_for_processes = qm.QUESTION_FOR_NUMBER_OF_PROCESSES
            number_of_processes = int(prompt(question_for_processes)["processes"])
            return number_of_processes
        else:
            return number_of_processes

    @classmethod
    def get_destination_ip(cls, client_detailed_info: ClientDetailedInfo, destination_name: str = "") -> str:
        """将指定或交互选择的节点名称解析为当前协议对应的目的地址。"""
        if "" == destination_name:
            if client_detailed_info.selected_network_layer == tm.NetworkLayer.IP:
                question_for_destination_node = qm.QUESTION_FOR_DESTINATION
                question_for_destination_node[0]["choices"] = list(client_detailed_info.name_to_first_ipv4_mapping.keys())
                selected_destination_name = prompt(question_for_destination_node)["destination"]
                selected_destination_ip = client_detailed_info.name_to_first_ipv4_mapping[
                    selected_destination_name]
            elif client_detailed_info.selected_network_layer == tm.NetworkLayer.SRV6:
                question_for_destination_node = qm.QUESTION_FOR_DESTINATION
                question_for_destination_node[0]["choices"] = list(client_detailed_info.name_to_first_ipv6_mapping.keys())
                selected_destination_name = prompt(question_for_destination_node)["destination"]
                selected_destination_ip = client_detailed_info.name_to_srv6_dest_ip_mapping[
                    selected_destination_name]
            else:
                raise Exception("unsupported network layer")
        else:
            if client_detailed_info.selected_network_layer == tm.NetworkLayer.IP:
                selected_destination_ip = client_detailed_info.name_to_first_ipv4_mapping[
                    destination_name]
                selected_destination_name = destination_name
            elif client_detailed_info.selected_network_layer == tm.NetworkLayer.SRV6:
                selected_destination_ip = client_detailed_info.name_to_srv6_dest_ip_mapping[
                    destination_name]
                selected_destination_name = destination_name
            else:
                raise Exception("unsupported network layer")
        print(f"目的节点 {selected_destination_name} 的地址: {selected_destination_ip}")
        return selected_destination_ip

    def send_data(self):
        """按单次、批次或持续发送模式调用 traffic.patterns 中的对应实现。

        内部协作：
            `traffic.patterns.send_in_single`
            `traffic.patterns.send_in_batch`
            `traffic.patterns.send_for_duration`
        """
        if self.transmission_pattern == tm.TransmissionType.SINGLE:  # 传输模式为一个个的发送
            sm.send_in_single(socket_tmp=self.socket,
                              dest_ip=self.selected_destination_ip,
                              dest_port=self.destination_port,
                              content=self.client_detailed_info.content)
        elif self.transmission_pattern == tm.TransmissionType.BATCH:  # 如果传输模式为一批批的发送
            sm.send_in_batch(socket_tmp=self.socket,
                             dest_ip=self.selected_destination_ip,
                             dest_port=self.destination_port,
                             batch_size=self.client_detailed_info.batch_size,
                             message_size=self.client_detailed_info.message_size,
                             interval=self.client_detailed_info.interval)
        elif self.transmission_pattern == tm.TransmissionType.DURATION:
            sm.send_for_duration(
                dest_ip=self.selected_destination_ip,
                dest_port=self.destination_port,
                number_of_processes=self.number_of_processes,
                sockets=self.sockets,
                buffer_size=self.client_detailed_info.buffer_size,
                duration_seconds=self.client_detailed_info.duration_seconds,
            )
        else:
            raise Exception(f"unsupported transmission pattern {self.transmission_pattern}")

    def start(self):
        """补齐发送参数，创建所需套接字并执行选定发送模式。

        内部协作：
            `traffic.transports.udp.ip_client.UdpIpClient.send_data`
            `traffic.transports.udp.ip_client.UdpIpClient.get_destination_ip`
            `common.types.TransmissionType.turn_str_into_type`
        """

        # 步骤 1：确定发送进程数。
        self.number_of_processes = self.client_detailed_info.processes if self.client_detailed_info.processes != -1 else int(prompt(qm.QUESTION_FOR_NUMBER_OF_PROCESSES)["processes"])

        # 步骤 2：解析目的节点地址。
        if self.client_detailed_info.destinations is None:
            self.selected_destination_ip = self.get_destination_ip(self.client_detailed_info)
        else:
            self.selected_destination_ip = self.get_destination_ip(self.client_detailed_info, self.client_detailed_info.destinations[0])

        # 步骤 3：选择发送模式。
        self.transmission_pattern = self.client_detailed_info.transmission_pattern if self.client_detailed_info.transmission_pattern != -1 else tm.TransmissionType.turn_str_into_type(prompt(qm.QUESTION_FOR_PACKET_TRANSMISSION_PATTERN)["pattern"])

        # 步骤 4：确定目的端口。
        self.destination_port = self.client_detailed_info.destination_port if self.client_detailed_info.destination_port != -1 else int(prompt(qm.QUESTION_FOR_DESTINATION_PORT)["port"])

        # 步骤 5：创建各发送进程使用的套接字。
        for i in range(self.number_of_processes):
            socket_tmp = self.create_socket()
            self.sockets.append(socket_tmp)

        # 单次或普通批次发送使用第一个套接字。
        self.socket = self.sockets[0]

        # 步骤 6：执行数据发送。
        self.send_data()
