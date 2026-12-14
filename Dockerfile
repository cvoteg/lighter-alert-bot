FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY core.py hedges.py alarm_alerts.py bot.py ./
ENV DATABASE_PATH=/data/bot.sqlite3
CMD ["python", "bot.py"]
