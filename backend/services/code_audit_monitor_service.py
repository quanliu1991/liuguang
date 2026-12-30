"""
代码审计项目模型服务监控：直连固定 IP/端口采集 vLLM 指标与模型名。

R4（v0.0.6）：监控目标默认从 deployments（running）派生，JSON 只存例外与
Grafana 模板——证据：当日 nginx 该端点被调 2,819 次（流量第一）却零文档，
配置硬编码 27+ URL 且与库内漂移（含未注册 IP 10.20.152.50、缺 10/13 新增机）。
配置文件 mtime 变化自动热加载，无需重启服务。
"""
from __future__ import annotations

import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "code_audit_monitor.json"
REQUEST_TIMEOUT = 3

# 配置热加载：mtime 变化即重读（R4）
_config_lock = threading.Lock()
_config_cache: Dict[str, Any] = {}
_config_mtime: float = 0.0


def _load_config() -> Dict[str, Any]:
    global _config_cache, _config_mtime
    with _config_lock:
        try:
            mtime = CONFIG_PATH.stat().st_mtime_ns
        except OSError:
            mtime = 0
        if _config_cache and mtime == _config_mtime:
            return _config_cache
        try:
            with CONFIG_PATH.open(encoding="utf-8") as f:
                _config_cache = json.load(f)
            _config_mtime = mtime
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取监控配置失败（沿用上次缓存）: %s", exc)
            if not _config_cache:
                raise
        return _config_cache


def _load_config_for_test(path: Path) -> Dict[str, Any]:
    """测试注入用：直接读指定路径，不走缓存。"""
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def resolve_services_from_deployments(db, config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """R4：监控目标 = running×public 部署派生 ∪ 配置白名单 extra_targets。

    - 派生目标：`http://<server.ip>:<port>`，仅 visibility='public'（v0.0.6：
      internal 为默认值，dev/test 服务不进监控页——恢复旧硬编码列表的
      白名单语义，白名单本身从 JSON 搬进数据库）
    - extra_targets：JSON 里手工保留的例外（如未注册进平台的 dsv4f 10.20.152.50）
    - legacy `services` 键：老配置兼容，仍然生效（可平滑迁移）
    - exclude_urls：显式排除（下线过渡期不想监控的实例）
    """
    from database.models import Deployment, Server

    exclude = {str(u).strip().rstrip("/") for u in (config.get("exclude_urls") or [])}
    seen: set[str] = set()
    targets: List[Dict[str, Any]] = []

    def _add(url: str, name: str = ""):
        normalized = (url or "").strip().rstrip("/")
        if not normalized or normalized in exclude or normalized in seen:
            return
        seen.add(normalized)
        targets.append({"url": normalized, "name": (name or "").strip()})

    # 1) running × public 部署派生
    rows = (
        db.query(Deployment, Server)
        .join(Server, Deployment.server_id == Server.id)
        .filter(Deployment.status == "running")
        .filter(Deployment.visibility == "public")
        .all()
    )
    for deploy, server in rows:
        proto = (getattr(deploy, "protocol", None) or "http").lower()
        _add(f"{proto}://{server.ip}:{deploy.port}", deploy.service_name)

    # 2) 配置例外（extra_targets 优先，legacy services 兜底）
    extras = config.get("extra_targets")
    if extras is None:
        extras = config.get("services") or []
    for item in extras:
        cfg = _normalize_service_cfg(item)
        _add(cfg.get("url") or "", cfg.get("name") or "")

    targets.sort(key=lambda t: t["url"])
    return targets


def _parse_metric_line(line: str) -> Optional[Tuple[str, str, float]]:
    with_labels = re.match(
        r"^([\w:./-]+)\{([^}]*)\}\s+([\d.eE+-]+)$",
        line,
    )
    if with_labels:
        return with_labels.group(1), with_labels.group(2), float(with_labels.group(3))

    without_labels = re.match(r"^([\w:./-]+)\s+([\d.eE+-]+)$", line)
    if without_labels:
        return without_labels.group(1), "", float(without_labels.group(2))

    return None


def _model_name_from_labels(labels: str) -> Optional[str]:
    match = re.search(r'model_name="([^"]+)"', labels)
    if match and match.group(1).strip():
        return match.group(1).strip()
    return None


def _extract_vllm_request_counts(raw: str) -> Optional[Dict[str, Any]]:
    running = 0
    waiting = 0
    request_total = 0
    model_names: set[str] = set()
    found_running_metric = False

    for line in raw.strip().split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue

        parsed = _parse_metric_line(line)
        if parsed is None:
            continue

        metric_name, labels, value = parsed

        if metric_name.endswith("num_requests_running"):
            found_running_metric = True
            running += int(value)
            label_model = _model_name_from_labels(labels)
            if label_model:
                model_names.add(label_model)
            continue

        if (
            metric_name.endswith("num_requests_waiting")
            and "waiting_by_reason" not in metric_name
        ):
            waiting += int(value)
            label_model = _model_name_from_labels(labels)
            if label_model:
                model_names.add(label_model)
            continue

        if metric_name.endswith("request_success_total"):
            request_total += int(value)
            label_model = _model_name_from_labels(labels)
            if label_model:
                model_names.add(label_model)

    if not found_running_metric:
        return None

    model_name = sorted(model_names)[0] if model_names else None
    return {
        "running": running,
        "waiting": waiting,
        "request_total": request_total,
        "model_name": model_name,
    }


def _first_model_from_openai_models_body(body: str) -> Optional[str]:
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return None
    items = data.get("data")
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if isinstance(model_id, str) and model_id.strip():
            return model_id.strip()
    return None


def _normalize_service_cfg(service_cfg: Any) -> Dict[str, Any]:
    if isinstance(service_cfg, str):
        return {"url": service_cfg.strip(), "name": ""}
    if isinstance(service_cfg, dict):
        return service_cfg
    return {}


def _parse_service_url(raw_url: str) -> Optional[Tuple[str, str, int]]:
    parsed = urlparse((raw_url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, parsed.hostname, port


def _build_base_url(scheme: str, host: str, port: int) -> str:
    return f"{scheme}://{host}:{port}"


def _fetch_model_name(base_url: str) -> Optional[str]:
    url = f"{base_url}/v1/models"
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT, verify=False)
        if resp.status_code != 200:
            return None
        return _first_model_from_openai_models_body(resp.text)
    except Exception as exc:
        logger.debug("fetch model name failed for %s: %s", base_url, exc)
        return None


def _fetch_metrics(base_url: str) -> Optional[Dict[str, Any]]:
    url = f"{base_url}/metrics"
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT, verify=False)
        if resp.status_code != 200 or not resp.text.strip():
            return None
        return _extract_vllm_request_counts(resp.text)
    except Exception as exc:
        logger.debug("fetch metrics failed for %s: %s", base_url, exc)
        return None


def _build_grafana_url(template: str, host: str, port: int) -> str:
    instance = f"{host}:{port}"
    return template.replace("{instance}", instance)


def _probe_service(
    service_cfg: Dict[str, Any],
    grafana_template: str,
) -> Dict[str, Any]:
    name = (service_cfg.get("name") or "").strip()
    raw_url = (service_cfg.get("url") or "").strip()
    parsed = _parse_service_url(raw_url)

    result: Dict[str, Any] = {
        "name": name,
        "model_name": name or "-",
        "url": raw_url,
        "host": "",
        "port": 0,
        "running": None,
        "waiting": None,
        "request_total": None,
        "grafana_url": "",
        "status": "unreachable",
        "error": None,
    }

    if parsed is None:
        result["error"] = "invalid url in config, expected http://host:port or https://host:port"
        return result

    scheme, host, port = parsed
    result["host"] = host
    result["port"] = port
    result["grafana_url"] = _build_grafana_url(grafana_template, host, port)

    def _probe_scheme(proto: str) -> Dict[str, Any]:
        probed = dict(result)
        base_url = _build_base_url(proto, host, port)
        probed["url"] = base_url
        metrics = _fetch_metrics(base_url)
        model_name = None
        if metrics and metrics.get("model_name"):
            model_name = metrics["model_name"]
        if not model_name:
            model_name = _fetch_model_name(base_url)

        if model_name:
            probed["model_name"] = model_name
        elif name:
            probed["model_name"] = name

        if metrics is None:
            if model_name:
                probed["status"] = "no_metrics"
                probed["error"] = "metrics endpoint unavailable"
            else:
                probed["status"] = "unreachable"
                probed["error"] = "service unreachable (no /metrics and no /v1/models)"
            return probed

        probed["running"] = metrics["running"]
        probed["waiting"] = metrics["waiting"]
        probed["request_total"] = metrics["request_total"]
        probed["status"] = "ok"
        probed["error"] = None
        return probed

    first = _probe_scheme(scheme)
    if first.get("status") != "unreachable":
        return first
    alt = "https" if scheme == "http" else "http"
    second = _probe_scheme(alt)
    if second.get("status") != "unreachable":
        return second
    return first


def get_monitor_snapshot(db=None) -> Dict[str, Any]:
    """采集监控快照。

    R4：db 传入时目标从 running 部署派生 ∪ extra_targets；不传时退回纯配置
    （老调用方兼容）。探测逻辑不变。
    """
    config = _load_config()
    grafana_template = config.get("grafana_url_template", "")

    if db is not None:
        services_cfg = resolve_services_from_deployments(db, config)
    else:
        services_cfg = [ _normalize_service_cfg(s) for s in (config.get("extra_targets") or config.get("services") or []) ]

    results: List[Dict[str, Any]] = []
    if not services_cfg:
        return {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "services": results,
        }

    with ThreadPoolExecutor(max_workers=min(len(services_cfg), 8)) as executor:
        futures = {
            executor.submit(_probe_service, _normalize_service_cfg(svc), grafana_template): svc
            for svc in services_cfg
        }
        for future in as_completed(futures):
            try:
                results.append(future.result())
            except Exception as exc:
                svc = _normalize_service_cfg(futures[future])
                logger.warning("probe failed for %s: %s", svc, exc)
                parsed = _parse_service_url(svc.get("url") or "")
                host, port = ("", 0)
                if parsed:
                    _, host, port = parsed
                results.append({
                    "name": (svc.get("name") or "").strip(),
                    "model_name": (svc.get("name") or "").strip() or "-",
                    "url": (svc.get("url") or "").strip(),
                    "host": host,
                    "port": port,
                    "running": None,
                    "waiting": None,
                    "request_total": None,
                    "grafana_url": "",
                    "status": "unreachable",
                    "error": str(exc),
                })

    results = [item for item in results if item.get("status") in ("ok", "no_metrics", "unreachable")]
    results.sort(key=lambda item: (item.get("url", ""), item.get("host", ""), item.get("port", 0)))

    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "services": results,
    }
