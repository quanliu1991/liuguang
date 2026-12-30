import asyncio
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse, urlunparse

import aiohttp

from services.ssh_service import SSHService

logger = logging.getLogger(__name__)

# Health state storage: {deploy_id: ProbeResult}
_probe_results: dict[int, "ProbeResult"] = {}
# 临界区均为同步 dict 读写（无 await），且被 uvicorn 主循环与后台探测线程
# 两个不同事件循环/线程共享——asyncio.Lock 跨循环会 RuntimeError，
# threading.Lock 才是正确选择。
_results_lock = threading.Lock()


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
    with _results_lock:
        result = _probe_results.get(deploy_id)
        return result.to_dict() if result else None


async def get_all_probe_results() -> list[dict]:
    with _results_lock:
        return [r.to_dict() for r in _probe_results.values()]


def remove_probe_result(deploy_id: int) -> None:
    """部署删除后清理内存缓存，防止泄漏与 health-all 返回已删部署的旧状态。"""
    with _results_lock:
        _probe_results.pop(deploy_id, None)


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


async def _probe_endpoint(
    deploy_id: int,
    host: str,
    port: int,
    model_name: str,
    path: str,
    payload: dict,
    service_type: str,
    api_key: str = "",
    protocol: str = "http",
    verify_ssl: bool = False,
) -> ProbeResult:
    """Probe one OpenAI-compatible endpoint and record the result.

    Shared implementation for chat / embedding / rerank; only path and
    request payload differ between the three service types.
    """
    url = f"{protocol}://{host}:{port}{path}"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    status_code, elapsed_ms, body = await _do_probe(url, payload, headers, verify_ssl=verify_ssl)

    # 库里的协议经常和端口实际讲的不一致（HTTP 探 TLS 会得到空响应 / HTTP0.9）。
    # 只在完全没有 HTTP 状态码时换一次协议；探通后把真实协议带回调用方。
    if status_code == 0:
        alt = "http" if (protocol or "http").lower() == "https" else "https"
        alt_url = f"{alt}://{host}:{port}{path}"
        alt_code, alt_ms, alt_body = await _do_probe(
            alt_url, payload, headers, verify_ssl=verify_ssl,
        )
        if alt_code > 0:
            protocol = alt
            url = alt_url
            status_code, elapsed_ms, body = alt_code, alt_ms, alt_body

    result = ProbeResult(
        deploy_id=deploy_id,
        endpoint=url,
        service_type=service_type,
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
    elif status_code in (401, 403):
        result.status = "auth_failed"
        result.error = "API Key 认证失败"
    else:
        result.status = "unhealthy"
        result.error = f"HTTP {status_code}: {body[:500]}"

    # Update consecutive counters
    with _results_lock:
        prev = _probe_results.get(deploy_id)
        if result.status == "healthy":
            result.consecutive_successes = (prev.consecutive_successes + 1) if prev else 1
            result.consecutive_failures = 0
        else:
            result.consecutive_failures = (prev.consecutive_failures + 1) if prev else 1
            result.consecutive_successes = 0
        _probe_results[deploy_id] = result

    return result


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
    return await _probe_endpoint(
        deploy_id, host, port, model_name,
        path="/v1/chat/completions",
        payload={
            "model": model_name,
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 5,
        },
        service_type="chat",
        api_key=api_key, protocol=protocol, verify_ssl=verify_ssl,
    )


async def probe_models_listing(
    deploy_id: int,
    host: str,
    port: int,
    api_key: str = "",
    protocol: str = "http",
    verify_ssl: bool = False,
) -> ProbeResult:
    """GET /v1/models 轻量探测：证明服务可达 + API 鉴权有效，零推理开销。

    用于周期自动巡检——每 5 分钟对所有部署打真实 chat/completions 会
    在模型服务侧留下周期性短请求（token 消耗 + 干扰性能观测），改用
    OpenAI 兼容服务都实现的标准只读接口。语义：
      200             → healthy（外部可达，鉴权有效）
      401/403         → auth_failed
      404/405         → 服务在讲 HTTP 但不实现 /v1/models（非 vLLM 类服务）
      其它 4xx/5xx    → unhealthy；连接层失败 → status_code=0（不落库）
    返回的 ProbeResult.protocol 是探通后确认的协议（http/https）。
    """
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    async def _get(proto: str) -> tuple[int, float, str]:
        url = f"{proto}://{host}:{port}/v1/models"
        connector = aiohttp.TCPConnector(ssl=verify_ssl)
        async with aiohttp.ClientSession(connector=connector) as session:
            start = time.time()
            try:
                async with session.get(
                    url,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    elapsed_ms = (time.time() - start) * 1000
                    body = await resp.text()
                    return resp.status, elapsed_ms, body
            except asyncio.TimeoutError:
                return 0, (time.time() - start) * 1000, "Request timed out"
            except Exception as e:
                return 0, (time.time() - start) * 1000, str(e)

    proto = (protocol or "http").lower()
    if proto not in ("http", "https"):
        proto = "http"
    status_code, elapsed_ms, body = await _get(proto)
    if status_code == 0:
        # 与 _probe_endpoint 相同的协议误配兜底：完全无 HTTP 响应时换协议再试
        alt = "http" if proto == "https" else "https"
        alt_code, alt_ms, alt_body = await _get(alt)
        if alt_code > 0:
            proto, status_code, elapsed_ms, body = alt, alt_code, alt_ms, alt_body

    result = ProbeResult(
        deploy_id=deploy_id,
        endpoint=f"{proto}://{host}:{port}/v1/models",
        service_type="models",
        protocol=proto,
        response_time_ms=elapsed_ms,
        status_code=status_code,
        last_check=time.time(),
    )
    if status_code == 0:
        if "timed out" in body.lower():
            result.status = "timeout"
        else:
            result.status = "unhealthy"
        result.error = f"连接失败: {body[:200]}"
    elif status_code == 200:
        result.status = "healthy"
    elif status_code in (401, 403):
        result.status = "auth_failed"
        result.error = "API Key 认证失败"
    elif status_code in (404, 405):
        # 服务不实现 /v1/models：交给调用方回退到 POST 探测
        result.status = "unhealthy"
        result.error = f"/v1/models not implemented (HTTP {status_code})"
    else:
        result.status = "unhealthy"
        result.error = f"HTTP {status_code}: {body[:500]}"

    with _results_lock:
        prev = _probe_results.get(deploy_id)
        if result.status == "healthy":
            result.consecutive_successes = (prev.consecutive_successes + 1) if prev else 1
            result.consecutive_failures = 0
        else:
            result.consecutive_failures = (prev.consecutive_failures + 1) if prev else 1
            result.consecutive_successes = 0
        _probe_results[deploy_id] = result

    return result


MODELS_LISTING_UNSUPPORTED = "/v1/models not implemented"


async def run_lightweight_health_check(
    deploy_id: int,
    host: str,
    port: int,
    model_name: str,
    service_type: str = "chat",
    api_key: str = "",
    protocol: str = "http",
    verify_ssl: bool = False,
) -> dict:
    """自动巡检入口：GET /v1/models 优先，404/405（接口不存在）回退 POST 推理探测。

    与 run_health_check 的区别：全程不碰 SSH、不跑真实推理请求（除非服务
    不支持 /v1/models）。手动健康检查仍走 run_health_check（深度诊断）。
    """
    result = await probe_models_listing(
        deploy_id, host, port, api_key, protocol, verify_ssl
    )
    if not (result.status == "unhealthy" and MODELS_LISTING_UNSUPPORTED in (result.error or "")):
        return result.to_dict()

    # 服务不实现 /v1/models（部分自研/网关类服务）→ 回退原有 POST 探测
    if service_type == "embedding":
        fallback = await probe_embedding_service(
            deploy_id, host, port, model_name, api_key, protocol, verify_ssl
        )
    elif service_type == "rerank":
        fallback = await probe_rerank_service(
            deploy_id, host, port, model_name, api_key, protocol, verify_ssl
        )
    else:
        fallback = await probe_chat_service(
            deploy_id, host, port, model_name, api_key, protocol, verify_ssl
        )
    return fallback.to_dict()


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
    return await _probe_endpoint(
        deploy_id, host, port, model_name,
        path="/v1/embeddings",
        payload={"model": model_name, "input": "hello"},
        service_type="embedding",
        api_key=api_key, protocol=protocol, verify_ssl=verify_ssl,
    )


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
    return await _probe_endpoint(
        deploy_id, host, port, model_name,
        path="/v1/rerank",
        payload={"model": model_name, "query": "hello", "documents": ["world"]},
        service_type="rerank",
        api_key=api_key, protocol=protocol, verify_ssl=verify_ssl,
    )


def _protocol_confirmed_by_probe(protocol: str, result: ProbeResult) -> str:
    """只有拿到 HTTP 状态码的那次协议才算数，避免把失败的猜测写回去。"""
    found = (result.protocol or "").lower()
    if result.status_code > 0 and found in ("http", "https"):
        return found
    return protocol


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
    with _results_lock:
        # 占位写入保留历史连续计数：全新 ProbeResult 会把 counters 清零，
        # 后续 _probe_endpoint 读 prev 时拿到的永远是占位符 → 连续失败数
        # 永远不超过 1
        prev = _probe_results.get(deploy_id)
        _probe_results[deploy_id] = ProbeResult(
            deploy_id=deploy_id,
            status="starting",
            service_type=service_type,
            protocol=protocol,
            consecutive_failures=prev.consecutive_failures if prev else 0,
            consecutive_successes=prev.consecutive_successes if prev else 0,
        )

    if service_type == "embedding":
        result = await probe_embedding_service(
            deploy_id, host, port, model_name, api_key, protocol, verify_ssl
        )
        protocol = _protocol_confirmed_by_probe(protocol, result)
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
        protocol = _protocol_confirmed_by_probe(protocol, result)

    if result.status == "healthy":
        result.reachability = "external"
        with _results_lock:
            _probe_results[deploy_id] = result
        return result.to_dict()

    if (
        server is not None
        # 不再硬性要求 server.ssh_key：SSHService 在 key 为空时走默认
        # 认证链（ssh-agent / ~/.ssh/id_rsa），扫描/孪生都支持这条链，
        # 这里挡住会让走默认密钥的服务器永远探测不到「仅内部可达」状态
        and _external_failure_allows_internal_retry(result.status, result.status_code)
    ):
        protocol = _protocol_confirmed_by_probe(protocol, result)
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
                with _results_lock:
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
    with _results_lock:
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
