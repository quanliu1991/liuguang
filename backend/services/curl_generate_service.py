import json
import logging
import shlex
from typing import Optional

logger = logging.getLogger(__name__)


def effective_service_type_for_deploy(
    service_type: Optional[str],
    image: Optional[str],
    service_name: Optional[str],
    template_name: Optional[str],
) -> str:
    """
    Choose chat | embedding | rerank for curl/probes/UI.

    Deployments often persist service_type as default ``chat`` even when the image/name
    are clearly embedding (e.g. hb-embedding / hn-embedding). Preserve explicit
    embedding/rerank in DB; otherwise infer from artifacts.
    """
    st = (service_type or "chat").strip().lower()
    if st == "embedding":
        return "embedding"
    if st == "rerank":
        return "rerank"

    img = (image or "").lower()
    sn = (service_name or "").lower()
    tn = (template_name or "").lower()

    if "rerank" in img or "rerank" in sn or "rerank" in tn:
        return "rerank"

    if (
        "embedding" in img
        or "embeddding" in img
        or "hb-embed" in img
        or "/embedding" in img
        or "embedding" in sn
        or "embedding" in tn
        or tn.endswith("-embedding")
        or "vllm-embedding" in tn
    ):
        return "embedding"

    return st if st in ("chat", "custom") else "chat"


def generate_curl_command(
    host: str,
    port: int,
    model_name: str,
    service_type: str = "chat",
    api_key: str = "",
    protocol: str = "http",
    verify_ssl: bool = False,
) -> str:
    """Generate a curl command for the given service endpoint.

    Args:
        host: Server IP or hostname
        port: Service port
        model_name: Model name to query
        service_type: Type of service (chat | embedding | rerank)
        api_key: Optional API key for auth
        protocol: http or https
        verify_ssl: Whether to verify SSL certificates

    Returns:
        Formatted curl command string
    """
    ssl_flag = " -k" if not verify_ssl and protocol == "https" else ""
    # model_name / api_key 可能来自被扫描的外部容器（--served-model-name / env），
    # 内插进用户要复制执行的 shell 命令前必须转义，防止单引号破坏语法或注入。
    # -H 值是双引号包裹 → 内部双引号/$/`/反斜杠需按 POSIX 双引号规则转义；
    # -d payload 用单引号包裹 → shlex.quote（其内部会对 ' 做 '"'"' 处理）
    def _dq_escape(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")

    auth_header = (
        f'\n  -H "Authorization: Bearer {_dq_escape(api_key)}" \\'
        if api_key
        else ""
    )

    def _payload_arg(payload: dict) -> str:
        return shlex.quote(json.dumps(payload, indent=2))

    if service_type == "embedding":
        endpoint = f"{protocol}://{host}:{port}/v1/embeddings"
        payload = _payload_arg(
            {
                "model": model_name,
                "input": "hello",
            }
        )
        curl = (
            f'curl {endpoint}{ssl_flag} \\'
            f'\n  -H "Content-Type: application/json" \\'
            f'{auth_header}'
            f'\n  -d {payload}'
        )

    elif service_type == "rerank":
        endpoint = f"{protocol}://{host}:{port}/v1/rerank"
        payload = _payload_arg(
            {
                "model": model_name,
                "query": "hello",
                "documents": ["world"],
            }
        )
        curl = (
            f'curl {endpoint}{ssl_flag} \\'
            f'\n  -H "Content-Type: application/json" \\'
            f'{auth_header}'
            f'\n  -d {payload}'
        )

    else:  # chat
        endpoint = f"{protocol}://{host}:{port}/v1/chat/completions"
        payload = _payload_arg(
            {
                "model": model_name,
                "messages": [
                    {
                        "role": "user",
                        "content": "hello",
                    }
                ],
                "max_tokens": 10,
            }
        )
        curl = (
            f'curl {endpoint}{ssl_flag} \\'
            f'\n  -H "Content-Type: application/json" \\'
            f'{auth_header}'
            f'\n  -d {payload}'
        )

    logger.info(f"生成 curl 命令: {endpoint}")
    return curl


def generate_health_check_url(
    host: str,
    port: int,
    service_type: str = "chat",
    protocol: str = "http",
) -> str:
    """Generate health check URL for the service."""
    if service_type == "embedding":
        return f"{protocol}://{host}:{port}/v1/embeddings"
    elif service_type == "rerank":
        return f"{protocol}://{host}:{port}/v1/rerank"
    else:
        return f"{protocol}://{host}:{port}/v1/chat/completions"
