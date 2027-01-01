FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    HF_HOME=/hf \
    UPLOAD_DIR=/data/uploads \
    CHROMA_PATH=/data/chroma

# CPU-only PyTorch first (the default wheel pulls ~2 GB of CUDA libraries that are not needed)
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 5000
# ONE worker: the embedding model, ChromaDB and the live rooms (who is online, the shared video) live in memory.
# Threads serve many people at once; every open room connection (WebSocket) keeps one thread busy.
CMD ["gunicorn", "-w", "1", "--worker-class", "gthread", "--threads", "100", "-t", "300", "-b", "0.0.0.0:5000", "app:app"]
