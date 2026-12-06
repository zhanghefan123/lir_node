"""按本批上游 ACK 成功比例缩放段学习率；不读取历史或查询内核。"""


def validate_learning_rate_mode(mode):
    if mode not in ("constant", "upstream_feedback_ratio"):
        raise ValueError("learning_rate_mode must be constant or upstream_feedback_ratio")
    return mode


def feedback_learning_rates(params, path, expected, received):
    """返回所选路径逐段学习率；None 表示沿用固定学习率。

    数组位置 i 是段 i 下游采样点，所以段 i 的上游计数来自 i-1。
    无本段采样或上游有效反馈时取零；缺席路径的段由更新器按零处理。
    """
    mode = validate_learning_rate_mode(getattr(params, "learning_rate_mode", "constant"))
    if mode == "constant":
        return None
    path.validate_feedback(expected, received)
    if any(type(m) is not int or type(y) is not int or not 0 <= y <= m
           for m, y in zip(expected, received)):
        raise ValueError("invalid ACK counts for upstream learning rate")
    rates = {}
    for index, edge in enumerate(path.edges):
        factor = 0.0
        if expected[index] > 0:
            if index == 0:
                factor = 1.0  # 源节点不需要 ACK。
            elif expected[index - 1] > 0:
                factor = received[index - 1] / expected[index - 1]
        rates[edge.description] = params.learning_rate * factor
    return rates
