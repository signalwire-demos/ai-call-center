# AI agents image. All deps come from public PyPI, including the SignalWire
# SDK (`signalwire-sdk`).
FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y \
    gcc \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt .

# Install the CPU build of PyTorch first, from PyTorch's own index. The
# embedding model (sentence-transformers, all-MiniLM-L6-v2) runs on CPU in
# this container; left to PyPI, `sentence-transformers` pulls the default
# CUDA build of torch plus ~3 GB of nvidia-* wheels that are never used.
# With torch already satisfied, the requirements install below leaves it alone.
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8080/health || exit 1

CMD ["python", "main_agent.py"]