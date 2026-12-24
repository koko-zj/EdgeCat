# 备选落点镜像（Back4App Web Deployment / Cloady / ClawCloud Run / Koyeb 等任意 Docker 容器平台）
#
# Render 默认走 scripts 的原生 Python 运行时（deploy_landing_render.py），不用本文件；
# 只有显式 --runtime docker，或在其它平台选「Dockerfile 构建」时才用得到。
#
# 本地构建验证：
#   docker build -t landing .
#   docker run -p 8080:8080 -e TUNNEL_TOKEN=<32位令牌> landing
#   然后打开 http://127.0.0.1:8080/ 应返回 {"ok":true,"service":"tunnel","crypto":"native"}
#
# 端口：默认监听 8080（多数容器平台的默认端口，Back4App 的 Port 栏也填 8080）。
# 平台若通过 PORT 环境变量指定端口，tunnel_server.py 会优先采用它；
# 平台若只暴露固定端口，就在平台环境变量里加 PORT=<端口> 并把端口栏改成同一个值。

FROM python:3.12-slim

WORKDIR /app

# 先装依赖再加代码：改业务文件时这一层仍可复用缓存。
# cryptography 决定 AES-GCM 走 OpenSSL 原生实现还是纯 Python 回退：
# 缺了它 /health 的 crypto 字段会变成 "python"，吞吐从 MB/s 级掉到约 0.8 MB/s。
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PORT=8080 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

EXPOSE 8080

# 不设 --token，让脚本从 TUNNEL_TOKEN 环境变量读取，避免令牌落进镜像层。
# 也不写死 --port：平台注入 PORT 时以平台为准（如 Render 默认 10000），
# 写死端口会导致平台健康检查拨不通、服务一直 502。
# 未注入时由上面的 ENV PORT=8080 兜底。
CMD ["python", "-u", "tunnel_server.py", "--listen", "0.0.0.0"]
