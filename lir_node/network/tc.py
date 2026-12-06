"""提供接口令牌桶限速配置工具。

调用关系：
    需要显式限速的调用方使用 setup_tbf_qdisc；该工具会执行系统 tc 命令。
"""
import subprocess
import shlex


def setup_tbf_qdisc(interface="ln1_idx1", rate="4000mbit",
                    burst="500mb", latency="50ms"):
    """为指定接口设置 TBF 队列规则，限制速率、突发容量和排队延迟。"""
    try:
        # 构建tc命令
        cmd = f"tc qdisc add dev {interface} root tbf rate {rate} burst {burst} latency {latency}"

        print(f"执行命令: {cmd}")

        # 安全地执行命令
        result = subprocess.run(
            shlex.split(cmd),
            capture_output=True,
            text=True,
            check=True
        )

        print("TC命令执行成功!")
        print(f"输出: {result.stdout}")
        return True

    except subprocess.CalledProcessError as e:
        print(f"命令执行失败: {e}")
        print(f"错误输出: {e.stderr}")
        return False
    except Exception as e:
        print(f"发生错误: {e}")
        return False


# 使用示例
if __name__ == "__main__":
    setup_tbf_qdisc()
