FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    ca-certificates \
    docker.io \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir -e ".[prod]"

COPY sql ./sql
COPY scripts ./scripts
COPY config ./config
COPY environment ./environment
COPY tasks.jsonl ./tasks.jsonl

EXPOSE 8000

CMD ["uvicorn", "ci_eval.service.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
