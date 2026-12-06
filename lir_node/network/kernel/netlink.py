"""封装与自定义内核模块通信的 Generic Netlink 通道。

调用关系：
    KernelConfigurator、NativeMabTraffic 和 RegretCollector 使用 NetlinkClient；MAB 回复交给 feedback_codec 校验。
"""
from pyroute2.netlink import NLM_F_REQUEST, genlmsg
from pyroute2.netlink.generic import GenericNetlinkSocket
from common import types as tm
import threading

VERSION_NR = 1


class NetlinkMessageFormat(genlmsg):
    """自定义 Generic Netlink 属性名称与编码类型的对应表。"""
    nla_map = (
        ('RLINK_ATTR_UNSPEC', 'none'),
        ('RLINK_ATTR_STR', 'asciiz'),
        ('RLINK_ATTR_DATA', 'cdata'),
        ('RLINK_ATTR_LEN', 'uint32'),
        ('RLINK_ATTR_MAB_VERSION', 'uint32'),
        ('RLINK_ATTR_MAB_STATUS', 'uint32'),
        ('RLINK_ATTR_MAB_STRATEGY', 'uint32'),
        ('RLINK_ATTR_MAB_EPOCH', 'uint32'),
        ('RLINK_ATTR_MAB_REASON', 'uint32'),
        ('RLINK_ATTR_MAB_WAIT_US', 'uint32'),
        ('RLINK_ATTR_MAB_TIMING', 'cdata'),
        ('RLINK_ATTR_MAB_SAMPLING', 'cdata'),
        ('RLINK_ATTR_MAB_ORACLE', 'cdata'),
    )


class NetlinkClient(GenericNetlinkSocket):
    """带请求锁的自定义 Netlink 通道，封装命令收发与反馈解码。"""
    def __init__(self):
        """创建并绑定自定义 Generic Netlink 通道及请求锁。"""
        super().__init__()
        self._request_lock = threading.Lock()
        self.bind("EXMPL_GENL", NetlinkMessageFormat)

    def send_netlink_data_and_retrieve_bytes_and_string(self, data, message_type: int) -> (bytes, str):
        """发送指定命令，并返回内核回复中的二进制数据与说明字符串。"""
        message = NetlinkMessageFormat()
        message["cmd"] = message_type
        message["version"] = VERSION_NR
        message["attrs"] = [("RLINK_ATTR_STR", data)]
        with self._request_lock:
            kernel_response = self.nlm_request(message, self.prid, msg_flags=NLM_F_REQUEST)
        response_data = kernel_response[0]
        attr_data = response_data.get_attr('RLINK_ATTR_DATA')
        attr_str = response_data.get_attr('RLINK_ATTR_STR')
        return attr_data, attr_str

    def publish_mab_policy(self, payload):
        """单请求发布完整分布；响应丢失时不能推断未提交，也不能自动重试。"""
        message = NetlinkMessageFormat()
        message['cmd'] = tm.NetlinkMessageType.CMD_NATIVE_TRANSPORT
        message['version'] = VERSION_NR
        message['attrs'] = [('RLINK_ATTR_STR', 'mab-auto-policy'),
                            ('RLINK_ATTR_DATA', payload), ('RLINK_ATTR_LEN', len(payload))]
        with self._request_lock:
            replies = self.nlm_request(message, self.prid, msg_flags=NLM_F_REQUEST)
        if len(replies) != 1:
            raise RuntimeError("MAB policy expected exactly one Netlink response")
        return replies[0].get_attr('RLINK_ATTR_STR')

    def send_netlink_data_and_retrieve_string(self, data, message_type: int):
        """发送指定命令并返回字符串回复，供配置和控制操作使用。"""
        message = NetlinkMessageFormat()
        message["cmd"] = message_type
        message["version"] = VERSION_NR
        message["attrs"] = [("RLINK_ATTR_STR", data)]
        with self._request_lock:
            kernel_response = self.nlm_request(message, self.prid, msg_flags=NLM_F_REQUEST)
        response_data = kernel_response[0]
        attr_str = response_data.get_attr('RLINK_ATTR_STR')
        return attr_str


if __name__ == "__main__":
    netlink_client = NetlinkClient()
    while True:
        netlink_message_type_str_tmp = input("please input input message type: [1. ECHO] [q or quit to exit]:")
        if "q" == netlink_message_type_str_tmp or "quit" == netlink_message_type_str_tmp:
            break
        else:
            netlink_message_type = tm.NetlinkMessageType.turn_str_into_type(netlink_message_type_str_tmp)
            data_tmp = input("please input message you want to send:")
            netlink_client.send_netlink_data_and_retrieve_string(data_tmp, netlink_message_type)
