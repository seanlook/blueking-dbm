FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    openssh-client sshpass \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY render.py bkrepo.py ansible_runner.py appcache.py app.py ./
ENV MOCK_HOST=0.0.0.0 MOCK_PORT=9000 MOCK_REPO_ROOT=/data/bkrepo MOCK_JOB_LOG_DIR=/tmp/mock_job_logs
RUN mkdir -p /data/bkrepo /tmp/mock_job_logs /app/config

# 默认读取挂载到 /app/config 的 mock_values.json 与 dbm-mock-fixtures.json；
# 也可用 MOCK_VALUES / MOCK_TEMPLATES 指定其它绝对路径。
ENV MOCK_VALUES=/app/config/mock_values.json \
    MOCK_TEMPLATES=/app/config/dbm-mock-fixtures.json

EXPOSE 9000
CMD ["python", "app.py"]
