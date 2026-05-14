import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse, urlunparse

import aiohttp

from services.ssh_service import SSHService

logger = logging.getLogger(__name__)

# Health state storage: {deploy_id: ProbeResult}
_probe_results: dict[int, "ProbeResult"] = {}
_results_lock = asyncio.Lock()


@dataclass
class ProbeResult:
    deploy_id: int
    status: str = "unknown"  # starting | healthy | unhealthy | timeout | auth_failed
    endpoint: str = ""
    service_type: str = "chat"  # chat | embedding | rerank
    protocol: str = "http"
    response_time_ms: float = 0.0
    status_code: int = 0
    error: str = ""
    last_check: float = 0.0
    consecutive_failures: int = 0
    consecutive_successes: int = 0
    reachability: str = "unknown"  # external | internal | unknown
    internal_endpoint: str = ""
    history: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "deploy_id": self.deploy_id,
            "status": self.status,
            "endpoint": self.endpoint,
            "service_type": self.service_type,
            "protocol": self.protocol,
            "response_time_ms": round(self.response_time_ms, 2),
            "status_code": self.status_code,
            "error": self.error,
            "last_check": self.last_check,
            "consecutive_failures": self.consecutive_failures,
            "consecutive_successes": self.consecutive_successes,
            "reachability": self.reachability,
            "internal_endpoint": self.internal_endpoint,
        }


async def get_probe_result(deploy_id: int) -> Optional[dict]:
    async with _results_lock:
        result = _probe_results.get(deploy_id)
        return result.to_dict() if result else None


async def get_all_probe_results() -> list[dict]:
    async with _results_lock:
        return [r.to_dict() for r in _probe_results.values()]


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
        mid = item.get("id")
        if isinstance(mid, str) and mid.strip():
            return mid.strip()
    return None


async def _discover_openai_model_id_external(
    protocol: str,
    host: str,
    port: int,
    api_key: str,
    verify_ssl: bool,
) -> Optional[str]:
    proto = (protocol or "http").lower()
    if proto not in ("http", "https"):
        proto = "http"
    url = f"{proto}://{host}:{port}/v1/models"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    connector = aiohttp.TCPConnector(ssl=verify_ssl)
    try:
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get(
                url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status != 200:
                    return None
                body = await resp.text()
    except Exception:
        return None
    return _first_model_from_openai_models_body(body)


def _ssh_first_openai_model_id(
    server,
    origin: str,
    api_key: str,
    insecure: bool,
) -> Optional[str]:
    origin = (origin or "").strip().rstrip("/")
    if not origin:
        return None
    models_u = f"{origin}/v1/models"
    ssh = None
    try:
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key,
            port=getattr(server, "ssh_port", None) or 22,
        )
        code, body, _ = ssh.remote_curl_get_with_body(models_u, api_key, insecure=insecure)
        if code != 200:
            return None
        return _first_model_from_openai_models_body(body)
    except Exception as e:
        logger.debug("ssh model discovery failed: %s", e)
        return None
    finally:
        if ssh:
            try:
                ssh.close()
            except Exception:
                pass


async def _do_probe(
    url: str,
    payload: dict,
    headers: dict,
    timeout: int = 30,
    verify_ssl: bool = False,
) -> tuple[int, float, str]:
    """Send a single probe request.

    Returns:
        (status_code, response_time_ms, response_body_or_error)
    """
    connector = aiohttp.TCPConnector(ssl=verify_ssl)
    async with aiohttp.ClientSession(connector=connector) as session:
        start = time.time()
        try:
            async with session.post(
                url,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                elapsed_ms = (time.time() - start) * 1000
                body = await resp.text()
                return resp.status, elapsed_ms, body
        except aiohttp.ClientSSLError:
            elapsed_ms = (time.time() - start) * 1000
            return 0, elapsed_ms, "SSL certificate verification failed"
        except asyncio.TimeoutError:
            elapsed_ms = (time.time() - start) * 1000
            return 0, elapsed_ms, "Request timed out"
        except Exception as e:
            elapsed_ms = (time.time() - start) * 1000
            return 0, elapsed_ms, str(e)


async def probe_chat_service(
    deploy_id: int,
    host: str,
    port: int,
    model_name: str,
    api_key: str = "",
    protocol: str = "http",
    verify_ssl: bool = False,
) -> ProbeResult:
    """Probe a chat completions endpoint."""
    url = f"{protocol}://{host}:{port}/v1/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 5,
    }

    status_code, elapsed_ms, body = await _do_probe(url, payload, headers, verify_ssl=verify_ssl)

    result = ProbeResult(
        deploy_id=deploy_id,
        endpoint=url,
        service_type="chat",
        protocol=protocol,
        response_time_ms=elapsed_ms,
        status_code=status_code,
        last_check=time.time(),
    )

    if status_code == 0:
        if "timed out" in body.lower():
            result.status = "timeout"
            result.error = body
        elif "SSL" in body:
            result.status = "unhealthy"
            result.error = f"SSL 错误: {body}"
        else:
            result.status = "unhealthy"
            result.error = f"连接失败: {body}"
    elif status_code == 200:
        result.status = "healthy"
    elif status_code == 401 or status_code == 403:
        result.status = "auth_failed"
        result.error = "API Key 认证失败"
    else:
        result.status = "unhealthy"
        result.error = f"HTTP {status_code}: {body[:500]}"

    # Update consecutive counters
    async with _results_lock:
        prev = _probe_results.get(deploy_id)
        if result.status == "healthy":
            result.consecutive_successes = (prev.consecutive_successes + 1) if prev else 1
            result.consecutive_failures = 0
        else:
            result.consecutive_failures = (prev.consecutive_failures + 1) if prev else 1
            result.consecutive_successes = 0
        _probe_results[deploy_id] = result

    return result


async def probe_embedding_service(
    deploy_id: int,
    host: str,
    port: int,
    model_name: str,
    api_key: str = "",
    protocol: str = "http",
    verify_ssl: bool = False,
) -> ProbeResult:
    """Probe an embeddings endpoint."""
    url = f"{protocol}://{host}:{port}/v1/embeddings"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "model": model_name,
        "input": "hello",
    }

    status_code, elapsed_ms, body = await _do_probe(url, payload, headers, verify_ssl=verify_ssl)

    result = ProbeResult(
        deploy_id=deploy_id,
        endpoint=url,
        service_type="embedding",
        protocol=protocol,
        response_time_ms=elapsed_ms,
        status_code=status_code,
        last_check=time.time(),
    )

    if status_code == 0:
        if "timed out" in body.lower():
            result.status = "timeout"
        else:
            result.status = "unhealthy"
        result.error = body
    elif status_code == 200:
        result.status = "healthy"
    elif status_code == 401 or status_code == 403:
        result.status = "auth_failed"
        result.error = "API Key 认证失败"
    else:
        result.status = "unhealthy"
        result.error = f"HTTP {status_code}: {body[:500]}"

    async with _results_lock:
        prev = _probe_results.get(deploy_id)
        if result.status == "healthy":
            result.consecutive_successes = (prev.consecutive_successes + 1) if prev else 1
            result.consecutive_failures = 0
        else:
            result.consecutive_failures = (prev.consecutive_failures + 1) if prev else 1
            result.consecutive_successes = 0
        _probe_results[deploy_id] = result

    return result


async def probe_rerank_service(
    deploy_id: int,
    host: str,
    port: int,
    model_name: str,
    api_key: str = "",
    protocol: str = "http",
    verify_ssl: bool = False,
) -> ProbeResult:
    """Probe a rerank endpoint."""
    url = f"{protocol}://{host}:{port}/v1/rerank"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "model": model_name,
        "query": "hello",
        "documents": ["world"],
    }

    status_code, elapsed_ms, body = await _do_probe(url, payload, headers, verify_ssl=verify_ssl)

    result = ProbeResult(
        deploy_id=deploy_id,
        endpoint=url,
        service_type="rerank",
        protocol=protocol,
        response_time_ms=elapsed_ms,
        status_code=status_code,
        last_check=time.time(),
    )

    if status_code == 0:
        if "timed out" in body.lower():
            result.status = "timeout"
        else:
            result.status = "unhealthy"
        result.error = body
    elif status_code == 200:
        result.status = "healthy"
    elif status_code == 401 or status_code == 403:
        result.status = "auth_failed"
        result.error = "API Key 认证失败"
    else:
        result.status = "unhealthy"
        result.error = f"HTTP {status_code}: {body[:500]}"

    async with _results_lock:
        prev = _probe_results.get(deploy_id)
        if result.status == "healthy":
            result.consecutive_successes = (prev.consecutive_successes + 1) if prev else 1
            result.consecutive_failures = 0
        else:
            result.consecutive_failures = (prev.consecutive_failures + 1) if prev else 1
            result.consecutive_successes = 0
        _probe_results[deploy_id] = result

    return result


async def run_health_check(
    deploy_id: int,
    host: str,
    port: int,
    model_name: str,
    service_type: str = "chat",
    api_key: str = "",
    protocol: str = "http",
    verify_ssl: bool = False,
    server=None,
    runtime: Optional[dict] = None,
) -> dict:
    """Run health check from the platform (external), then optionally on the target node (internal)."""
    async with _results_lock:
        _probe_results[deploy_id] = ProbeResult(
            deploy_id=deploy_id,
            status="starting",
            service_type=service_type,
            protocol=protocol,
        )

    if service_type == "embedding":
        result = await probe_embedding_service(
            deploy_id, host, port, model_name, api_key, protocol, verify_ssl
        )
        if (
            result.status != "healthy"
            and result.status_code in (400, 404, 422)
            and model_name
        ):
            alt = await _discover_openai_model_id_external(
                protocol, host, port, api_key, verify_ssl
            )
            if alt and alt != model_name:
                result = await probe_embedding_service(
                    deploy_id, host, port, alt, api_key, protocol, verify_ssl
                )
    elif service_type == "rerank":
        result = await probe_rerank_service(
            deploy_id, host, port, model_name, api_key, protocol, verify_ssl
        )
    else:
        result = await probe_chat_service(
            deploy_id, host, port, model_name, api_key, protocol, verify_ssl
        )

    if result.status == "healthy":
        result.reachability = "external"
        async with _results_lock:
            _probe_results[deploy_id] = result
        return result.to_dict()

    if (
        server is not None
        and getattr(server, "ssh_key", None)
        and _external_failure_allows_internal_retry(result.status, result.status_code)
    ):
        payload = _probe_payload(service_type, model_name)
        insecure = (protocol or "").lower() == "https" and not verify_ssl
        urls = build_internal_probe_urls(runtime, protocol, port, service_type)
        ext_ep = result.endpoint
        for url, label in urls:
            code, msg, elapsed_ms = await asyncio.to_thread(
                _ssh_probe_internal_sync,
                server,
                url,
                payload,
                api_key,
                insecure,
            )

            ok_via: Optional[str] = None
            live_note = ""
            internal_ep = url

            if code == 200:
                ok_via = "post"
            elif code in (400, 404, 422):
                pr = urlparse(url)
                base = urlunparse((pr.scheme, pr.netloc, "", "", "", "")).rstrip("/")
                if service_type == "embedding":
                    alt_model = await asyncio.to_thread(
                        _ssh_first_openai_model_id,
                        server,
                        base,
                        api_key,
                        insecure,
                    )
                    if alt_model and alt_model != model_name:
                        payload_retry = _probe_payload(service_type, alt_model)
                        code_r, _msg_r, elapsed_r = await asyncio.to_thread(
                            _ssh_probe_internal_sync,
                            server,
                            url,
                            payload_retry,
                            api_key,
                            insecure,
                        )
                        if code_r == 200:
                            ok_via = "post"
                            elapsed_ms = elapsed_r
                            live_note = (
                                f"登记模型名为 {model_name!r}，接口实际 id 为 {alt_model!r}，"
                                "已用 /v1/models 返回值重试 embeddings POST 成功。"
                            )
                if not ok_via:
                    for suffix in ("/health", "/v1/models"):
                        live_u = f"{base}{suffix}"
                        code_g, msg_g, elapsed_g = await asyncio.to_thread(
                            _ssh_probe_internal_get_sync,
                            server,
                            live_u,
                            api_key,
                            insecure,
                        )
                        if code_g == 200:
                            ok_via = "liveness"
                            elapsed_ms = elapsed_g
                            internal_ep = live_u
                            live_note = (
                                f"业务探测 POST 返回 HTTP {code}，但 GET {suffix} 正常（推断进程存活；"
                                "可能与模型名、路由或网关策略有关）。"
                            )
                            break

            if ok_via:
                result.status = "healthy"
                result.reachability = "internal"
                result.internal_endpoint = internal_ep
                result.endpoint = ext_ep or result.endpoint
                result.response_time_ms = elapsed_ms
                result.status_code = 200
                base_msg = (
                    f"平台到 {host}:{port} 不可达，已在目标节点内探测成功（{label}: {internal_ep}）。"
                    "外网或其它主机可能无法访问该服务。"
                )
                result.error = base_msg + (live_note if live_note else "")
                async with _results_lock:
                    prev = _probe_results.get(deploy_id)
                    result.consecutive_successes = (prev.consecutive_successes + 1) if prev else 1
                    result.consecutive_failures = 0
                    _probe_results[deploy_id] = result
                return result.to_dict()
            logger.debug(
                "internal probe failed deploy_id=%s url=%s code=%s msg=%s",
                deploy_id,
                url,
                code,
                msg[:200] if msg else "",
            )

    result.reachability = "unknown"
    async with _results_lock:
        _probe_results[deploy_id] = result
    return result.to_dict()


def _probe_payload(service_type: str, model_name: str) -> dict:
    if service_type == "embedding":
        return {"model": model_name, "input": "hello"}
    if service_type == "rerank":
        return {"model": model_name, "query": "hello", "documents": ["world"]}
    return {
        "model": model_name,
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 5,
    }


def _inference_api_url(origin: str, service_type: str) -> str:
    """Append OpenAI-compatible path; internal SSH curl must hit the same route as external aiohttp."""
    o = (origin or "").strip().rstrip("/")
    if not o:
        return o
    st = (service_type or "chat").lower()
    if st == "embedding":
        return f"{o}/v1/embeddings"
    if st == "rerank":
        return f"{o}/v1/rerank"
    return f"{o}/v1/chat/completions"


def build_internal_probe_urls(
    runtime: Optional[dict],
    protocol: str,
    probe_port: int,
    service_type: str = "chat",
) -> list[tuple[str, str]]:
    """(full_url, label) candidates tried on the SSH host via curl."""
    proto = (protocol or "http").lower()
    if proto not in ("http", "https"):
        proto = "http"
    seen: set[str] = set()
    out: list[tuple[str, str]] = []

    def add(url: str, label: str) -> None:
        if url not in seen:
            seen.add(url)
            out.append((url, label))

    cv4 = ""
    lp = 0
    ef = int(probe_port) if probe_port else 0
    if runtime:
        cv4 = (runtime.get("container_ipv4") or "").strip()
        try:
            lp = int(runtime.get("listen_port_container") or 0)
        except (TypeError, ValueError):
            lp = 0
        try:
            eff = int(runtime.get("effective_host_port") or 0)
            if eff > 0:
                ef = eff
        except (TypeError, ValueError):
            pass
        rproto = (runtime.get("protocol") or proto).lower()
        if rproto in ("http", "https"):
            proto = rproto

    if cv4 and lp > 0:
        add(_inference_api_url(f"{proto}://{cv4}:{lp}", service_type), "容器/Pod IP")
    if ef > 0:
        add(_inference_api_url(f"{proto}://127.0.0.1:{ef}", service_type), "节点回环(映射/登记端口)")
    if lp > 0 and lp != ef:
        add(_inference_api_url(f"{proto}://127.0.0.1:{lp}", service_type), "节点回环(容器监听端口)")
    if not out and probe_port:
        try:
            add(_inference_api_url(f"{proto}://127.0.0.1:{int(probe_port)}", service_type), "节点回环(登记端口)")
        except (TypeError, ValueError):
            pass
    return out


def _external_failure_allows_internal_retry(status: str, status_code: int) -> bool:
    if status in ("auth_failed", "healthy", "starting"):
        return False
    if status_code in (401, 403):
        return False
    return status in ("unhealthy", "timeout")


def _ssh_probe_internal_get_sync(
    server,
    url: str,
    api_key: str,
    insecure: bool,
) -> tuple[int, str, float]:
    ssh = None
    try:
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key,
            port=getattr(server, "ssh_port", None) or 22,
        )
        return ssh.remote_curl_get(url, api_key, insecure=insecure)
    except Exception as e:
        logger.warning("SSH internal GET probe error: %s", e)
        return 0, str(e), 0.0
    finally:
        if ssh:
            try:
                ssh.close()
            except Exception:
                pass


def _ssh_probe_internal_sync(
    server,
    url: str,
    payload: dict,
    api_key: str,
    insecure: bool,
) -> tuple[int, str, float]:
    ssh = None
    try:
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key,
            port=getattr(server, "ssh_port", None) or 22,
        )
        return ssh.remote_curl_post_json(url, payload, api_key, insecure=insecure)
    except Exception as e:
        logger.warning("SSH internal probe error: %s", e)
        return 0, str(e), 0.0
    finally:
        if ssh:
            try:
                ssh.close()
            except Exception:
                pass
