FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./

ENV ML_CACHE_DIR=/cache
CMD ["python", "-u", "routing.py"]
