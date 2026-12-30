"""把模型 metrics 地址追加到本机 Prometheus 的静态探测列表。

https 写入 job HengNao_model，http（以及空协议）写入 HengNao_model_http。
同一 job 已有该地址则跳过。只追加，不在停止或删除时移除。
配置文件属主不是后端运行用户，写回走 sudo，并恢复原来的属主和权限。
"""
import fcntl
import logging
import os
import re
import subprocess
import tempfile

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = (
    "/opt/AIGC/AIGC-25C20/middleware/configs/prometheus/config/prometheus.yml"
)
LOCK_PATH = "/tmp/liuguang-prometheus-scrape.lock"
PROMETHEUS_CONTAINER = "hn-prometheus"
HTTPS_JOB = "HengNao_model"
HTTP_JOB = "HengNao_model_http"

_JOB_LINE = re.compile(r"^(\s*)-\s*job_name:\s*(.+?)\s*$")
_TARGETS_LINE = re.compile(r"^(\s*)(?:-\s*)?targets:\s*(.*)$")
_ITEM_LINE = re.compile(r"^(\s*)-\s+(\S.*?)\s*$")


def config_path() -> str:
    return os.environ.get("LIUGUANG_PROMETHEUS_CONFIG") or DEFAULT_CONFIG_PATH


def register_model_target(host: str, port: int, protocol: str) -> bool:
    """把 host:port 追加到对应 job。文件有变化并已重启 Prometheus 时返回 True。"""
    target = _normalize_target(host, port)
    if target is None:
        logger.error("Prometheus 探测地址无效 host=%r port=%r", host, port)
        return False
    job = HTTPS_JOB if (protocol or "").strip().lower() == "https" else HTTP_JOB
    path = config_path()
    with open(LOCK_PATH, "a", encoding="utf-8") as lockf:
        fcntl.flock(lockf.fileno(), fcntl.LOCK_EX)
        try:
            return _register_locked(path, job, target)
        finally:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)


def _register_locked(path: str, job: str, target: str) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            original = fh.read()
    except OSError as exc:
        logger.error("读取 Prometheus 配置失败 %s: %s", path, exc)
        return False
    updated = _insert_target(original, job, target)
    if updated is None:
        logger.error("Prometheus 配置中找不到可追加的 job %s，未写入 %s", job, target)
        return False
    if updated == original:
        logger.info("Prometheus job %s 已包含 %s，跳过", job, target)
        return False
    _persist_config(path, updated)
    _restart_prometheus()
    logger.info("已将 %s 加入 Prometheus job %s 并重启 %s", target, job, PROMETHEUS_CONTAINER)
    return True


def _normalize_target(host: str, port: int) -> str | None:
    host = (host or "").strip()
    if not host or any(ch.isspace() or ch in "'\"" for ch in host):
        return None
    try:
        port_i = int(port)
    except (TypeError, ValueError):
        return None
    if port_i < 1 or port_i > 65535:
        return None
    return f"{host}:{port_i}"


def _unquote(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        return raw[1:-1]
    return raw


def _parse_job_line(line: str) -> tuple[int, str] | None:
    matched = _JOB_LINE.match(line.rstrip("\n"))
    if not matched:
        return None
    return len(matched.group(1)), _unquote(matched.group(2))


def _job_span(lines: list[str], job_name: str) -> tuple[int, int] | None:
    start = None
    start_indent = 0
    for index, line in enumerate(lines):
        parsed = _parse_job_line(line)
        if parsed is None:
            continue
        indent, name = parsed
        if start is None:
            if name == job_name:
                start = index
                start_indent = indent
            continue
        if indent <= start_indent:
            return start, index
    if start is None:
        return None
    return start, len(lines)


def _insert_target(text: str, job_name: str, target: str) -> str | None:
    """返回插入后的全文。job 不存在或 targets 不是分行列表时返回 None。已存在则返回原文。"""
    lines = text.splitlines(keepends=True)
    span = _job_span(lines, job_name)
    if span is None:
        return None
    start, end = span
    targets_at = None
    targets_indent = 0
    for index in range(start + 1, end):
        matched = _TARGETS_LINE.match(lines[index].rstrip("\n"))
        if not matched:
            continue
        if matched.group(2).strip():
            logger.error("job %s 的 targets 不是分行列表，无法追加", job_name)
            return None
        targets_at = index
        targets_indent = len(matched.group(1))
        break
    if targets_at is None:
        logger.error("job %s 没有 targets 列表", job_name)
        return None

    last_item = None
    item_indent = ""
    for index in range(targets_at + 1, end):
        raw = lines[index].rstrip("\n")
        if not raw.strip():
            break
        matched = _ITEM_LINE.match(raw)
        if not matched or len(matched.group(1)) <= targets_indent:
            break
        if _unquote(matched.group(2)) == target:
            return text
        last_item = index
        item_indent = matched.group(1)

    if last_item is None:
        item_indent = " " * (targets_indent + 4)
        insert_at = targets_at + 1
    else:
        insert_at = last_item + 1
    lines.insert(insert_at, f'{item_indent}- "{target}"\n')
    return "".join(lines)


def _persist_config(path: str, text: str) -> None:
    """sudo 覆盖配置，并恢复写入前的属主和权限。"""
    st = os.stat(path)
    mode = st.st_mode & 0o777
    fd, tmp = tempfile.mkstemp(prefix="liuguang-prometheus-", suffix=".yml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        subprocess.run(["sudo", "-n", "cp", tmp, path], check=True)
        subprocess.run(
            ["sudo", "-n", "chown", f"{st.st_uid}:{st.st_gid}", path],
            check=True,
        )
        subprocess.run(["sudo", "-n", "chmod", format(mode, "o"), path], check=True)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _restart_prometheus() -> None:
    subprocess.run(
        ["docker", "restart", PROMETHEUS_CONTAINER],
        check=True,
        timeout=120,
    )
