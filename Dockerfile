FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv
COPY requirements.txt .
# pinned, hash-free lock generated from requirements.in (see the header of that file)
RUN pip install -r requirements.txt
COPY app ./app
COPY migrations ./migrations
RUN useradd -r -u 10001 management
USER management
ENV HOST=0.0.0.0 PORT=8080
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:8080/api/health',timeout=2)"
CMD ["python", "-m", "app"]
