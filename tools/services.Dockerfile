# One small image for the stand-in services (bank, vault, key service, witness). Each runs its own app.py, mounted
# read-only. They run as an unprivileged user, and Docker checks that each one answers.
FROM python:3.12-slim
WORKDIR /app
# A build behind a TLS-inspecting proxy can pass its CA as a build secret (id pip_ca); it is not kept in the image.
RUN --mount=type=secret,id=pip_ca \
    if [ -f /run/secrets/pip_ca ]; then export PIP_CERT=/run/secrets/pip_ca; fi; \
    pip install --no-cache-dir \
    fastapi==0.168.4 \
    starlette==1.11.2 \
    uvicorn==0.34.0 \
    "psycopg[binary]==3.2.3" \
    psycopg-pool==3.2.4 \
    cryptography==51.0.1 \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin aegis
COPY healthcheck.py /usr/local/bin/healthcheck.py
USER 10001
HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=20 CMD ["python", "/usr/local/bin/healthcheck.py"]
