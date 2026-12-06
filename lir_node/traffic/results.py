"""将普通收发结果写为 JSON 文件。

调用关系：
    测量收发器及协议适配器 → write_result；MAB 批次和 regret 结果由 learning.results 独立负责。
"""
import json
import os
import time
from config.validation import validate_name

def write_result(name, role, result):
    """按实验名和角色确定输出路径，写入临时 JSON 后原子替换目标文件，返回目标路径。"""
    validate_name(name)
    if not name:
        name = f"{result['transport'].lower()}_{int(time.time() * 1000)}"
    layer = result.get("network_layer")
    base = os.getenv("TRAFFIC_RESULT_DIR", "/result")
    directory = os.path.join(base, layer.lower()) if layer in ("SRV6", "IPV6") else base
    os.makedirs(directory, exist_ok=True)
    target = f"{directory}/{name}.{role}.json"
    # 同一实验不会共享角色文件；临时文件避免失败时留下截断 JSON。
    temporary = target + ".tmp"
    with open(temporary, "w", encoding="utf-8") as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
        output.write("\n")
    os.replace(temporary, target)
    return target
