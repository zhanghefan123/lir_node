"""提供节点名称数字提取和排序工具。

调用关系：
    traffic.models.client 使用数字序号对目的节点进行自然排序。
"""
import re


def extract(text: str):
    """提取字符串中第一段连续数字并转为整数；找不到数字时打印错误并退出进程。"""
    # 提取第一段连续数字。
    match = re.search(r'\d+', text)
    if match:
        number = int(match.group())  # 结果为 1
        return number
    else:
        print("extract failed")
        exit(-1)


def get_sorted_name_list(mapping_temp):
    """取映射的键并按名称中的数字排序，返回有序名称列表。"""
    # 获取经排序后的名字列表
    name_list = list(mapping_temp.keys())
    name_list.sort(key=lambda x: extract(x))
    return name_list


if __name__ == "__main__":
    mapping = {
        "LirNode-2": 1,
        "LirNode-1": 5,
    }
    node_index = extract("LirNode-1")
    print(get_sorted_name_list(mapping))
