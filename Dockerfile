FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PYTHONUTF8=1 \
    TM_HOME=/app PORT=8164 TM_PROXY_HOPS=0 DO_NOT_TRACK=1
WORKDIR /app
# dependencies first, over an empty package in another folder, so that a code change does not download them again
COPY requirements.lock pyproject.toml /stub/
RUN mkdir -p /stub/src/totalsmatch && touch /stub/README.md /stub/src/totalsmatch/__init__.py \
    && pip install --no-cache-dir -c /stub/requirements.lock /stub && useradd -u 10001 -m totals
COPY requirements.lock pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps --force-reinstall . && python -c "import totalsmatch.web"
COPY dbt ./dbt
COPY data ./data
COPY evals/results ./evals/results
# the demo's warehouse is made by the real pipeline while the image is built: load, dbt, match, report. The
# run ends with 2, because the demo data has three rows nobody can read; tie-out ends with 0 only when every leg ties
RUN (totals-match --warehouse duckdb:////app/demo/warehouse.duckdb --out /tmp/out run --inbox /app/data/demo || [ $? -eq 2 ]) \
    && totals-match --warehouse duckdb:////app/demo/warehouse.duckdb --out /tmp/out tie-out \
    && chmod -R a+rX /app && rm -rf /tmp/out
ENV TM_WAREHOUSE=duckdb:////app/demo/warehouse.duckdb
USER 10001
EXPOSE 8164
HEALTHCHECK --interval=30s --timeout=3s --start-period=40s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8164/health').status==200 else 1)"
CMD ["sh", "-c", "uvicorn 'totalsmatch.web:create_app' --factory --host 0.0.0.0 --port ${PORT} --no-proxy-headers"]
