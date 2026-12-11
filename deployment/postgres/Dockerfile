# docsgpt-postgres: the official postgres:16-alpine image with the pgvector
# extension, which VECTOR_STORE=pgvector needs. Compose and the Kubernetes
# manifests run it.
#
# Why our own image: upstream publishes pgvector images on Debian only
# (pgvector/pgvector). A data directory written by the Alpine (musl) server and
# read by a Debian (glibc) one sorts text differently, so swapping images under
# an existing volume breaks text indexes until a REINDEX. Staying on the same
# Alpine base keeps every existing Compose volume as it is.
#
# .github/workflows/postgres-image.yml rebuilds and publishes it every week, so
# it picks up Postgres minor releases and Alpine package fixes: the base tag
# floats on purpose and `apk upgrade` runs at build. Bump PGVECTOR_VERSION and
# PGVECTOR_COMMIT together (git ls-remote --tags https://github.com/pgvector/pgvector),
# and the tag in the workflow with them.
FROM postgres:16-alpine

ARG PGVECTOR_VERSION=0.8.7
ARG PGVECTOR_COMMIT=f37c13f68b57d2c3472b2214fbcff699d6d34876

# OPTFLAGS="" builds for the generic CPU rather than the build machine's
# (-march=native), and with_llvm=no skips the JIT bitcode, which needs clang.
# The toolchain is removed in the same layer, so it never reaches the image.
RUN apk upgrade --no-cache \
 && apk add --no-cache --virtual .pgvector-build git build-base \
 && git clone --depth 1 --branch "v${PGVECTOR_VERSION}" https://github.com/pgvector/pgvector.git /tmp/pgvector \
 && test "$(git -C /tmp/pgvector rev-parse HEAD)" = "${PGVECTOR_COMMIT}" \
 && make -C /tmp/pgvector OPTFLAGS="" with_llvm=no \
 && make -C /tmp/pgvector OPTFLAGS="" with_llvm=no install \
 && rm -rf /tmp/pgvector \
 && apk del --no-network .pgvector-build

LABEL org.opencontainers.image.title="DocsGPT Postgres" \
      org.opencontainers.image.description="postgres:16-alpine with the pgvector extension" \
      org.opencontainers.image.source="https://github.com/arc53/DocsGPT" \
      io.docsgpt.pgvector.version="${PGVECTOR_VERSION}"
