"""按实际学习顺序保留最近 W 次加权损失；不重放反馈、不改变发送与发布顺序。"""
from collections import deque
import math

from learning.results.timing import stage

MAX_WINDOW_SIZE = 60000
VERSION = "window_sum_applied_updates_v1"


def validate_options(mode, size):
    """零长度只属于普通模式；布尔值和非整数不能冒充窗口长度。"""
    if mode not in ("standard", "window_sum"):
        raise ValueError("osmd_mode must be standard or window_sum")
    if type(size) is not int or not 0 <= size <= MAX_WINDOW_SIZE:
        raise ValueError("osmd_window_size must be an integer in 0..60000")
    if (mode == "standard" and size != 0) or (mode == "window_sum" and size == 0):
        raise ValueError("standard requires window size 0; window_sum requires size 1..60000")


class WindowSum:
    """每组实验独占的稀疏贡献队列；初始参考状态固定，学习率已经包含在贡献里。"""
    def __init__(self, arms, size):
        self.arms = tuple(arms)
        self.reference = tuple(arm.log_probability for arm in arms)
        if any(value is None or not math.isfinite(value) for value in self.reference):
            raise ValueError("window reference requires initialized finite log probabilities")
        self.size = size
        self.history = deque()
        self.sums = [0.0] * len(arms)
        self.corrections = [0.0] * len(arms)
        self.updates = self.rebases = 0

    def _add(self, index, value):
        """Neumaier 补偿累计，避免移除大贡献时直接抹掉同窗口的小贡献。"""
        previous = self.sums[index]
        total = previous + value
        self.corrections[index] += ((previous - total) + value if abs(previous) >= abs(value)
                                    else (value - total) + previous)
        self.sums[index] = total

    def _rebase(self):
        """周期性从保留贡献重新求和；不重算损失、学习率或执行历史投影。"""
        values = [[] for _ in self.arms]
        for contribution in self.history:
            for index, value in contribution.items():
                values[index].append(value)
        self.sums = [math.fsum(items) for items in values]
        self.corrections = [0.0] * len(self.arms)
        self.rebases += 1

    def advance(self, contributions):
        """每次调用推进一次，零贡献也占位置；先校验，非有限数不静默截断。"""
        if len(contributions) != len(self.arms) or any(
                not math.isfinite(value) or value < 0 for value in contributions):
            raise ValueError("window contributions must be finite nonnegative update amounts")
        if len(self.history) == self.size:
            for index, value in self.history.popleft().items():
                self._add(index, -value)
        incoming = {index: value for index, value in enumerate(contributions) if value != 0}
        self.history.append(incoming)
        for index, value in incoming.items():
            self._add(index, value)
        self.updates += 1
        totals = [value + correction for value, correction in zip(self.sums, self.corrections)]
        if self.updates % self.size == 0 or any(not math.isfinite(value) or value < 0 for value in totals):
            self._rebase()
            totals = self.sums
        weights = [initial - total for initial, total in zip(self.reference, totals)]
        if any(not math.isfinite(value) for value in weights):
            raise FloatingPointError("window cumulative log weight overflow")
        return weights


def initialize_window(sm, arms):
    """在初始合法分布建立之后捕获参考；只开放自动普通 DAG UDP regret。"""
    params = sm.simulator_params
    mode, size = params.osmd_mode, params.osmd_window_size
    validate_options(mode, size)
    sm.osmd_window = None
    if mode == "standard":
        return
    if (not params.osmd_window_allowed or sm.sim_graph.candidate_flow is not None or
            sm.sim_graph.padded_flow is not None):
        raise ValueError("window_sum requires automatic ordinary-DAG UDP regret; special flow models are unsupported")
    sm.osmd_window = WindowSum(arms, size)


def window_weights(sm, arms, contributions):
    """返回窗口权重；调用方仍使用原投影、概率保护和不可变发布快照。"""
    window = sm.osmd_window
    if window is None or tuple(arms) != window.arms:
        raise RuntimeError("window OSMD state is missing or belongs to another graph")
    with stage(sm, "window_maintenance"):
        return window.advance(contributions)


def policy(sm):
    """在原摘要中标记模式及窗口单位；不把模型发布次数当作学习次数。"""
    params = sm.simulator_params
    result = dict(mode=params.osmd_mode, window_size=params.osmd_window_size)
    if params.osmd_mode == "window_sum":
        window = sm.osmd_window
        result.update(version=VERSION, unit="applied_feedback_updates", order="actual_learning_order",
                      contribution="effective_learning_rate * importance_weighted_loss",
                      reference="initial_projected_log_probability", reduction="sum",
                      occupied=len(window.history) if window else 0,
                      updates=window.updates if window else 0, rebases=window.rebases if window else 0)
    return result
