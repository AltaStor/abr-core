#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${REPO_ROOT}/.venv"
REQUIREMENTS_FILE="${REPO_ROOT}/python/requirements.txt"
MONGODB_CACHE_DIR="${REPO_ROOT}/tools/mongodb"

# Official MongoDB Community archive naming for Debian 12 x64.
# Override MONGODB_VERSION if you want a different release.
MONGODB_VERSION="${MONGODB_VERSION:-8.2.6}"
MONGODB_BASENAME="mongodb-linux-x86_64-debian12-${MONGODB_VERSION}"
MONGODB_ARCHIVE="${MONGODB_BASENAME}.tgz"
MONGODB_URL="https://fastdl.mongodb.org/linux/${MONGODB_ARCHIVE}"

# This repository holds the Python server and CLI only. The C++ data mover
# (abr-vmdk-tool, its VDDK bundle and its vcpkg/crc32c build dependencies)
# lives in the separate abr-vmdk-tools repository and is built there, so none
# of the C++ toolchain is installed here.
APT_PACKAGES=(
  apprise
  ca-certificates
  curl
  git
  python3
  python3-pip
  python3-venv
  tar
)

APT_ONLY_PYTHON_PACKAGES=(
  python3-guestfs
  python3-krb5
)

ALTASTOR_PYTHON_PACKAGES=(
  python3-pypsrp
  python3-krb5
)

run_as_root() {
  if [[ "${EUID}" -eq 0 ]]; then
    "$@"
  else
    require_command sudo
    sudo "$@"
  fi
}

require_command() {
  local cmd="$1"
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Missing required command: ${cmd}" >&2
    exit 1
  fi
}

ensure_writable_directory() {
  local path="$1"
  local label="$2"

  if [[ -e "${path}" && ! -w "${path}" ]]; then
    cat >&2 <<EOF
${label} is not writable by $(id -un):$(id -gn): ${path}
This usually means it was created by another user or with preserved archive ownership.

Fix it with one of these options:
  sudo chown -R "$(id -un):$(id -gn)" "${path}"
  mv "${path}" "${path}.bak"  # preserve the old contents, then rerun this script
EOF
    exit 1
  fi
}

download_file() {
  local url="$1"
  local output="$2"

  if command -v curl >/dev/null 2>&1; then
    curl -fL "${url}" -o "${output}"
    return
  fi

  if command -v wget >/dev/null 2>&1; then
    wget -O "${output}" "${url}"
    return
  fi

  echo "Neither curl nor wget is available for downloading files." >&2
  exit 1
}

require_requirements_file() {
  if [[ ! -f "${REQUIREMENTS_FILE}" ]]; then
    echo "Missing Python dependency file: ${REQUIREMENTS_FILE}" >&2
    exit 1
  fi
}

requirement_names() {
  sed -e 's/#.*//' -e 's/[[:space:]]//g' -e '/^-/d' -e 's/[<>=!~;@[].*//' "${REQUIREMENTS_FILE}" \
    | tr '[:upper:]_' '[:lower:]-' | sed '/^$/d'
}

install_apt_dependencies() {
  local names package debian_packages=()
  require_requirements_file
  names="$(requirement_names)"
  for package in $(sed 's/^/python3-/' <<< "${names}") "${APT_ONLY_PYTHON_PACKAGES[@]}"; do
    if [[ " ${ALTASTOR_PYTHON_PACKAGES[*]} " != *" ${package} "* ]]; then
      debian_packages+=("${package}")
    fi
  done
  export DEBIAN_FRONTEND=noninteractive
  run_as_root apt-get update
  run_as_root apt-get install -y "${APT_PACKAGES[@]}" "${debian_packages[@]}"
  local package missing=()
  for package in "${ALTASTOR_PYTHON_PACKAGES[@]}"; do
    if [[ "$(apt-cache policy "${package}")" =~ Candidate:\ [0-9] ]]; then
      run_as_root apt-get install -y "${package}"
    else
      missing+=("${package}")
    fi
  done
  if [[ ${#missing[@]} -gt 0 ]]; then
    cat <<EOF
${missing[*]}: the server package takes them from the AltaStor APT repository, which is not configured here.
pypsrp then comes from PyPI in the same range, and Hyper-V hosts are signed in to with NTLM instead of Kerberos;
see doc/DeploymentBuildAndScenario.md.
EOF
  fi
}

venv_hides_debian_packages() {
  grep -qx 'include-system-site-packages = true' "${VENV_DIR}/pyvenv.cfg" 2>/dev/null || return 0
  "${VENV_DIR}/bin/python" - <<'PY'
import importlib.metadata
import sys
from pathlib import Path

venv = Path(sys.prefix).resolve()
places = {}
for dist in importlib.metadata.distributions():
    name = dist.metadata["Name"].lower().replace("_", "-")
    where = Path(dist.locate_file("")).resolve()
    places.setdefault(name, set()).add(where == venv or venv in where.parents)
hidden = sorted(name for name, found in places.items() if found == {True, False} and name not in {"pip", "setuptools", "wheel"})
if hidden:
    print("Libraries from PyPI in the virtualenv hide those of Debian: " + ", ".join(hidden))
    sys.exit(0)
sys.exit(1)
PY
}

venv_in_use() {
  local pid program
  for pid in $(pgrep -f 'bin/python' 2>/dev/null); do
    program="$(tr '\0' '\n' < "/proc/${pid}/cmdline" 2>/dev/null | head -n 1)" || continue
    [[ -n "${program}" ]] || continue
    if [[ "${program}" != /* ]]; then
      program="$(readlink "/proc/${pid}/cwd" 2>/dev/null)/${program}"
    fi
    if [[ "$(realpath -s -m "${program}")" == "${VENV_DIR}"/bin/* ]]; then
      return 0
    fi
  done
  return 1
}

replace_old_venv() {
  if [[ ! -d "${VENV_DIR}" ]] || ! venv_hides_debian_packages; then
    return
  fi
  if venv_in_use; then
    echo "${VENV_DIR} has to be made again, but a process runs from it: stop the server first, then rerun this script." >&2
    exit 1
  fi
  echo "Making ${VENV_DIR} again on Debian's Python packages."
  rm -rf "${VENV_DIR}"
}

install_python_dependencies() {
  require_requirements_file
  ensure_writable_directory "${VENV_DIR}" "Python virtualenv directory"
  replace_old_venv
  python3 -m venv --system-site-packages "${VENV_DIR}"
  "${VENV_DIR}/bin/python" -m pip install --upgrade pip setuptools wheel
  "${VENV_DIR}/bin/pip" install -r "${REQUIREMENTS_FILE}"
  check_python_libraries
}

check_python_libraries() {
  local packaged names
  names="$(requirement_names | tr '\n' ' ')"
  packaged="$(dpkg-query -W -f='${Package} ${Status}\n' 'python3-*' 2>/dev/null | awk '$NF == "installed" {print $1}' | tr '\n' ' ')"
  PACKAGED="${packaged}" LIBRARIES="${names} starlette uvloop" "${VENV_DIR}/bin/python" - <<'PY'
import importlib.metadata
import os
import sys
from pathlib import Path

debian = Path("/usr/lib/python3/dist-packages")
names = sorted(set(os.environ["LIBRARIES"].split()))
packaged = set(os.environ.get("PACKAGED", "").split())
elsewhere = []
for name in names:
    try:
        dist = importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        print(f"  {name:<13} missing")
        elsewhere.append(name)
        continue
    where = Path(dist.locate_file("")).resolve()
    print(f"  {name:<13} {dist.version:<12} {where}")
    if where != debian and f"python3-{name}" in packaged:
        elsewhere.append(name)
if elsewhere:
    print(
        "These libraries do not come from Debian's python3-* packages, so the environment differs from the server "
        f"package: {', '.join(elsewhere)}. A library in /usr/local was installed system-wide with pip and hides "
        "Debian's: remove it there (sudo pip uninstall --break-system-packages <name>), then rerun this script.",
        file=sys.stderr,
    )
    sys.exit(1)
PY
}

download_mongodb() {
  local archive_path

  archive_path="${MONGODB_CACHE_DIR}/${MONGODB_ARCHIVE}"
  mkdir -p "${MONGODB_CACHE_DIR}"

  if [[ -f "${archive_path}" ]]; then
    echo "MongoDB archive already present: ${archive_path}"
    return
  fi

  download_file "${MONGODB_URL}" "${archive_path}"
}

extract_mongodb_bundle() {
  local archive_path
  local extract_root

  archive_path="${MONGODB_CACHE_DIR}/${MONGODB_ARCHIVE}"
  extract_root="${MONGODB_CACHE_DIR}/${MONGODB_BASENAME}"

  ensure_writable_directory "${MONGODB_CACHE_DIR}" "MongoDB cache directory"

  if [[ ! -f "${archive_path}" ]]; then
    echo "Missing MongoDB archive: ${archive_path}" >&2
    exit 1
  fi

  if [[ ! -x "${extract_root}/bin/mongod" ]]; then
    tar -xzf "${archive_path}" -C "${MONGODB_CACHE_DIR}"
  fi

  if [[ ! -x "${extract_root}/bin/mongod" ]]; then
    echo "MongoDB extraction did not produce ${extract_root}/bin/mongod" >&2
    exit 1
  fi

  ln -sfn "${MONGODB_BASENAME}/bin" "${MONGODB_CACHE_DIR}/bin"
}

report_disk_tool() {
  # The server shells out to the abr-vmdk-tool launcher for every VMware disk
  # operation. Nothing here can build it, so this is a report, not a check that
  # can fail: the server and CLI run (and the whole test suite passes) without
  # it, only real vCenter backup/restore needs it.
  local configured="${ALTASTOR_DISK_TOOL_PATH:-}"

  if [[ -n "${configured}" && -x "${configured}" ]]; then
    echo "Disk tool: ${configured} (from ALTASTOR_DISK_TOOL_PATH)"
    return
  fi

  if [[ -x "${REPO_ROOT}/tools/abr-vmdk-tool/abr-vmdk-tool.sh" ]]; then
    echo "Disk tool: ${REPO_ROOT}/tools/abr-vmdk-tool/abr-vmdk-tool.sh"
    return
  fi

  cat <<EOF
Disk tool: not found.
  abr-vmdk-tool is built from the separate abr-vmdk-tools repository. Point the
  server at the built launcher with:
    export ALTASTOR_DISK_TOOL_PATH=/path/to/abr-vmdk-tools/vmdk-tool/abr-vmdk-tool.sh
  or symlink it into ${REPO_ROOT}/tools/abr-vmdk-tool/.
EOF
}

main() {
  local mongodb_bin

  require_command apt-get

  mongodb_bin="${MONGODB_CACHE_DIR}/bin/mongod"

  install_apt_dependencies
  install_python_dependencies
  download_mongodb
  extract_mongodb_bundle

  cat <<EOF
Environment prepared.
- Python virtualenv: ${VENV_DIR}
- Python requirements: ${REQUIREMENTS_FILE}
- MongoDB archive cached at: ${MONGODB_CACHE_DIR}/${MONGODB_ARCHIVE}
- MongoDB binary: ${mongodb_bin}

Activate the virtualenv with:
  source "${VENV_DIR}/bin/activate"

EOF

  report_disk_tool
}

main "$@"
