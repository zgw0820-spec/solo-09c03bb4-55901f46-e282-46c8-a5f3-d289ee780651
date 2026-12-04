FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /srv

COPY switch/requirements.txt /srv/requirements.txt
RUN pip install --no-cache-dir -r /srv/requirements.txt

# 源码包为 /srv/switch（switch/main.py、switch/snmp_agent.py ...）
COPY switch/ /srv/switch/

# SNMP 161/udp + 控制面 HTTP 8080/tcp
EXPOSE 161/udp 8080/tcp

# 工作目录 /srv，switch 是其中的包，入口 switch.main
CMD ["python", "-m", "switch.main"]
