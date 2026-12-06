FROM security-runtime:python_build AS wheels

# 先安装依赖，避免修改代码后重复安装
COPY resources/requirements.txt /lir_node/requirements.txt
RUN python -m pip wheel --no-cache-dir --wheel-dir=/wheels \
    -i https://pypi.tuna.tsinghua.edu.cn/simple \
    -r /lir_node/requirements.txt

FROM security-runtime:python_network_runtime
# wheel 只挂载到安装步骤，不作为最终镜像层保存。
RUN --mount=type=bind,from=wheels,source=/wheels,target=/wheels \
    python -m pip install --no-cache-dir --no-index /wheels/*.whl

# 最后复制代码和配置
COPY resources/daemons /etc/frr/daemons
COPY ./lir_node /lir_node

ENTRYPOINT ["python", "/lir_node/start.py", "container"]
