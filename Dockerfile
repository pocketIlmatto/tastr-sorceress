# syntax=docker/dockerfile:1
# python:3.12-slim, pinned by digest (multi-arch index: linux/amd64, linux/arm64 and more).
# Dependabot moves the digest (after a cooldown) so OS security fixes arrive.
FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b AS runtime

# The image workflow passes the yt-dlp version it picked on PyPI (empty means the newest), and a
# cutoff time: nothing uploaded to PyPI after it is installed, so yt-dlp's helper libraries get the
# same cooldown as yt-dlp. Empty means no cutoff (local builds).
ARG YT_DLP_VERSION=
ARG UPLOADED_PRIOR_TO=

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

COPY pyproject.toml README.md LICENSE NOTICE /src/
COPY image/requirements.txt /src/image-requirements.txt
COPY tastr_sorceress /src/tastr_sorceress

# yt-dlp[default] brings yt-dlp-ejs (YouTube's JavaScript challenges); deno runs them.
# pip and deno are pinned in image/requirements.txt (pip >= 26 knows --uploaded-prior-to).
# No ffmpeg: audio is kept in the format the site serves it in.
RUN set -eu; \
    case "$YT_DLP_VERSION" in \
      "") ytdlp="yt-dlp[default]" ;; \
      *[!0-9.]*) echo "bad YT_DLP_VERSION" >&2; exit 1 ;; \
      *) ytdlp="yt-dlp[default]==$YT_DLP_VERSION" ;; \
    esac; \
    case "$UPLOADED_PRIOR_TO" in \
      "") cutoff="" ;; \
      *[!0-9TZ:-]*) echo "bad UPLOADED_PRIOR_TO" >&2; exit 1 ;; \
      *) cutoff="--uploaded-prior-to=$UPLOADED_PRIOR_TO" ;; \
    esac; \
    pip install "$(grep '^pip==' /src/image-requirements.txt)"; \
    pip install $cutoff "$ytdlp" -r /src/image-requirements.txt /src; \
    rm -rf /src; \
    deno --version; \
    useradd --system --uid 10001 --user-group --no-create-home --home-dir /nonexistent \
      --shell /usr/sbin/nologin sorceress; \
    mkdir -p /data; \
    chown 10001:10001 /data; \
    chmod 700 /data

# Everything that writes goes to /data (the key only) or /tmp (a tmpfs), so the
# root filesystem can be read-only.
ENV SORCERESS_DATA=/data \
    SORCERESS_TMP=/tmp \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    DENO_DIR=/tmp/.deno \
    DENO_NO_UPDATE_CHECK=1 \
    YTDLP_NO_PLUGINS=1

USER 10001:10001
WORKDIR /tmp
VOLUME ["/data"]

LABEL org.opencontainers.image.title="tastr-sorceress" \
      org.opencontainers.image.description="Fetches audio from music links for your own Tastr account, from your home connection." \
      org.opencontainers.image.licenses="MIT"

ENTRYPOINT ["tastr-sorceress"]
CMD ["run"]


# Checks the image workflow runs on the built image before pushing it; never pushed.
# `smoke`: the installed versions are the ones asked for, as the image's own user.
FROM runtime AS smoke
ARG YT_DLP_VERSION=
COPY --chown=0:0 image/requirements.txt /checks/image-requirements.txt
RUN set -eu; \
    tastr-sorceress --version; \
    python -c 'import sys, yt_dlp.version as v; want = sys.argv[1]; print("yt-dlp", v.__version__); sys.exit(int(bool(want) and v.__version__ != want))' "$YT_DLP_VERSION"; \
    want_deno="$(sed -n 's/^deno==//p' /checks/image-requirements.txt)"; \
    deno --version | head -n1 | grep -q "^deno $want_deno " || { echo "deno is not $want_deno" >&2; exit 1; }; \
    python -c 'import yt_dlp_ejs' ; \
    test "$(id -u)" = 10001

# `test`: the test suite against the package as installed in the image.
FROM smoke AS test
USER root
RUN pip install "pytest>=8"
COPY pyproject.toml README.md /checks/
COPY tests /checks/tests
COPY examples/plugin /checks/examples/plugin
USER 10001:10001
RUN cd /checks && python -m pytest -q -p no:cacheprovider

# The last stage is what a plain `docker build .` makes: the runtime image, without the checks.
FROM runtime
