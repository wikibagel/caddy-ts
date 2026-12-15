# The primitive is stdlib-only, so this is a Python runtime and two files.
# No build step, no dependencies, no package manager at runtime.
FROM docker.io/library/python:3.13-alpine

# Run as a non-root user. The server writes nothing: no volumes, no state.
RUN adduser -D -u 1000 napster
WORKDIR /app
COPY napster_primitive.py serve.py backend.py mp3info.py /app/
USER napster

# 8888 protocol, 8875 metaserver (first contact), 6700 peer data.
EXPOSE 8888 8875 6700
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python3", "/app/serve.py"]
