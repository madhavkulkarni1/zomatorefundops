FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . /app
RUN ln -s /app /app/zomato_refund_ops

ENV PYTHONPATH=/app
ENV DATA_DIR=/tmp/data

EXPOSE 8501

CMD sh -c 'python -m streamlit run ui.py --server.port=${PORT:-8501} --server.address=0.0.0.0 --server.headless=true'