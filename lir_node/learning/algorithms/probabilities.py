"""统一路径探索下限、实际采样分布及发送快照的数值表示。

投影端只混入一次均匀探索质量；采样端做幂等转换，不重复混合。
固定二进制整数质量保证父子进程保存和重建的概率一致。
"""
from bisect import bisect_right
from functools import lru_cache
import math
import random

from learning.algorithms.numerics import EXPLORATION_MASS, SAMPLING_MASS


@lru_cache(maxsize=32)
def _exploration_parameters(path_count):
    """将每路径下限向上取整到采样网格，保证实际概率不低于 gamma/K。"""
    if path_count <= 0:
        raise ValueError("sampling requires at least one candidate path")
    numerator, denominator = EXPLORATION_MASS.as_integer_ratio()
    divisor = denominator * path_count
    mass = (SAMPLING_MASS * numerator + divisor - 1) // divisor
    if mass * path_count > SAMPLING_MASS:
        raise ValueError("candidate path count exceeds sampling precision")
    return mass, numerator, denominator, (denominator - numerator) * path_count


def minimum_mass(path_count):
    """按路径数复用探索网格常量；不缓存随模型变化的权重。"""
    return _exploration_parameters(path_count)[0]


def minimum_probability(path_count):
    """返回可精确保存到 double 快照的每路径有效下限。"""
    return minimum_mass(path_count) / SAMPLING_MASS


def _weight_masses(weights):
    """精确展开非负浮点权重，归一化前不丢弃微小分量。"""
    if not weights or any(not math.isfinite(p) or p < 0 for p in weights):
        raise ValueError("invalid sampling weights")
    ratios = [float(p).as_integer_ratio() for p in weights]
    denominator = max(d for _, d in ratios)
    masses = [n * (denominator // d) for n, d in ratios]
    total = sum(masses)
    if total <= 0:
        raise ValueError("sampling distribution has no positive mass")
    return masses, total


def _quantize(masses, total):
    """在固定整数总质量上同时满足归一化和下限；已生成的分布再次转换不变。

    舍入余量由最大分量吸收；补足下限所需质量只从高于下限的分量扣除。
    """
    floor = minimum_mass(len(masses))
    allocated = [max(floor, SAMPLING_MASS * mass // total) for mass in masses]
    remainder = SAMPLING_MASS - sum(allocated)
    if remainder >= 0:
        allocated[max(range(len(masses)), key=masses.__getitem__)] += remainder
    else:
        excess = -remainder
        for index in sorted(range(len(masses)), key=allocated.__getitem__, reverse=True):
            removed = min(excess, allocated[index] - floor)
            allocated[index] -= removed
            excess -= removed
            if excess == 0:
                break
        if excess:
            raise ValueError("sampling floor is infeasible")
    cumulative, current = [], 0
    for mass in allocated:
        current += mass
        cumulative.append(current)
    return tuple(cumulative), tuple(mass / SAMPLING_MASS for mass in allocated)


@lru_cache(maxsize=32)
def _integer_distribution(weights):
    """缓存最终分布的幂等整数转换；这里不再次混入均匀探索。"""
    return _quantize(*_weight_masses(weights))


def mix_uniform_distribution(weights):
    """投影后执行 q=(1-gamma)*p+gamma/K，返回实际可采样分布。"""
    masses, total = _weight_masses(tuple(weights))
    count = len(masses)
    numerator, denominator = EXPLORATION_MASS.as_integer_ratio()
    mixed = [(denominator - numerator) * count * mass + numerator * total for mass in masses]
    return _quantize(mixed, denominator * count * total)


def mix_uniform(weights):
    return mix_uniform_distribution(weights)[1]


def mix_uniform_sparse_masses(path_count, weights):
    """稀疏流的精确探索整数化，与补零后 mix_uniform 的结果逐位一致。

    零流路径直接取得探索下限，只对非零项展开浮点整数比和执行大整数除法。
    余量分配与扣除仍按原候选索引打破平局，不丢弃微小正流。
    """
    floor, numerator, denominator, multiplier = _exploration_parameters(path_count)
    if any(type(index) is not int or not 0 <= index < path_count or
           not math.isfinite(value) or value < 0 for index, value in weights.items()):
        raise ValueError("invalid sparse sampling weights")
    indices = sorted(index for index, value in weights.items() if value > 0)
    if not indices:
        raise ValueError("sampling distribution has no positive mass")
    ratios = [float(weights[index]).as_integer_ratio() for index in indices]
    scale = max(denominator for _, denominator in ratios)
    masses = [numerator * (scale // denominator) for numerator, denominator in ratios]
    total = sum(masses)
    base = numerator * total
    divisor = denominator * path_count * total
    allocated = [floor] * path_count
    for index, mass in zip(indices, masses):
        allocated[index] = max(floor, SAMPLING_MASS * (multiplier * mass + base) // divisor)
    remainder = SAMPLING_MASS - sum(allocated)
    if remainder >= 0:
        allocated[indices[max(range(len(masses)), key=masses.__getitem__)]] += remainder
    else:
        excess = -remainder
        # 零流项恰好在下限，不能贡献扣除量；忽略它们不影响稳定排序结果。
        for index in sorted(indices, key=allocated.__getitem__, reverse=True):
            removed = min(excess, allocated[index] - floor)
            allocated[index] -= removed
            excess -= removed
            if not excess:
                break
        if excess:
            raise ValueError("sampling floor is infeasible")
    return tuple(allocated)


def quantize_sparse_masses(path_count, weights):
    """近似模式只整数化，不混探索；每条候选路径至少一个整数质量单位。"""
    if type(path_count) is not int or not 1 <= path_count <= SAMPLING_MASS:
        raise ValueError("invalid candidate count for integer sampling")
    if any(type(index) is not int or not 0 <= index < path_count or
           not math.isfinite(value) or value < 0 for index, value in weights.items()):
        raise ValueError("invalid sparse sampling weights")
    indices = sorted(index for index, value in weights.items() if value > 0)
    if not indices:
        raise ValueError("sampling distribution has no positive mass")
    ratios = [float(weights[index]).as_integer_ratio() for index in indices]
    scale = max(denominator for _, denominator in ratios)
    masses = [numerator * (scale // denominator) for numerator, denominator in ratios]
    total = sum(masses)
    allocated = [1] * path_count
    for index, mass in zip(indices, masses):
        allocated[index] = max(1, SAMPLING_MASS * mass // total)
    remainder = SAMPLING_MASS - sum(allocated)
    if remainder >= 0:
        allocated[indices[max(range(len(masses)), key=masses.__getitem__)]] += remainder
    else:
        excess = -remainder
        for index in sorted(indices, key=allocated.__getitem__, reverse=True):
            removed = min(excess, allocated[index] - 1)
            allocated[index] -= removed
            excess -= removed
            if not excess:
                break
        if excess:
            raise ValueError("integer sampling floor is infeasible")
    return tuple(allocated)


def sample_masses(masses):
    """首批直接按已提交质量抽样，避免严格转换再次施加 gamma/K 下限。"""
    target = random.randrange(SAMPLING_MASS)
    cumulative = 0
    for index, mass in enumerate(masses):
        cumulative += mass
        if target < cumulative:
            return index
    raise ValueError("invalid prepared sampling mass")


def from_log_weights_distribution(weights):
    """稳定归一化对数权重再补探索质量；未保护的中间指数允许下溢。"""
    weights = tuple(weights)
    if not weights or any(w is None or not math.isfinite(w) for w in weights):
        raise ValueError("invalid sampling log weights")
    peak = max(weights)
    return mix_uniform_distribution([math.exp(weight - peak) for weight in weights])


def prepare_discrete(weights):
    """预计算只读整数累计质量和实际概率，供独立发送进程在模型切换时调用。"""
    return _integer_distribution(tuple(weights))


def sample_prepared(cumulative):
    """从 prepare_discrete 返回的累计整数质量中抽样，不重复构建分布。"""
    # 整数区间与快照概率共享同一份质量，不依赖浮点累计和。
    return bisect_right(cumulative, random.randrange(cumulative[-1]))


def sample_with_probabilities(weights):
    """返回抽中下标和同一整数分布对应的概率，供发送时的重要性校正使用。"""
    cumulative, probabilities = prepare_discrete(weights)
    return sample_prepared(cumulative), probabilities
