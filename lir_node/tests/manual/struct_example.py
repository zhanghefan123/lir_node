"""展示 Python struct 二进制编码的手动示例。

调用关系：
    仅供显式执行观察编码结果，不参与节点启动或自动测试发现。
"""
import struct

if __name__ == "__main__":
    header_format = "<IQI"
    print(struct.calcsize(header_format))
