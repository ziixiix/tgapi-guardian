# Dockerfile — 容器镜像构建：面板运行环境
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py guardian.py guardian_backend.py bot.py guardian_state.py push.py tg_proxy.py sw.js icon.png .
EXPOSE 8000
CMD ["python3", "main.py"]
