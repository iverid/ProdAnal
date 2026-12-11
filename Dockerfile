FROM python:3.14-slim

ENV MPLBACKEND=Agg \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN python -m pip install --only-binary=:all: -r requirements.txt

COPY pipeline.py churn.ipynb ./

CMD ["python", "pipeline.py"]
