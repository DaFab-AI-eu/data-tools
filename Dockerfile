ARG DASI_IMAGE=ghcr.io/dafab-ai-eu/dasi:0.3.3
FROM ${DASI_IMAGE} AS package

USER root

WORKDIR /tmp

COPY ./pydafab ./pydafab

# A package, not an editable install: a runtime that mounts a /tmp of its own over the image's
# (Apptainer by default, Skiff, an emptyDir on Kubernetes) would otherwise hide /tmp/pydafab.
RUN set -ex; \
    pip install -q --no-cache-dir -U pip && \
    cd pydafab && \
    pip install -q /tmp/pydafab


COPY ./copernicus /tools/copernicus

# Index keys up to 64 characters: S1 field keys such as schema-calibration-iw1-vh:application_xml
# overflow FDB's default 32. Only writers need this; each index records its own type for readers.
ENV FDB_INDEX_TYPE=BTreeIndex64

FROM package AS test

RUN pip install -q --no-cache-dir -r /tmp/pydafab/requirements-dev.txt

WORKDIR /tmp/pydafab

CMD ["pytest", "-q", "tests", "/tools/copernicus"]

FROM package AS runtime

WORKDIR /tools
