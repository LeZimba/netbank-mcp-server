FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1
ENV MCP_TRANSPORT=stdio
ENV MCP_HOST=0.0.0.0
ENV MCP_PORT=8000

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY netbank_server.py .

RUN mkdir -p /app/logs

RUN useradd -m -u 1000 mcpuser && \
    chown -R mcpuser:mcpuser /app

USER mcpuser

EXPOSE 8000

CMD ["python", "netbank_server.py"]
