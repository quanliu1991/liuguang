"""
代码审计项目模型服务监控：直连固定 IP/端口采集 vLLM 指标与模型名。
"""
from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "code_audit_monitor.json"
REQUEST_TIMEOUT = 3


def _load_config() -> Dict[str, Any]:
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return json.load(f)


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
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            return None
        return _first_model_from_openai_models_body(resp.text)
    except Exception as exc:
        logger.debug("fetch model name failed for %s: %s", base_url, exc)
        return None


def _fetch_metrics(base_url: str) -> Optional[Dict[str, Any]]:
    url = f"{base_url}/metrics"
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT)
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
    base_url = _build_base_url(scheme, host, port)
    result["host"] = host
    result["port"] = port
    result["grafana_url"] = _build_grafana_url(grafana_template, host, port)

    metrics = _fetch_metrics(base_url)
    model_name = None
    if metrics and metrics.get("model_name"):
        model_name = metrics["model_name"]
    if not model_name:
        model_name = _fetch_model_name(base_url)

    if model_name:
        result["model_name"] = model_name
    elif name:
        result["model_name"] = name

    if metrics is None:
        if model_name:
            result["status"] = "no_metrics"
            result["error"] = "metrics endpoint unavailable"
        else:
            result["error"] = "service unreachable (no /metrics and no /v1/models)"
        return result

    result["running"] = metrics["running"]
    result["waiting"] = metrics["waiting"]
    result["request_total"] = metrics["request_total"]
    result["status"] = "ok"
    return result


def get_monitor_snapshot() -> Dict[str, Any]:
    config = _load_config()
    grafana_template = config.get("grafana_url_template", "")
    services_cfg: List[Dict[str, Any]] = config.get("services") or []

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

    results = [item for item in results if item.get("status") in ("ok", "no_metrics")]
    results.sort(key=lambda item: (item.get("url", ""), item.get("host", ""), item.get("port", 0)))

    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "services": results,
    }
