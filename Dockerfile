FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY app.py batch_export.py library.py providers.py settings.py test_library.py test_chemcrow.py test_catalog.py ./
COPY chemcrow_tools/ chemcrow_tools/
COPY web/ web/

USER 1000:1000
EXPOSE 8765
CMD ["python", "app.py", "web", "--host", "0.0.0.0", "--no-browser"]
