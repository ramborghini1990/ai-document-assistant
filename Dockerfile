FROM python:3.12-slim

# One image for the Streamlit UI, the FastAPI server and the Celery worker (ADR 0006); the command selects the role.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MPLCONFIGDIR=/tmp/matplotlib

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --create-home app

# .dockerignore is an allow list: no secret, database or local data can be copied.
COPY . .

# The only writable places: new named volumes inherit this ownership.
RUN mkdir -p /data /app/chroma_data \
    && chown app:app /data /app/chroma_data

ENV ASSISTANT_DB_PATH=/data/assistant.db \
    JOB_STAGING_DIR=/data/job_staging

USER app

EXPOSE 8000 8501

CMD ["python", "-m", "uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
