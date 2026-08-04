FROM python:3.11-slim
RUN pip install --no-cache-dir workspace-mcp
EXPOSE 8000
CMD ["workspace-mcp", "--tool-tier", "core", "--transport", "streamable-http"]
