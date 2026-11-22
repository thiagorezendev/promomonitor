# Imagem multi-arquitetura (amd64 para a E2.1.Micro, arm64 para a A1).
# Digest fixo: o Dependabot atualiza.
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=America/Sao_Paulo \
    PYTHONPATH=/app/src \
    PROMO_DATA_DIR=/app/data \
    PROMO_CONFIG=/app/config.yaml

WORKDIR /app

# Dependências com versão e hash fixos.
COPY requirements.txt .
RUN pip install --require-hashes -r requirements.txt

COPY src/ src/

# Usuário sem privilégios. O docker-compose sobrescreve UID/GID (APP_UID/APP_GID)
# para casar com o dono da pasta data/ no host.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app/data && chown app:app /app/data && chmod 700 /app/data
USER app

ENTRYPOINT ["python", "-m", "promo_monitor"]
CMD ["--help"]
