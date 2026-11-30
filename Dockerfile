FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 ARENA_DATA=/data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --system --uid 10001 arena && mkdir /data && chown arena /data
COPY manage.py ./
COPY arena/ ./arena/
USER arena
EXPOSE 8000
CMD ["gunicorn","arena.wsgi:application","--bind","0.0.0.0:8000","--workers","2","--threads","8","--timeout","210","--access-logfile","-"]
