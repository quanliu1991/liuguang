import json
import logging
import re
import subprocess
import time
from typing import Optional

logger = logging.getLogger(__name__)

# Cache: {consul_host: {"token": str, "fetched_at": float}}
_acl_cache: dict[str, dict] = {}
_CACHE_TTL = 3600  # 1 hour

# Default fallback token
DEFAULT_CONSUL_TOKEN = "auto-generated-token"


class ConsulService:
    """Consul service for auto ACL detection, token caching, and service registration."""

    def detect_acl_token(self, consul_host: str, consul_port: int = 8500) -> Optional[str]:
        """Auto-detect Consul ACL token via kubectl ConfigMap.

        Runs: kubectl -n kube-public get cm midware-env -o yaml
        Parses ACL key from the ConfigMap data.

        Args:
            consul_host: Consul server address (used to determine cluster context)
            consul_port: Consul port (default 8500)

        Returns:
            ACL token string or None if detection failed
        """
        cache_key = f"{consul_host}:{consul_port}"

        # Check cache
        cached = _acl_cache.get(cache_key)
        if cached and (time.time() - cached["fetched_at"]) < _CACHE_TTL:
            logger.info(f"使用缓存的 Consul ACL Token for {consul_host}")
            return cached["token"]

        try:
            # Execute kubectl command
            cmd = "kubectl -n kube-public get cm midware-env -o json"
            result = subprocess.run(
                cmd,
                shell=True,
                capture_output=True,
                text=True,
                timeout=30,
            )

            if result.returncode != 0:
                logger.warning(f"kubectl 获取 ConfigMap 失败: {result.stderr}")
                return None

            data = json.loads(result.stdout)
            cm_data = data.get("data", {})

            # Try common key patterns
            for key_name in [
                "CONSUL_HTTP_TOKEN",
                "CONSUL_TOKEN",
                "ACL_TOKEN",
                "consul_token",
                "CONSUL_ACL_TOKEN",
                "consul_acl_token",
            ]:
                if key_name in cm_data:
                    token = cm_data[key_name].strip()
                    if token:
                        _acl_cache[cache_key] = {
                            "token": token,
                            "fetched_at": time.time(),
                        }
                        logger.info(f"成功从 ConfigMap 获取 Consul ACL Token (key={key_name})")
                        return token

            # Try to parse from any value that looks like a UUID/token
            # 必须做格式校验：midware-env 这类运维 ConfigMap 里满是长字符串
            # （镜像引用/JVM 参数/URL），无校验会把第一个 ≥20 字符的任意值
            # 当 token 缓存 1 小时，后续 Consul 注册全部 403
            _token_re = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
            for key, value in cm_data.items():
                token_candidate = value.strip()
                if len(token_candidate) >= 20 and _token_re.match(token_candidate):
                    _acl_cache[cache_key] = {
                        "token": token_candidate,
                        "fetched_at": time.time(),
                    }
                    logger.info(f"从 ConfigMap key '{key}' 获取 Consul Token")
                    return token_candidate

            logger.warning("ConfigMap 中未找到有效的 ACL Token")
            return None

        except subprocess.TimeoutExpired:
            logger.error("kubectl 命令超时")
            return None
        except json.JSONDecodeError:
            logger.error("kubectl 输出不是有效的 JSON")
            return None
        except Exception as e:
            logger.error(f"检测 Consul ACL Token 异常: {e}")
            return None

    def validate_token(self, consul_host: str, token: str, port: int = 8500) -> bool:
        """Validate if a Consul ACL token is working."""
        import requests

        try:
            url = f"http://{consul_host}:{port}/v1/agent/self"
            headers = {"X-Consul-Token": token}
            resp = requests.get(url, headers=headers, timeout=10)
            return resp.status_code == 200
        except Exception as e:
            logger.warning(f"Consul Token 验证失败: {e}")
            return False

    def get_token_source(self, consul_host: str, auto_detect: bool = True, port: int = 8500) -> tuple[str, str]:
        """Get the Consul token and its source.

        Returns:
            (token, source) where source is one of: "cache", "kubectl", "default"
        """
        if not auto_detect:
            return DEFAULT_CONSUL_TOKEN, "default"

        # 缓存键必须与 detect_acl_token 的写入键同构（host:port），
        # 否则非 8500 端口永远查不到缓存，每次都重跑 kubectl 子进程
        cache_key = f"{consul_host}:{port}"
        cached = _acl_cache.get(cache_key)
        if cached and (time.time() - cached["fetched_at"]) < _CACHE_TTL:
            return cached["token"], "cache"

        token = self.detect_acl_token(consul_host, port)
        if token:
            return token, "kubectl"

        return DEFAULT_CONSUL_TOKEN, "default"

    def clear_cache(self, consul_host: str | None = None):
        """Clear the ACL token cache."""
        if consul_host:
            keys_to_remove = [k for k in _acl_cache if k.startswith(consul_host)]
            for k in keys_to_remove:
                del _acl_cache[k]
        else:
            _acl_cache.clear()
        logger.info("Consul ACL Token 缓存已清除")


_consul_service: Optional[ConsulService] = None


def get_consul_service() -> ConsulService:
    global _consul_service
    if _consul_service is None:
        _consul_service = ConsulService()
    return _consul_service
