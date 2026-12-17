FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ARG TAMP_BACKEND_VERSION
ENV TAMP_BACKEND_VERSION=$TAMP_BACKEND_VERSION
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
RUN useradd --create-home --uid 10001 tamp && mkdir -p /app/storage/uploads && chown -R tamp:tamp /app
COPY --chown=tamp:tamp . .
RUN chmod +x /app/docker-entrypoint.sh
USER tamp
EXPOSE 5000
CMD ["/app/docker-entrypoint.sh"]
