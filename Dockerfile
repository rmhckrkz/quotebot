FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY quotebot ./quotebot
ENV PORT=3978 FILES_DIR=/tmp/quotebot PYTHONUNBUFFERED=1
EXPOSE 3978
RUN useradd -m bot
USER bot
CMD ["python", "-m", "quotebot.bot.app"]
