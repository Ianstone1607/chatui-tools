FROM python:3.11-slim
RUN pip install --no-cache-dir requests
COPY agentic_watcher.py /app/agentic_watcher.py
WORKDIR /app
CMD ["python3", "agentic_watcher.py"]
