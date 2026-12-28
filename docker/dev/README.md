# CodeKeel 开发工具镜像

本目录提供与实测环境一致的固定版本开发镜像，预装 Python 3.12 及各语言官方分析工具（不把仓库源码打进镜像，运行时挂载到 `/workspace`）：

- **Rust**：`rustc` / `cargo` / `rust-analyzer` / `rust-src`（`1.101.0`，工具与标准库源码同版本）
- **Python**：`Node.js 20.18.1` + `@sourcegraph/scip-python 0.6.8`（基于 Pyright）
- **C/C++**：`clang-18`、`clangd-18`、`libclang 18.1.1`、`g++`、`make`、`cmake`
- **龙骨运行与测试依赖**：`PyYAML`、`rustworkx`、`tree-sitter`、`pytest`、`pytest-xdist`、`ruff`

> 说明：`Dockerfile` 当前下载 `linux-x64` 版 Node.js，默认面向 `linux/amd64` 平台。

## 构建

在仓库根目录执行（与本机用户 UID 对齐可避免挂载目录权限问题）：

```bash
docker build \
  --build-arg "UID=$(id -u)" \
  -t codekeel-dev-tools \
  docker/dev
```

网络环境需要代理时追加 `--build-arg HTTPS_PROXY=http://<proxy-host>:<port>`。

## 运行

挂载当前仓库到 `/workspace`，直接通过 `PYTHONPATH=/workspace/src` 运行测试与检查：

```bash
# 跑测试与静态检查
docker run --rm -v "$PWD:/workspace" -e PYTHONPATH=/workspace/src codekeel-dev-tools \
  pytest -q -n 4

docker run --rm -v "$PWD:/workspace" -e PYTHONPATH=/workspace/src codekeel-dev-tools \
  ruff check src tests

# 自检龙骨自身架构边界（索引文件写到容器临时路径，不污染仓库）
docker run --rm -v "$PWD:/workspace" -e PYTHONPATH=/workspace/src codekeel-dev-tools \
  python3 -m codekeel.cli --db-path /tmp/codekeel.db check
```

分析其他仓库时以只读方式挂载目标仓，并把索引放在仓外：

```bash
docker run --rm \
  -v "$PWD:/workspace:ro" \
  -v "/path/to/target-repo:/target:ro" \
  -e PYTHONPATH=/workspace/src \
  codekeel-dev-tools \
  python3 -m codekeel.cli --repo /target --db-path /tmp/target.db check
```
