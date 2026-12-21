# The primitive is stdlib-only, so this is a Python runtime and four files.
# No build step, no dependencies, no package manager at runtime.
#
# Pinned to a digest, not a floating tag: python:3.13-alpine is repointed at
# every patch release, so without this a rebuild could change the interpreter
# under a server nobody has touched. 3.13.18 at the time of pinning.
# To move it on: podman pull docker.io/library/python:3.13-alpine, then
#   podman image inspect docker.io/library/python:3.13-alpine --format '{{.Digest}}'
FROM docker.io/library/python:3.13-alpine@sha256:b47659d21a60135f52f162f9a9234784dcef99bdbaf6cd57c8486bfd0eddb29d

# Run as a non-root user. The server writes nothing: no volumes, no state.
RUN adduser -D -u 1000 napster
WORKDIR /app
COPY napster_primitive.py serve.py backend.py mp3info.py /app/
USER napster

# 8888 protocol, 8875 metaserver (first contact), 6700 peer data.
EXPOSE 8888 8875 6700
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python3", "/app/serve.py"]
