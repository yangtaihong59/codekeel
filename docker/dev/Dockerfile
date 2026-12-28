# 龙骨开发镜像：Python 环境 + 各语言的官方分析工具，版本全部写死。源码不进镜像，运行时挂到 /workspace。
# 构建：docker build -t codekeel-dev-tools docker/dev   （需要代理时加 --build-arg HTTPS_PROXY=...）
FROM python:3.12.8-slim-bookworm

ARG RUST_VERSION=1.101.0
ARG NODE_VERSION=20.18.1
ARG SCIP_PYTHON_VERSION=0.6.8
ARG LLVM_MAJOR=18
ARG LIBCLANG_VERSION=18.1.1
ARG UID=1000

ENV LANG=C.UTF-8 LC_ALL=C.UTF-8 TZ=UTC

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg git xz-utils procps g++ make cmake \
    && curl -fsSL https://apt.llvm.org/llvm-snapshot.gpg.key | gpg --dearmor -o /usr/share/keyrings/llvm.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/llvm.gpg] https://apt.llvm.org/bookworm/ llvm-toolchain-bookworm-${LLVM_MAJOR} main" \
        > /etc/apt/sources.list.d/llvm.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends "clang-${LLVM_MAJOR}" "clangd-${LLVM_MAJOR}" \
    && rm -rf /var/lib/apt/lists/*

# Rust：rust-analyzer 与 rust-src 必须和编译器同版本，否则经标准库的调用认不出来
ENV RUSTUP_HOME=/opt/rust/rustup
RUN export CARGO_HOME=/opt/rust/cargo \
    && curl -fsSL https://sh.rustup.rs -o /tmp/rustup-init.sh \
    && sh /tmp/rustup-init.sh -y --no-modify-path --profile minimal --default-toolchain "${RUST_VERSION}" \
        --component rust-analyzer,rust-src \
    && rm /tmp/rustup-init.sh

# Python 索引工具 scip-python（基于 Pyright）
RUN curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
        | tar -xJ -C /usr/local --strip-components=1 --exclude='*.md' --exclude=LICENSE \
    && npm install -g "@sourcegraph/scip-python@${SCIP_PYTHON_VERSION}" \
    && npm cache clean --force

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir \
        PyYAML==6.0.5 rustworkx==0.18.1 numpy==2.5.5 "libclang==${LIBCLANG_VERSION}" \
        tree-sitter==0.27.0 tree-sitter-typescript==0.23.2 tree-sitter-cpp==0.23.4 \
        pytest==9.2.0 pytest-xdist==3.9.0 ruff==0.17.8

RUN useradd --uid "${UID}" --create-home --home-dir /home/dev dev \
    && mkdir -p /workspace && chown dev /workspace
ENV HOME=/home/dev CARGO_HOME=/home/dev/.cargo \
    PATH=/opt/venv/bin:/opt/rust/cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
USER dev
WORKDIR /workspace
CMD ["sleep", "infinity"]
