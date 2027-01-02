# OVCM in a container: the Linux way to run a master or a worker.
# Build:  docker build -t ovcm .        Guide: docs/DOCKER.md
FROM python:3.14-slim

RUN useradd --create-home --uid 1000 ovcm && mkdir /data /shared && chown ovcm /data /shared
WORKDIR /app
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
COPY docker ./docker
COPY examples ./examples
RUN pip install --no-cache-dir . && chmod +x docker/*.sh

USER ovcm
ENV OVCM_HOME=/data
VOLUME ["/data", "/shared"]
EXPOSE 8443
ENTRYPOINT ["ovcm"]
CMD ["--help"]
