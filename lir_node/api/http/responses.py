"""统一构造 Flask 使用的 JSON 响应内容、状态码和响应头。

调用关系：
    各 HTTP 路由调用 get_json_response_from_map 返回响应三元组。
"""
import json


def get_json_response_from_map(response_in_map, code: int):
    """序列化响应字典，返回 JSON 文本、HTTP 状态码和 JSON 内容类型。"""
    response_json_str = json.dumps(response_in_map)
    headers = {"Content-Type": "application/json"}
    return response_json_str, code, headers
