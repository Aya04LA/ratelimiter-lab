FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
RUN useradd --create-home appuser
USER appuser

EXPOSE 8000
# Behind a load balancer, set FORWARDED_ALLOW_IPS to its address so that uvicorn takes the
# client's address from X-Forwarded-For. By default nobody is trusted to send that header.
# Keep idle connections longer than the load balancer does (60 s), so that it never sends a
# request down one that is just being closed.
# No access log: it costs time on every request, and it would keep visitors' addresses.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --no-access-log --timeout-keep-alive 75"]
