FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /srv

COPY app/requirements.txt /srv/requirements.txt
RUN pip install --no-cache-dir -r /srv/requirements.txt

# 源码包为 /srv/app（app/main.py、app/monitor.py ...）
COPY app/ /srv/app/

EXPOSE 8000

# uvicorn 从 /srv 下导入 app 包
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
