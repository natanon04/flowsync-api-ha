FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py accounts.py settings.py login.html ./
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8099", "--no-access-log"]
