#!/usr/bin/env bash
set -euo pipefail

############################################
# 可调参数（按需修改）
############################################
DRIVER_MAJOR="580"
DRIVER_VERSION="580.159.04"
PKG_REV="1ubuntu1"

# CUDA 优先与回退版本（格式：13-0 / 12-8）
CUDA_PREFERRED="13-0"
CUDA_FALLBACK="12-8"

# 本地 fabricmanager deb（存在则优先装本地包）
FM_LOCAL_DEB="/home/qjsys/nvidia-fabricmanager_580.159.04-1ubuntu1_amd64.deb"

# 是否强制清理旧 nvidia 包（1=是，0=否）
PURGE_OLD="${PURGE_OLD:-1}"

############################################
# 基础函数
############################################
log() { echo -e "\n[INFO] $*"; }
warn() { echo -e "\n[WARN] $*"; }
err() { echo -e "\n[ERR ] $*" >&2; }

require_root() {
  if [[ "$(id -u)" -ne 0 ]]; then
    err "请用 root 运行：sudo bash $0"
    exit 1
  fi
}

pkg_ver() {
  # 生成类似 580.159.04-1ubuntu1
  echo "${DRIVER_VERSION}-${PKG_REV}"
}

install_driver_pinned() {
  local v
  v="$(pkg_ver)"

  log "安装驱动与用户态库（锁定版本 ${v}）..."
  apt-get install -y \
    "nvidia-driver-${DRIVER_MAJOR}=${v}" \
    "nvidia-dkms-${DRIVER_MAJOR}=${v}" \
    "libnvidia-compute-${DRIVER_MAJOR}=${v}" \
    "libnvidia-gl-${DRIVER_MAJOR}=${v}" \
    "libnvidia-decode-${DRIVER_MAJOR}=${v}" \
    "libnvidia-encode-${DRIVER_MAJOR}=${v}" \
    "libnvidia-extra-${DRIVER_MAJOR}=${v}" \
    "libnvidia-fbc1-${DRIVER_MAJOR}=${v}" \
    "libnvidia-cfg1-${DRIVER_MAJOR}=${v}" \
    "libnvidia-common-${DRIVER_MAJOR}=${v}" \
    "nvidia-utils-${DRIVER_MAJOR}=${v}" \
    "nvidia-compute-utils-${DRIVER_MAJOR}=${v}" \
    "nvidia-kernel-common-${DRIVER_MAJOR}=${v}" \
    "nvidia-kernel-source-${DRIVER_MAJOR}=${v}" \
    "xserver-xorg-video-nvidia-${DRIVER_MAJOR}=${v}"
}

install_fabricmanager() {
  log "安装 FabricManager..."
  if [[ -f "${FM_LOCAL_DEB}" ]]; then
    log "检测到本地包：${FM_LOCAL_DEB}"
    apt-get install -y "${FM_LOCAL_DEB}" || {
      warn "本地包安装失败，尝试修复依赖后重试..."
      apt-get -f install -y
      apt-get install -y "${FM_LOCAL_DEB}"
    }
  else
    local v
    v="$(pkg_ver)"
    warn "未找到本地 deb，尝试从仓库安装..."
    apt-get install -y "nvidia-fabricmanager-${DRIVER_MAJOR}=${v}" || \
      apt-get install -y "nvidia-fabricmanager-${DRIVER_MAJOR}"
  fi

  systemctl enable nvidia-fabricmanager || true
  systemctl restart nvidia-fabricmanager || true
}

install_cuda_toolkit() {
  log "安装 CUDA Toolkit（优先 ${CUDA_PREFERRED}，回退 ${CUDA_FALLBACK}）..."

  local selected=""
  if apt-cache policy "cuda-toolkit-${CUDA_PREFERRED}" | grep -q "Candidate: " && \
     ! apt-cache policy "cuda-toolkit-${CUDA_PREFERRED}" | grep -q "Candidate: (none)"; then
    selected="${CUDA_PREFERRED}"
  else
    selected="${CUDA_FALLBACK}"
  fi

  apt-get install -y "cuda-toolkit-${selected}"

  local cuda_dir_ver
  cuda_dir_ver="${selected/-/.}"   # 13-0 -> 13.0, 12-8 -> 12.8
  if [[ -d "/usr/local/cuda-${cuda_dir_ver}" ]]; then
    ln -sfn "/usr/local/cuda-${cuda_dir_ver}" /usr/local/cuda
  fi

  log "CUDA 已选择版本: ${selected} (/usr/local/cuda-${cuda_dir_ver})"
}

clean_old_nvidia() {
  log "停止相关服务..."
  systemctl stop nvidia-persistenced || true
  systemctl stop gdm || true
  systemctl stop lightdm || true
  systemctl stop display-manager || true

  log "尝试卸载内核模块..."
  for mod in nvidia_uvm nvidia_drm nvidia_modeset nvidia; do
    rmmod "${mod}" || true
  done

  log "清理旧 DKMS nvidia 版本..."
  dkms status | awk -F'[/:, ]+' '/^nvidia\// {print $2}' | sort -u | while read -r ver; do
    [[ -z "${ver}" ]] && continue
    dkms remove -m nvidia -v "${ver}" --all || true
  done

  log "执行 nvidia-uninstall（若存在）..."
  if command -v nvidia-uninstall >/dev/null 2>&1; then
    nvidia-uninstall --silent || true
  fi

  if [[ "${PURGE_OLD}" == "1" ]]; then
    log "清理旧 apt nvidia 包..."
    apt-get purge -y 'nvidia-*' 'libnvidia-*' || true
    apt-get autoremove -y
    apt-get autoclean -y
  else
    warn "已跳过 purge 旧包（PURGE_OLD=${PURGE_OLD}）"
  fi
}

post_actions() {
  log "安装 nvidia-container-toolkit..."
  apt-get install -y nvidia-container-toolkit

  log "重建 initramfs / depmod..."
  update-initramfs -u
  depmod -a

  log "关键版本信息："
  nvidia-smi || true
  echo "----"
  cat /proc/driver/nvidia/version || true
  echo "----"
  dkms status || true
}

main() {
  require_root

  log "开始：NVIDIA 驱动标准化安装"
  log "目标驱动: ${DRIVER_VERSION}-${PKG_REV}"

  apt-get update
  clean_old_nvidia
  apt-get update

  install_driver_pinned
  install_fabricmanager
  install_cuda_toolkit
  post_actions

  log "安装流程完成。请执行：reboot"
}

main "$@"