#!/usr/bin/env bash
# prepare 在联网机运行；build/push 由 loan-assistant 的 runner 调用。
set -euo pipefail
umask 077

DEFAULT_RP=10.208.11.33/agents/shb
DEFAULT_BASE=10.208.11.33/k8s/kylinv10sp3-python312-ssh:latest
fail() { printf '错误：%s\n' "$*" >&2; exit 1; }
valid_tag() { [[ "$1" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]]; }
valid_rp() { [[ "$1" =~ ^[a-z0-9][a-z0-9._:-]*(/[a-z0-9][a-z0-9._-]*)+$ ]]; }

prepare() (
    local root tag rp wheels
    root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
    tag=$(date +%Y%m%d%H%M%S)
    rp=$DEFAULT_RP
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --tag) [[ $# -ge 2 ]] || fail '--tag 缺少值'; tag=$2 ;;
            --rp) [[ $# -ge 2 ]] || fail '--rp 缺少值'; rp=$2 ;;
            *) fail "未知参数：$1" ;;
        esac
        shift 2
    done
    valid_tag "$tag" || fail '发布 tag 无效'
    valid_rp "$rp" || fail '仓库前缀无效，例如 10.240.24.11/agents/shb'
    wheels=$(mktemp -d "${TMPDIR:-/tmp}/material-checklist-wheels.XXXXXX")
    trap 'rm -rf -- "$wheels"' EXIT
    local pip_args=(download -r "$root/gateway/requirements.txt"
        --only-binary=:all: --python-version 3.12 --implementation cp --abi cp312
        --platform manylinux_2_28_x86_64 --platform manylinux2014_x86_64
        --platform manylinux_2_17_x86_64 --platform linux_x86_64 --dest "$wheels")
    python3 -m pip "${pip_args[@]}"
    python3 -m pip "${pip_args[@]}" --no-index --find-links "$wheels"
    python3 -B "$root/tools/build_k8s_delivery.py" --prepare-bank-release \
        --version "$tag" --rp "$rp" --wheelhouse "$wheels"
)

read_manifest() {
    local manifest=$1
    grep -qx 'format=bank-release-v2' "$manifest" &&
        grep -qx 'kind=prep' "$manifest" &&
        grep -qx 'services=material-checklist' "$manifest" ||
        fail '材料清单发布清单无效'
    tag=$(sed -n 's/^tag=//p' "$manifest")
    rp=$(sed -n 's/^rp=//p' "$manifest")
    valid_tag "$tag" && valid_rp "$rp" || fail '发布 tag 或仓库前缀无效'
    image="$rp/material-checklist-dify:$tag"
}

build_release() (
    local payload=$1 prep_hash=$2 work_dir=$3 payload_hash=$5
    local tag rp image record stage context image_id base arch
    [[ -z "$4" ]] || fail '材料清单准备包无附加镜像'
    [[ "$prep_hash" =~ ^[a-fA-F0-9]{64}$ && "$payload_hash" =~ ^[a-fA-F0-9]{64}$ ]] ||
        fail '准备包哈希无效'
    read_manifest "$payload/manifest.txt"
    record="$work_dir/builds/$tag"
    if [[ -e "$record" ]]; then
        grep -qx 'services=material-checklist' "$record/manifest.txt" ||
            fail "已有其他服务的 $tag 构建记录，请用 runner configure --work-dir 指定材料清单的工作目录"
    fi
    base=${BANK_BASE:-$DEFAULT_BASE}
    [[ -f "$payload/source.tar" ]] || fail '准备包缺少 source.tar'
    docker info >/dev/null || fail '当前账号无法使用 Docker'
    arch=$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$base" 2>/dev/null) ||
        fail "缺少本机基座 $base，请导入基座或设置 BANK_BASE"
    [[ "$arch" == linux/amd64 ]] || fail "基座需为 linux/amd64，当前为 $arch"
    mkdir -p "$work_dir/builds"
    stage=$(mktemp -d "$work_dir/builds/.material-checklist.XXXXXX")
    trap 'if [[ -d "$stage/previous" && ! -e "$record" ]]; then mv "$stage/previous" "$record"; fi; rm -rf -- "$stage"' EXIT
    tar -xf "$payload/source.tar" -C "$stage"
    context="$stage/source/material-checklist"
    printf '==> 构建 %s，基座 %s\n' "$image" "$base"
    docker build --platform linux/amd64 --pull=false --network=none \
        -f "$context/Dockerfile.bank" --build-arg "BANK_BASE=$base" -t "$image" "$context"
    docker run --rm --network none --platform linux/amd64 --group-add 0 \
        --entrypoint /app/.venv/bin/python "$image" \
        -c 'import ssl, sqlite3, fastapi, httpx, uvicorn; from gateway.main import app; print("材料清单镜像导入检查通过")'
    image_id=$(docker image inspect -f '{{.Id}}' "$image")
    [[ "$image_id" =~ ^sha256:[a-fA-F0-9]{64}$ ]] || fail "镜像 ID 无效：$image"
    mkdir "$stage/record"
    cp "$payload/manifest.txt" "$stage/record/manifest.txt"
    printf '%s\t%s\n' "$image" "$image_id" > "$stage/record/images.txt"
    printf '%s\n' "$prep_hash" > "$stage/record/prep.sha256"
    printf '%s\n' "$payload_hash" > "$stage/record/payload.sha256"
    printf '%s\n' "$base" > "$stage/record/base.txt"
    if [[ -e "$record" ]]; then mv "$record" "$stage/previous"; fi
    mv "$stage/record" "$record"
    printf '==> 本地镜像构建完成：%s\n' "$image"
)

push_release() {
    local record=$1 expected_rp=$2 verify_only=$3 tag rp image recorded_image image_id
    read_manifest "$record/manifest.txt"
    [[ "${record##*/}" == "$tag" && "$rp" == "$expected_rp" ]] ||
        fail '构建记录的 tag 或仓库前缀不一致'
    IFS=$'\t' read -r recorded_image image_id < "$record/images.txt"
    [[ "$recorded_image" == "$image" && "$image_id" =~ ^sha256:[a-fA-F0-9]{64}$ ]] ||
        fail '构建记录的镜像名或镜像 ID 无效'
    [[ "$(docker image inspect -f '{{.Id}}' "$image")" == "$image_id" ]] ||
        fail "本地镜像与构建记录不一致：$image"
    if [[ "$verify_only" == no ]]; then
        docker push "$image"
        printf '==> 镜像推送完成：%s\n' "$image"
    fi
}

phase=${1:-}
case "$phase" in
    prepare) shift; prepare "$@" ;;
    build) [[ $# == 6 ]] || fail '请通过 bank-release-runner.sh build 调用'; shift; build_release "$@" ;;
    push) [[ $# == 4 && ( "$4" == yes || "$4" == no ) ]] || fail '请通过 bank-release-runner.sh publish 调用'; shift; push_release "$@" ;;
    *) fail '用法：bash deploy/k8s/bank-release.sh prepare [--tag TAG] [--rp 仓库前缀]' ;;
esac
