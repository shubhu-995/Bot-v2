# Dockerfile to run the Blazenodes Discord bot
FROM python:3.11-slim

WORKDIR /app

# System deps for docker client usage (optional)
RUN apt-get update && apt-get install -y gcc libssl-dev build-essential docker.io && rm -rf /var/lib/apt/lists/*

# Copy requirements and install
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy bot code
COPY . .

CMD ["python", "bot.py"]
