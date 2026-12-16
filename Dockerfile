# CHaRM-AI web app. Built and started by docker-compose.yml (see README, Deployment).
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# PyTorch for the CPU only (the default build adds GPU libraries of several GB the server cannot use),
# the same version as in development
RUN pip install torch==2.12.0 --index-url https://download.pytorch.org/whl/cpu

# The other packages, without the evaluation section of requirements.txt (not used on the server)
COPY requirements.txt .
RUN sed '/^# --- Evaluation/,/^$/d' requirements.txt > /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt

COPY src/ src/
COPY scripts/ scripts/

# Run as an ordinary user, not root. The data folders mounted from the server must belong to its
# id, 1000 (see README). The models are downloaded into a volume mounted on its cache folder.
RUN useradd --create-home --uid 1000 app \
 && mkdir -p /home/app/.cache/huggingface \
 && chown -R app:app /home/app/.cache
USER app

CMD ["python", "src/app.py"]
