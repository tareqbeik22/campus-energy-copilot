# Campus Energy Copilot — Production Docker Image (Hugging Face Spaces / Linux VM / Railway / Fly.io)
# Version-agnostic EnergyPlus support: override EP_VERSION & EP_URL at build time for 24.1, 25.1, or 26.1!

FROM ubuntu:22.04

ARG DEBIAN_FRONTEND=noninteractive
ARG EP_VERSION=24.1.0
ARG EP_SHA=9d7789a3ac
ARG EP_URL=https://github.com/NREL/EnergyPlus/releases/download/v${EP_VERSION}/EnergyPlus-${EP_VERSION}-${EP_SHA}-Linux-Ubuntu22.04-x86_64.tar.gz

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    ca-certificates \
    curl \
    libgomp1 \
    libx11-6 \
    && rm -rf /var/lib/apt/lists/*

# Install EnergyPlus into /usr/local/EnergyPlus (supports 24.x / 25.x / 26.x via build args)
RUN mkdir -p /usr/local/EnergyPlus && \
    curl -fsSL "${EP_URL}" -o /tmp/energyplus.tar.gz && \
    tar -xzf /tmp/energyplus.tar.gz --strip-components=1 -C /usr/local/EnergyPlus && \
    rm -f /tmp/energyplus.tar.gz && \
    chmod +x /usr/local/EnergyPlus/energyplus

# Non-root user (required by Hugging Face Spaces and cloud best practices)
RUN useradd -m -u 1000 cecuser
WORKDIR /app

COPY --chown=cecuser:cecuser python ./python
COPY --chown=cecuser:cecuser web ./web
COPY --chown=cecuser:cecuser data ./data
COPY --chown=cecuser:cecuser package_manifest.json ./

ENV ENERGYPLUS_DIR=/usr/local/EnergyPlus \
    HOST=0.0.0.0 \
    PORT=7860 \
    CEC_WORK_DIR=/tmp/cec_web_sessions \
    CEC_MAX_CONCURRENT=2 \
    PYTHONUNBUFFERED=1

USER cecuser
EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:7860/health || exit 1

CMD ["python3", "-B", "python/web_server.py"]
