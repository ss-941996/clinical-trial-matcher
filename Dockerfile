# The data image is a build input, not a second Railway service.
# Pinned to the bundle in the repository's last recorded hosted smoke test.
ARG TRIAL_INDEX_IMAGE=ghcr.io/ss-941996/clinical-trial-hybrid-index@sha256:cfde60a07c324fb3a707efb990eb88bccb7cb0f1e85194c399342891c72a855b
FROM ${TRIAL_INDEX_IMAGE} AS trial_data

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
    TOKENIZERS_PARALLELISM=false
WORKDIR /app
COPY demo/requirements-retrieval.txt demo/requirements-hybrid.txt ./
RUN pip install --no-cache-dir -r requirements-hybrid.txt \
    && useradd --uid 10001 --create-home matcher
COPY --from=trial_data --chown=10001:10001 /payload/ /opt/trial-bundle/
COPY demo/index-image/seed_hybrid.py /app/verify_bundle.py
RUN python verify_bundle.py --verify-source --source /opt/trial-bundle \
    && chmod -R a-w /opt/trial-bundle
COPY --chown=10001:10001 demo/app ./app
COPY demo/serve.py demo/healthcheck.py ./
USER 10001:10001
ENV TRIAL_PIPELINE=hybrid TRIAL_HYBRID_BUNDLE=/opt/trial-bundle \
    TRIAL_INDEX_PATH=/opt/trial-bundle/bm25.sqlite \
    HOST=0.0.0.0 PORT=8000 MAX_SEARCHES_PER_MINUTE=10
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 CMD ["python", "healthcheck.py"]
CMD ["python", "serve.py"]
