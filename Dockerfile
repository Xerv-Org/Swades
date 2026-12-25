FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    bubblewrap \
    git \
    ca-certificates \
    curl \
    openssh-client \
 && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 10001 swades \
 && useradd -u 10001 -g 10001 -m -d /home/swades -s /usr/sbin/nologin swades \
 && mkdir -p /opt/swades /data/engine /data/workspaces /data/state \
 && chown -R swades:swades /data

COPY . /opt/swades
RUN chown -R root:root /opt/swades && chmod -R a-w /opt/swades

USER swades
WORKDIR /data
EXPOSE 6081

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:6081/v1/health || exit 1

ENTRYPOINT ["python3", "-u", "/opt/swades/swades_daemon.py"]
