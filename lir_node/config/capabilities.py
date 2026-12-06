"""根据节点配置判断协议能力和 TCP 回程方式。

调用关系：
    被配置解析、流量准入和 native 网络准备复用；本模块不读取内核状态。
"""

# 页面单目的测量使用稳定名称（含多路径）；SELiR 快慢版共用编号 7，EPIC L3/L4 共用编号 12。
# 具体版本由拓扑配置决定，不在一次传输中修改内核全局协议参数。
MEASURED_NATIVE_PROTOCOLS = {"LIR": 1, "ICING": 2, "OPT": 3, "SELIR": 7, "EPIC": 12,
                             "ATLAS": 13, "MULTIPATH_SELIR": 14}
MEASURED_MULTIPATH_PROTOCOLS = {"ATLAS", "MULTIPATH_SELIR"}


def tcp_uses_ipv4_return(protocol, transport="TCP"):
    """判断指定业务协议的 TCP 回程是否应走普通 IPv4 路由。"""
    number = MEASURED_NATIVE_PROTOCOLS.get(protocol, {"ATLAS": 13, "MULTIPATH_SELIR": 14}.get(protocol, protocol))
    return transport == "TCP" and number in (2, 3, 7, 12, 13, 14)


def ospf_enabled(node, version):
    """判断节点是否启用指定 OSPF 版本。"""
    return node.get("enable_frr") == "true" and node.get("ospf_version") in (version, "dual")


def lir_enabled(node):
    """判断 LiR 能力是否启用，并兼容未提供独立开关的配置。"""
    # 旧版节点配置使用路径验证开关同时控制这两项能力。
    return node.get("enable_lir", node.get("enable_path_validation", "true")) == "true"


def native_enabled(node):
    """判断节点是否需要启用任一种 native 路径协议。"""
    return lir_enabled(node) or node.get("enable_path_validation", "true") == "true"


def require_native_protocol(node, protocol):
    """检查请求的协议已获节点能力配置允许，否则抛出参数错误。"""
    if protocol == 1:
        if not lir_enabled(node):
            raise ValueError("LiR is disabled for this topology")
    elif node.get("enable_path_validation", "true") != "true":
        raise ValueError("path validation is disabled for this topology")
    if protocol == 16 and not mab_enabled(node):
        raise ValueError("SEC_PATH_MAB is disabled for this topology")


def mab_enabled(node):
    """判断节点是否启用自动实验或按需 MAB 学习能力。"""
    return node.get("enable_sec_path_mab") == "true" or node.get("mab_on_demand") == "true"
