#!/usr/bin/env bash
set -euo pipefail

EXPECTED_DRIVER="${EXPECTED_DRIVER:-580.159.04}"
EXPECTED_MAJOR="${EXPECTED_MAJOR:-580}"

pass=0
fail=0

ok()   { echo "[PASS] $*"; pass=$((pass+1)); }
bad()  { echo "[FAIL] $*"; fail=$((fail+1)); }
info() { echo "[INFO] $*"; }

check_cmd() {
  local c="$1"
  if command -v "${c}" >/dev/null 2>&1; then
    ok "命令存在: ${c} -> $(command -v "${c}")"
  else
    bad "命令缺失: ${c}"
  fi
}

info "==== 1) 驱动基础 ===="
if nvidia-smi >/tmp/nvidia_smi.out 2>&1; then
  ok "nvidia-smi 可执行"
else
  bad "nvidia-smi 执行失败"
fi

driver_ver="$(sed -n 's/.*Driver Version: \([0-9.]*\).*/\1/p' /tmp/nvidia_smi.out | head -n1 || true)"
if [[ "${driver_ver}" == "${EXPECTED_DRIVER}" ]]; then
  ok "nvidia-smi Driver Version = ${EXPECTED_DRIVER}"
else
  bad "nvidia-smi Driver Version 异常，当前=${driver_ver:-N/A}，期望=${EXPECTED_DRIVER}"
fi

proc_ver="$(awk '/NVRM version/ {for(i=1;i<=NF;i++) if ($i ~ /^[0-9]+\.[0-9]+\.[0-9]+$/) print $i}' /proc/driver/nvidia/version 2>/dev/null | head -n1 || true)"
if [[ "${proc_ver}" == "${EXPECTED_DRIVER}" ]]; then
  ok "/proc/driver/nvidia/version = ${EXPECTED_DRIVER}"
else
  bad "/proc/driver/nvidia/version 异常，当前=${proc_ver:-N/A}，期望=${EXPECTED_DRIVER}"
fi

if dkms status | grep -q "nvidia/${EXPECTED_DRIVER}"; then
  ok "DKMS 中存在 nvidia/${EXPECTED_DRIVER}"
else
  bad "DKMS 未发现 nvidia/${EXPECTED_DRIVER}"
fi

if dkms status | grep -q "^nvidia/" && ! dkms status | grep -v "nvidia/${EXPECTED_DRIVER}" | grep -q "^nvidia/"; then
  ok "DKMS 无其他 nvidia 残留版本"
else
  bad "DKMS 仍存在其他 nvidia 版本残留"
fi

info "==== 2) 关键包 ===="
pkgs=(
  "nvidia-driver-${EXPECTED_MAJOR}"
  "nvidia-dkms-${EXPECTED_MAJOR}"
  "nvidia-container-toolkit"
)
for p in "${pkgs[@]}"; do
  if dpkg -l | awk '{print $2}' | grep -qx "${p}"; then
    ok "已安装包: ${p}"
  else
    bad "未安装包: ${p}"
  fi
done

if dpkg -l | awk '{print $2}' | grep -qE "^nvidia-fabricmanager-${EXPECTED_MAJOR}$|^nvidia-fabricmanager$"; then
  ok "FabricManager 已安装"
else
  bad "FabricManager 未安装"
fi

info "==== 3) CUDA 工具链 ===="
check_cmd nvcc
if command -v nvcc >/dev/null 2>&1; then
  nvcc_ver="$(nvcc --version | sed -n 's/.*release \([0-9.]*\),.*/\1/p' | head -n1 || true)"
  info "nvcc 版本: ${nvcc_ver:-N/A}"
fi

if [[ -L /usr/local/cuda || -d /usr/local/cuda ]]; then
  ok "/usr/local/cuda 存在"
else
  bad "/usr/local/cuda 不存在"
fi

info "==== 4) NVLink / Fabric ===="
if nvidia-smi nvlink -s >/tmp/nvlink_status.out 2>&1; then
  ok "nvidia-smi nvlink -s 可执行"
else
  bad "nvidia-smi nvlink -s 执行失败"
fi

if systemctl is-active nvidia-fabricmanager >/dev/null 2>&1; then
  ok "nvidia-fabricmanager 服务 active"
else
  bad "nvidia-fabricmanager 服务非 active（某些非 NVSwitch 机型可忽略）"
fi

info "==== 5) 容器工具 ===="
check_cmd nvidia-ctk
if docker info 2>/dev/null | grep -iq "nvidia"; then
  ok "Docker runtime 包含 nvidia"
else
  bad "Docker runtime 未发现 nvidia（请检查 /etc/docker/daemon.json 与 docker 重启）"
fi

echo
echo "========== 验收结果 =========="
echo "PASS: ${pass}"
echo "FAIL: ${fail}"

if [[ "${fail}" -gt 0 ]]; then
  exit 1
fi