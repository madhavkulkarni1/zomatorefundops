FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . /app/zomato_refund_ops

ENV PYTHONPATH=/app
ENV DATA_DIR=/var/data

EXPOSE 8501

CMD ["streamlit", "run", "zomato_refund_ops/ui.py", "--server.port=8501", "--server.address=0.0.0.0", "--server.headless=true"]