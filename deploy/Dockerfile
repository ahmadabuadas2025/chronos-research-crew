FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8 \
    CREWAI_DISABLE_TELEMETRY=true OTEL_SDK_DISABLED=true \
    CHRONOS_ATLAS_DIR=/data/atlas ATLAS_SOURCE=github
WORKDIR /app
COPY pyproject.toml ./
COPY chronos_research ./chronos_research
COPY knowledge ./knowledge
COPY evals ./evals
RUN pip install --no-cache-dir -e . && useradd -m lab && chown -R lab /app
ENV CHRONOS_LAB_HOME=/app LESSONS_FILE=/data/lessons.yaml
# Runs, change sets, snapshots and the fetch cache live on the volume mounted at /data.
COPY deploy/start.sh /start.sh
RUN chmod +x /start.sh
USER lab
EXPOSE 8765
CMD ["/start.sh"]
