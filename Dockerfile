FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PAPER_JOURNAL=/app/data/paper.jsonl \
    WALT_TOKEN_FILE=/app/data/walt_oauth.json

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY walt_bot ./walt_bot

# bothost сохраняет data/ между пересборками; каталог должен быть записываемым,
# потому что контейнер может стартовать не от root
RUN mkdir -p /app/data && chmod 0777 /app/data

CMD ["python", "-m", "walt_bot.bot"]
