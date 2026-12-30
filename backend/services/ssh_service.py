import base64
import json
import logging
import os
import paramiko
import shlex
import time
from typing import Optional

logger = logging.getLogger(__name__)

# Shell snippet run inside container/pod: resolve PID for chat or embedding OpenAI-compatible servers.
INFERENCE_PGREP_INNER_SH = (
    'p=""; '
    "command -v pgrep >/dev/null 2>&1 && "
    'p=$(pgrep -fo openai.api_server 2>/dev/null || true); '
    '[ -z "$p" ] && p=$(pgrep -fo vllm.entrypoints.openai.api_server 2>/dev/null || true); '
    '[ -z "$p" ] && p=$(pgrep -fo vllm.entrypoints.openai.embedding_server 2>/dev/null || true); '
    '[ -z "$p" ] && p=$(pgrep -fo openai_embedding_server 2>/dev/null || true); '
    '[ -z "$p" ] && p=$(pgrep -fo embedding_server 2>/dev/null || true); '
    '[ -n "$p" ] && [ -r "/proc/$p/cmdline" ] && tr "\\0" "\\n" < "/proc/$p/cmdline" || true'
)


class SSHService:
    def __init__(self, host, username, key_path=None, key_content=None, port=22):
        self.host = host
        self.username = username
        self.port = port
        self.client = None
        self._connect(key_path, key_content)

    def _connect(self, key_path=None, key_content=None, password=None):
        try:
            self.client = paramiko.SSHClient()
            self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

            if password:
                self.client.connect(
                    hostname=self.host,
                    username=self.username,
                    password=password,
                    port=self.port,
                    timeout=10,
                )
            elif key_content:
                key_file = None
                for key_class in (
                    paramiko.RSAKey,
                    paramiko.DSSKey,
                    paramiko.ECDSAKey,
                    paramiko.Ed25519Key,
                ):
                    try:
                        from io import StringIO
                        key_file = key_class.from_private_key(StringIO(key_content))
                        break
                    except paramiko.SSHException:
                        continue
                if key_file is None:
                    raise ValueError("无法解析 SSH Key 内容")
                self.client.connect(
                    hostname=self.host,
                    username=self.username,
                    pkey=key_file,
                    port=self.port,
                    timeout=10,
                )
            elif key_path:
                self.client.connect(
                    hostname=self.host,
                    username=self.username,
                    key_filename=key_path,
                    port=self.port,
                    timeout=10,
                )
            else:
                self.client.connect(
                    hostname=self.host,
                    username=self.username,
                    port=self.port,
                    timeout=10,
                )
            logger.info(f"SSH 连接成功: {self.username}@{self.host}")
        except Exception as e:
            logger.error(f"SSH 连接失败: {self.host} - {str(e)}")
            raise

    def exec_command(self, command, timeout=120):
        """执行远程命令并等待退出码。

        paramiko 的 timeout 只作用于 socket 读；recv_exit_status() 等的是
        内部 status_event，不受该超时约束——远程命令挂死（kubectl 卡住、
        无 --max-time 的 curl 等）时调用线程会永久阻塞，进而杀死
        scan_scheduler / deploy_watch 的定时链（下一轮 Timer 在本轮返回后
        才排程）。这里用 exit_status_ready 轮询加墙钟硬超时兜底。
        """
        try:
            stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout)
            channel = stdout.channel

            deadline = time.time() + max(float(timeout or 120), 1.0)
            while not channel.exit_status_ready():
                if time.time() >= deadline:
                    try:
                        channel.close()
                    except Exception:
                        pass
                    raise TimeoutError(
                        f"远程命令超时 ({timeout}s) 未返回退出码: {command[:120]}"
                    )
                time.sleep(0.2)

            exit_code = stdout.channel.recv_exit_status()
            output = stdout.read().decode("utf-8", errors="replace")
            error = stderr.read().decode("utf-8", errors="replace")
            return exit_code, output, error
        except Exception as e:
            logger.error(f"执行命令失败: {command} - {str(e)}")
            raise

    def exec_command_stream(self, command, timeout=120):
        """流式执行命令，返回生成器逐行输出"""
        try:
            stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout)
            channel = stdout.channel
            channel.set_combine_stderr(True)

            for line in iter(lambda: stdout.readline(), ""):
                yield line.strip()

            exit_code = channel.recv_exit_status()
            if exit_code != 0:
                remaining = stderr.read().decode("utf-8", errors="replace")
                if remaining.strip():
                    yield f"[ERROR] {remaining.strip()}"
        except Exception as e:
            yield f"[ERROR] 执行命令失败: {str(e)}"

    def check_container_status(self, service_name):
        """检查容器运行状态"""
        try:
            stdin, stdout, stderr = self.client.exec_command(
                f"docker inspect {shlex.quote(service_name)} --format='{{{{.State.Status}}}}'"
            )
            stdout.channel.recv_exit_status()
            status = stdout.read().decode("utf-8", errors="replace").strip().strip("'")
            return status
        except Exception:
            return "unknown"

    def get_gpu_processes(self):
        """通过 nvidia-smi 获取每个 GPU 上运行的进程信息
        
        Returns:
            list of dict: [
                {
                    "gpu_id": 0,
                    "pid": 12345,
                    "gpu_mem": "10240MiB",
                    "gpu_mem_mi": 10240,
                },
                ...
            ]
        """
        try:
            cmd = "nvidia-smi --query-compute-apps=gpu_uuid,gpu_bus_id,pid,used_gpu_memory --format=csv,noheader,nounits"
            exit_code, output, error = self.exec_command(cmd)
            if exit_code != 0:
                logger.debug(f"nvidia-smi 获取进程失败: {error}")
                return None  # 失败与「没有进程」区分开，避免误触发自动清理

            # Also get GPU index mapping
            cmd_index = "nvidia-smi --query-gpu=index,uuid --format=csv,noheader"
            _, output_index, _ = self.exec_command(cmd_index)
            uuid_to_index = {}
            for line in output_index.strip().split("\n"):
                line = line.strip()
                if not line:
                    continue
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 2:
                    uuid_to_index[parts[1]] = int(parts[0])

            processes = []
            for line in output.strip().split("\n"):
                line = line.strip()
                if not line:
                    continue
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 4:
                    # 逐行容错：MIG/部分驱动下 used_gpu_memory 会输出
                    # [N/A] / [Not Supported]，一行解析失败不该废掉整轮
                    # （此前 int() 崩溃 → 返回 [] → 所有不在此列的部署
                    #  被误判 missing）
                    try:
                        gpu_uuid = parts[0]
                        pid = int(parts[2])
                        used_mem = int(float(parts[3]))  # MiB
                    except ValueError:
                        logger.debug(f"nvidia-smi 行解析跳过: {line[:80]}")
                        continue

                    gpu_id = uuid_to_index.get(gpu_uuid, 0)
                    processes.append({
                        "gpu_id": gpu_id,
                        "pid": pid,
                        "gpu_mem_mi": used_mem,
                    })
            return processes
        except Exception as e:
            logger.error(f"获取 GPU 进程失败: {str(e)}")
            return None  # 与「没有进程」区分开，避免误触发自动清理

    def get_pid_container_info(self, pid):
        """通过 PID 查找所属的容器信息

        Returns:
            dict: {
                "name": str - 容器名,
                "container_id": str - 容器 ID,
                "runtime": str - "docker" or "containerd",
            }
            或 None 如果未找到
        """
        try:
            # Method 1: Check cgroup (supports multiple cgroup formats)
            cmd = f"cat /proc/{pid}/cgroup 2>/dev/null | head -5"
            exit_code, output, _ = self.exec_command(cmd, timeout=10)
            if exit_code == 0 and output.strip():
                cgroup = output.strip()

                # Docker cgroupfs format: ...:/docker/<container_id>
                if "/docker/" in cgroup:
                    container_id = cgroup.split("/docker/")[-1].strip()
                    return self._resolve_docker_container(container_id[:64])

                # Docker systemd cgroup driver: ...:/system.slice/docker-<container_id>.scope
                import re
                docker_scope_match = re.search(r'docker-([0-9a-f]{64})\.scope', cgroup)
                if docker_scope_match:
                    return self._resolve_docker_container(docker_scope_match.group(1))

                # K8s containerd cgroup format: .../cri-containerd-<container_id>.scope
                if "cri-containerd-" in cgroup:
                    for line in cgroup.split("\n"):
                        if "cri-containerd-" in line:
                            parts = line.split("cri-containerd-")
                            if len(parts) > 1:
                                container_id = parts[1].split(".")[0]
                                k8s_name = self._inspect_k8s_container_name(container_id)
                                if k8s_name:
                                    return {
                                        "name": k8s_name,
                                        "container_id": container_id[:12],
                                        "runtime": "containerd",
                                    }
                                break

                # Containerd non-K8s format: .../cri-containerd.containerd.sock/<container_id>
                containerd_match = re.search(r'containerd[^\n]*[/]([0-9a-f]{64})', cgroup)
                if containerd_match:
                    container_id = containerd_match.group(1)
                    k8s_name = self._inspect_k8s_container_name(container_id)
                    if k8s_name:
                        return {
                            "name": k8s_name,
                            "container_id": container_id[:12],
                            "runtime": "containerd",
                        }

            # Method 2: Use docker ps --format to find PID via /proc
            cmd_ps = (
                f"docker ps -q | while read cid; do "
                f"  docker top $cid -eo pid 2>/dev/null | grep -q '^{pid}$' && echo $cid; "
                f"done"
            )
            _, ps_output, _ = self.exec_command(cmd_ps, timeout=30)
            if ps_output.strip():
                for line in reversed(ps_output.strip().split("\n")):
                    cid = line.strip()
                    # docker ps -q 输出 64 位全长 ID（12 位截断只出现在表格视图），
                    # 旧的 len==12 判断让 Method 2 永远匹配不到
                    if len(cid) >= 12 and all(c in '0123456789abcdef' for c in cid):
                        cmd_name = f"docker inspect --format='{{{{.Name}}}}' {cid}"
                        _, name_output, _ = self.exec_command(cmd_name, timeout=10)
                        name = name_output.strip().lstrip("/")
                        if name:
                            return {
                                "name": name,
                                "container_id": cid[:12],
                                "runtime": "docker",
                            }
                        break

            # Method 3: Use nsenter to check PID's mount namespace and match with container
            cmd_ns = f"ls -l /proc/{pid}/ns/mnt 2>/dev/null"
            _, ns_output, _ = self.exec_command(cmd_ns, timeout=10)
            if ns_output.strip():
                # Extract the mount namespace inode number
                ns_match = re.search(r'\[(\d+)\]', ns_output)
                if ns_match:
                    target_inode = ns_match.group(1)
                    # Compare with all running containers' mount namespace inodes
                    cmd_find = (
                        f"docker ps -q | while read cid; do "
                        f"  pid=$(docker inspect --format='{{{{.State.Pid}}}}' $cid 2>/dev/null); "
                        f"  if [ -n \"$pid\" ] && [ \"$pid\" != \"0\" ]; then "
                        f"    inode=$(ls -l /proc/$pid/ns/mnt 2>/dev/null | grep -o '\\[[0-9]*\\]' | tr -d '[]'); "
                        f"    if [ \"$inode\" = \"{target_inode}\" ]; then echo $cid; fi; "
                        f"  fi; "
                        f"done"
                    )
                    _, found_output, _ = self.exec_command(cmd_find, timeout=30)
                    if found_output.strip():
                        cid = found_output.strip().split("\n")[-1].strip()
                        if cid:
                            cmd_name = f"docker inspect --format='{{{{.Name}}}}' {cid}"
                            _, name_output, _ = self.exec_command(cmd_name, timeout=10)
                            name = name_output.strip().lstrip("/")
                            if name:
                                return {
                                    "name": name,
                                    "container_id": cid[:12],
                                    "runtime": "docker",
                                }

            return None
        except Exception:
            return None

    def _resolve_docker_container(self, container_id):
        """通过 container_id 获取容器名"""
        try:
            cmd_name = f"docker inspect --format='{{{{.Name}}}}' {container_id[:12]}"
            _, name_output, _ = self.exec_command(cmd_name, timeout=10)
            name = name_output.strip().lstrip("/")
            if name:
                return {
                    "name": name,
                    "container_id": container_id[:12],
                    "runtime": "docker",
                }
        except Exception:
            pass
        return None

    def _inspect_k8s_container_name(self, container_id):
        """通过 crictl inspect 获取 K8s 容器名"""
        try:
            self.exec_command(
                "echo 'import json,sys;d=json.load(sys.stdin);print(d.get(\"status\",{}).get(\"metadata\",{}).get(\"name\",\"\"))' > /tmp/_k8s.py",
                timeout=5,
            )
            cmd = f"crictl inspect {container_id} 2>/dev/null | python3 /tmp/_k8s.py 2>/dev/null"
            _, crictl_out, _ = self.exec_command(cmd, timeout=15)
            return crictl_out.strip() or None
        except Exception:
            return None

    def inspect_k8s_container(self, container_id):
        """检查 K8s containerd 容器的配置信息
        
        Args:
            container_id: containerd container ID (12 chars)
        
        Returns:
            dict with name, image, env, model_path, port, gpus, running, status
            or None if not found
        """
        try:
            container_name = self._inspect_k8s_container_name(container_id)
            if not container_name:
                return None

            # Get env vars via crictl exec
            _, env_out, _ = self.exec_command(
                f"crictl exec {container_id} env 2>/dev/null",
                timeout=15,
            )
            env_list = []
            env_dict = {}
            for line in env_out.strip().split("\n"):
                line = line.strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    env_list.append(line)
                    env_dict[k] = v

            # Extract PORT
            port = None
            for key in ["PORT", "port"]:
                if key in env_dict:
                    try:
                        port = int(env_dict[key])
                        break
                    except (ValueError, TypeError):
                        pass

            # Extract MODEL path
            model_path = env_dict.get("MODEL", "") or env_dict.get("model_path", "")

            # Extract GPU info from CUDA_VISIBLE_DEVICES
            gpus = []
            cuda = env_dict.get("CUDA_VISIBLE_DEVICES", "")
            if cuda:
                gpus = [x.strip() for x in cuda.split(",") if x.strip()]
            
            # Get GPU count from TENSOR_PARALLEL_SIZE as fallback
            tp = env_dict.get("TENSOR_PARALLEL_SIZE", "")
            if not gpus and tp:
                try:
                    tp_int = int(tp)
                    gpus = list(range(tp_int))
                except (ValueError, TypeError):
                    pass

            # Get image
            self.exec_command(
                "echo 'import json,sys;d=json.load(sys.stdin);print(d.get(\"status\",{}).get(\"image\",{}).get(\"image\",\"\"))' > /tmp/_k8s2.py",
                timeout=5,
            )
            _, img_out, _ = self.exec_command(
                f"crictl inspect {container_id} 2>/dev/null | python3 /tmp/_k8s2.py 2>/dev/null",
                timeout=15,
            )
            image = img_out.strip() or "unknown"

            pod_ip = ""
            _, raw_inspect, _ = self.exec_command(
                f"crictl inspect {container_id} 2>/dev/null",
                timeout=20,
            )
            if raw_inspect.strip():
                try:
                    import json as _json
                    d_ins = _json.loads(raw_inspect)
                    st = d_ins.get("status", {})
                    net = st.get("network", {})
                    addrs = net.get("ipAddresses") or []
                    if isinstance(addrs, list) and addrs:
                        pod_ip = addrs[0] if isinstance(addrs[0], str) else addrs[0].get("ip", "")
                    elif net.get("ip"):
                        pod_ip = str(net["ip"])
                except Exception:
                    pass

            return {
                "name": container_name,
                "image": image,
                "env": env_list,
                "model_path": model_path,
                "port": port,
                "internal_listen_port": port,
                "published_ports": {},
                "network_mode": "k8s_containerd",
                "container_ipv4": pod_ip,
                "pod_ip": pod_ip,
                "gpus": gpus,
                "running": True,
                "status": "running",
                "mounts": [],
                "command": [],
                "entrypoint": [],
                "argv": [],
            }
        except Exception as e:
            logger.error(f"检查 K8s 容器失败: {str(e)}")
            return None

    @staticmethod
    def _pick_pod_container_name(containers_spec: list, name_hint: str) -> str:
        if not containers_spec:
            return ""
        hint_l = (name_hint or "").strip().lower()
        for c in containers_spec:
            cn = (c.get("name") or "").strip()
            if hint_l and hint_l in cn.lower():
                return cn
        for keyword in ("inference", "worker", "model", "serve", "main", "api"):
            for c in containers_spec:
                cn = (c.get("name") or "").lower()
                if keyword in cn:
                    return c.get("name") or ""
        return str(containers_spec[0].get("name") or "")

    def _score_pod_match(self, hint: str, meta: dict, pname: str) -> int:
        if not pname or not hint:
            return 0
        hint_l = hint.lower()
        pname_l = pname.lower()
        score = 0
        if pname == hint:
            score = 100
        elif pname.startswith(hint + "-"):
            score = 95
        elif hint in pname:
            score = 80
        elif hint_l in pname_l:
            score = 70
        labels = meta.get("labels") or {}
        for lk in ("app", "app.kubernetes.io/name", "k8s-app", "das-service", "service"):
            lv = labels.get(lk)
            if not lv:
                continue
            if lv == hint or hint in str(lv):
                score = max(score, 88)
            elif hint_l in str(lv).lower():
                score = max(score, 68)
        if score > 0:
            return score

        # Fallback: hyphen tokens + "embedding" alias (hb/k8s pod names often omit full hint).
        tokens = [t for t in hint_l.replace("_", "-").split("-") if len(t) >= 4]
        if "embedding" in hint_l and "embedding" not in tokens:
            tokens.append("embedding")
        dedup: list[str] = []
        for t in tokens:
            if t not in dedup:
                dedup.append(t)
        acc = 0
        for t in dedup:
            if t in pname_l:
                acc += 38
        for t in dedup:
            for _lk, lv in labels.items():
                if isinstance(lv, str) and t in lv.lower():
                    acc += 42
                    break
        return min(acc, 80)

    def kubectl_find_running_pod(self, name_hint: str) -> Optional[dict]:
        """
        Find a Running pod across namespaces whose name or labels match name_hint.
        Requires kubectl + credentials on the SSH host.
        """
        hint = (name_hint or "").strip()
        if not hint:
            return None
        cmd = "kubectl get pods -A -o json"
        exit_code, output, stderr = self.exec_command(cmd, timeout=90)
        if exit_code != 0:
            logger.warning(
                "kubectl get pods failed hint=%r exit=%s stderr=%s",
                hint,
                exit_code,
                (stderr or "")[:400],
            )
            return None
        if not (output or "").strip():
            logger.warning("kubectl get pods empty output hint=%r", hint)
            return None
        try:
            data = json.loads(output)
        except json.JSONDecodeError:
            return None
        best: Optional[dict] = None
        best_score = 0
        for item in data.get("items") or []:
            meta = item.get("metadata") or {}
            status = item.get("status") or {}
            if status.get("phase") != "Running":
                continue
            pname = meta.get("name") or ""
            sc = self._score_pod_match(hint, meta, pname)
            if sc <= 0:
                continue
            spec = item.get("spec") or {}
            containers_spec = spec.get("containers") or []
            cname = self._pick_pod_container_name(containers_spec, hint)
            if sc > best_score:
                best_score = sc
                best = {
                    "namespace": meta.get("namespace") or "default",
                    "pod_name": pname,
                    "container_name": cname,
                }
        if best is None:
            logger.warning(
                "kubectl_find_running_pod: no Running pod matched hint=%r (parsed OK)",
                hint,
            )
        return best

    def docker_find_container_for_deploy(self, name_hint: str, host_port: int) -> Optional[str]:
        """
        When docker inspect(service_name) fails and kubectl finds no pod, pick a running
        container by published host port (e.g. :42002->...) plus name/image hint scoring.
        """
        hint = (name_hint or "").strip()
        hp = int(host_port) if host_port else 0
        names_publish: list[str] = []
        if hp > 0:
            for filt in (f"publish={hp}/tcp", f"publish={hp}"):
                ec, out, _ = self.exec_command(
                    f"docker ps --filter {shlex.quote(filt)} --format '{{{{.Names}}}}'",
                    timeout=25,
                )
                if ec == 0 and (out or "").strip():
                    names_publish = [ln.strip() for ln in out.splitlines() if ln.strip()]
                    if names_publish:
                        break
        if names_publish:
            if len(names_publish) == 1:
                return names_publish[0]
            best_n: Optional[str] = None
            best_sc = -1
            for pname in names_publish:
                sc = self._score_pod_match(hint, {}, pname)
                if sc > best_sc:
                    best_sc = sc
                    best_n = pname
            return best_n or names_publish[0]

        containers = self.list_containers()
        best: Optional[str] = None
        best_key = (-1, -1)
        hint_l = hint.lower()
        for c in containers:
            pname = (c.get("name") or "").strip()
            if not pname:
                continue
            ports = (c.get("ports") or "").strip()
            image_l = (c.get("image") or "").lower()
            port_hit = hp > 0 and f":{hp}->" in ports
            sc = self._score_pod_match(hint, {}, pname)
            img_boost = False
            for tok in ("embedding", "embed", "bge"):
                if tok in hint_l and tok in image_l:
                    img_boost = True
                    sc = max(sc, 48)
                    break
            if not port_hit and sc <= 0:
                continue
            tier = 2 if port_hit else 1
            adj = sc + (8 if img_boost else 0)
            key = (tier, adj)
            if key > best_key:
                best_key = key
                best = pname
        return best

    def exec_crictl_container_inference_argv(self, container_id: str) -> Optional[list[str]]:
        """Same as docker exec pgrep path, but for containerd (crictl) workloads."""
        if not (container_id or "").strip():
            return None
        cid = shlex.quote(container_id.strip())
        inner = INFERENCE_PGREP_INNER_SH
        cmd = f"crictl exec {cid} sh -c {shlex.quote(inner)}"
        try:
            exit_code, output, _ = self.exec_command(cmd, timeout=30)
            if exit_code != 0 or not (output or "").strip():
                return None
            parts = [ln.strip() for ln in output.strip().split("\n") if ln.strip()]
            return parts if len(parts) >= 3 else None
        except Exception as e:
            logger.debug("exec_crictl_container_inference_argv failed: %s", e)
            return None

    def crictl_pick_container_for_hint(self, name_hint: str, _host_port: int) -> Optional[str]:
        """
        Find a Running containerd (Kubernetes) container whose pod name / labels match hint.
        Used when docker+kubectl paths miss but GPU scan showed a containerd workload.
        """
        hint = (name_hint or "").strip()
        exit_code, output, _ = self.exec_command(
            "crictl ps --state Running -o json 2>/dev/null",
            timeout=45,
        )
        if exit_code != 0 or not (output or "").strip():
            return None
        try:
            data = json.loads(output)
        except json.JSONDecodeError:
            return None
        items = data.get("containers") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return None
        best_id: Optional[str] = None
        best_sc = -1
        hint_l = hint.lower()
        for c in items:
            cid = (c.get("id") or "").strip()
            if not cid:
                continue
            labels = dict(c.get("labels") or {})
            meta = c.get("metadata") or {}
            cname = (meta.get("name") or "").strip()
            pod_name = (
                labels.get("io.kubernetes.pod.name")
                or labels.get("io.kubernetes.cri.pod-name")
                or ""
            )
            pname = (pod_name or cname or "").strip() or cid[:12]
            sc = self._score_pod_match(hint, {"labels": labels}, pname)
            image_raw = c.get("imageRef") or c.get("image")
            if isinstance(image_raw, dict):
                image_ref = str(image_raw.get("image") or "").lower()
            else:
                image_ref = str(image_raw or "").lower()
            for tok in ("embedding", "embed", "bge"):
                if tok in hint_l and tok in image_ref:
                    sc = max(sc, 52)
                    break
            if sc <= 0:
                continue
            if sc > best_sc:
                best_sc = sc
                best_id = cid
        return best_id

    def kubectl_pod_runtime_inspect(
        self,
        namespace: str,
        pod_name: str,
        container_name: str,
    ) -> Optional[dict]:
        """
        Build a dict aligned with docker inspect_container() for merge_inference_flags /
        resolve_effective_port (K8s workload).
        """
        ns = shlex.quote(namespace)
        pn = shlex.quote(pod_name)
        cmd = f"kubectl get pod -n {ns} {pn} -o json 2>/dev/null"
        exit_code, output, _ = self.exec_command(cmd, timeout=45)
        if exit_code != 0 or not (output or "").strip():
            return None
        try:
            pod = json.loads(output)
        except json.JSONDecodeError:
            return None
        spec = pod.get("spec") or {}
        status = pod.get("status") or {}
        phase = status.get("phase") or ""
        running = phase == "Running"
        containers_spec = spec.get("containers") or []
        cname = container_name or self._pick_pod_container_name(containers_spec, pod_name)
        sel = None
        for c in containers_spec:
            if c.get("name") == cname:
                sel = c
                break
        if sel is None and containers_spec:
            sel = containers_spec[0]
            cname = sel.get("name") or cname
        if sel is None:
            return None

        env_list: list[str] = []
        env_dict: dict[str, str] = {}
        for e in sel.get("env") or []:
            ek = e.get("name")
            if not ek:
                continue
            ev = e.get("value")
            if ev is None:
                env_list.append(f"{ek}=")
                env_dict[ek] = ""
            else:
                env_list.append(f"{ek}={ev}")
                env_dict[ek] = ev

        cmd_list = list(sel.get("command") or [])
        args_list = list(sel.get("args") or [])
        argv = cmd_list + args_list

        internal_listen_port = None
        for line in env_list:
            if line.startswith("PORT="):
                try:
                    internal_listen_port = int(line.split("=", 1)[1])
                except (ValueError, TypeError):
                    pass
                break
        if internal_listen_port is None:
            for p in sel.get("ports") or []:
                cp = p.get("containerPort")
                if cp is not None:
                    try:
                        internal_listen_port = int(cp)
                        break
                    except (TypeError, ValueError):
                        pass

        gpus: list = []
        cuda_val = env_dict.get("CUDA_VISIBLE_DEVICES", "") or env_dict.get("NVIDIA_VISIBLE_DEVICES", "")
        if cuda_val and cuda_val != "all":
            gpus = [x.strip() for x in cuda_val.split(",") if x.strip()]

        host_network = bool(spec.get("hostNetwork"))
        network_mode = "host" if host_network else "k8s"

        pod_ip = status.get("podIP") or ""

        published_ports: dict[str, int] = {}
        port_bindings_detail: list = []

        port_val = None
        if published_ports:
            port_val = next(iter(published_ports.values()))
        if port_val is None:
            port_val = internal_listen_port

        meta = pod.get("metadata") or {}
        uid = meta.get("uid") or ""

        return {
            "name": pod_name,
            "id": uid[:12] if uid else "",
            "image": sel.get("image") or "",
            "status": phase or "unknown",
            "running": running,
            "created_at": meta.get("creationTimestamp", "") or "",
            "gpus": gpus,
            "port": port_val,
            "internal_listen_port": internal_listen_port,
            "published_ports": published_ports,
            "port_bindings_detail": port_bindings_detail,
            "network_mode": network_mode,
            "container_ipv4": pod_ip,
            "env": env_list,
            "mounts": [],
            "command": args_list,
            "entrypoint": cmd_list,
            "argv": argv,
            "model_path": env_dict.get("MODEL") or "",
            "model_name_from_host": None,
            "k8s_namespace": namespace,
            "k8s_pod": pod_name,
            "k8s_container": cname,
        }

    def exec_k8s_container_inference_argv(
        self,
        namespace: str,
        pod_name: str,
        container_name: str,
    ) -> Optional[list[str]]:
        """Same as docker-side pgrep+cmdline, via kubectl exec."""
        inner = INFERENCE_PGREP_INNER_SH
        ns = shlex.quote(namespace)
        pn = shlex.quote(pod_name)
        base = f"kubectl exec -n {ns} {pn}"
        cn = (container_name or "").strip()
        if cn:
            base += f" -c {shlex.quote(cn)}"
        remote = f"{base} -- sh -c {shlex.quote(inner)}"
        try:
            exit_code, output, _ = self.exec_command(remote, timeout=45)
            if exit_code != 0 or not (output or "").strip():
                return None
            parts = [ln.strip() for ln in output.strip().split("\n") if ln.strip()]
            return parts if len(parts) >= 3 else None
        except Exception as e:
            logger.debug("exec_k8s_container_inference_argv failed: %s", e)
            return None

    def remote_curl_post_json(
        self,
        url: str,
        payload: dict,
        bearer_token: str = "",
        insecure: bool = False,
        timeout_sec: int = 45,
    ) -> tuple[int, str, float]:
        """POST JSON to URL using curl on the remote host (via SSH)."""
        import uuid

        rid = uuid.uuid4().hex[:12]
        remote_path = f"/tmp/lg_probe_{rid}.json"
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        try:
            self.upload_content(body, remote_path)
        except Exception as e:
            logger.warning("remote_curl_post_json upload failed: %s", e)
            return 0, str(e), 0.0

        uq = shlex.quote(url)
        rp = shlex.quote(remote_path)
        auth = ""
        if bearer_token:
            auth = f"-H {shlex.quote('Authorization: Bearer ' + bearer_token)} "
        kflag = "-k " if insecure else ""
        cmd = (
            f"CODE=$(curl -sS {kflag}--connect-timeout 12 --max-time {timeout_sec} "
            f"-o /dev/null -w '%{{http_code}}' -X POST {uq} "
            f"-H 'Content-Type: application/json' {auth}"
            f"--data-binary @{rp}); "
            f"rm -f {rp}; "
            f"echo \"$CODE\""
        )
        start = time.time()
        _ec, out, err = self.exec_command(cmd, timeout=timeout_sec + 25)
        elapsed_ms = (time.time() - start) * 1000
        raw = (out or "").strip()
        msg = (err or "").strip()
        tail = raw.split("\n")[-1].strip() if raw else ""
        try:
            code = int(tail)
        except ValueError:
            code = 0
            if not msg:
                msg = tail or "curl failed"
        return code, msg, elapsed_ms

    def remote_curl_get(
        self,
        url: str,
        bearer_token: str = "",
        insecure: bool = False,
        timeout_sec: int = 20,
    ) -> tuple[int, str, float]:
        """GET URL via curl on remote host; returns (http_code, stderr_or_msg, elapsed_ms)."""
        uq = shlex.quote(url)
        auth = ""
        if bearer_token:
            auth = f"-H {shlex.quote('Authorization: Bearer ' + bearer_token)} "
        kflag = "-k " if insecure else ""
        cmd = (
            f"CODE=$(curl -sS {kflag}--connect-timeout 10 --max-time {timeout_sec} "
            f"-o /dev/null -w '%{{http_code}}' -X GET {uq} {auth}); "
            f"echo \"$CODE\""
        )
        start = time.time()
        _ec, out, err = self.exec_command(cmd, timeout=timeout_sec + 15)
        elapsed_ms = (time.time() - start) * 1000
        raw = (out or "").strip()
        msg = (err or "").strip()
        tail = raw.split("\n")[-1].strip() if raw else ""
        try:
            code = int(tail)
        except ValueError:
            code = 0
            if not msg:
                msg = tail or "curl GET failed"
        return code, msg, elapsed_ms

    def remote_curl_get_with_body(
        self,
        url: str,
        bearer_token: str = "",
        insecure: bool = False,
        timeout_sec: int = 25,
    ) -> tuple[int, str, float]:
        """GET URL on remote host; returns (http_code, response_body, elapsed_ms)."""
        uq = shlex.quote(url)
        auth = ""
        if bearer_token:
            auth = f"-H {shlex.quote('Authorization: Bearer ' + bearer_token)} "
        kflag = "-k " if insecure else ""
        sep = "__LGHC_BODY_CODE_SEP__"
        cmd = (
            f"curl -sS {kflag}--connect-timeout 10 --max-time {timeout_sec} "
            f"-X GET {uq} {auth}"
            f"-w '\\n{sep}\\n%{{http_code}}'"
        )
        start = time.time()
        _ec, raw, err = self.exec_command(cmd, timeout=timeout_sec + 20)
        elapsed_ms = (time.time() - start) * 1000
        text = raw or ""
        if sep not in text:
            return 0, (text.strip() or err or "").strip(), elapsed_ms
        body_part, rest = text.rsplit(sep, 1)
        body = body_part.strip()
        tail = rest.strip().splitlines()[-1].strip() if rest.strip() else ""
        try:
            code = int(tail)
        except ValueError:
            code = 0
        return code, body, elapsed_ms

    def read_remote_file(self, remote_path):
        """读取远程文件内容"""
        try:
            cmd = f"cat {remote_path}"
            exit_code, output, error = self.exec_command(cmd, timeout=30)
            if exit_code == 0:
                return output
            return None
        except Exception:
            return None

    def list_containers(self):
        """获取所有运行中的容器列表 (docker ps)"""
        try:
            cmd = "docker ps --format '{{.ID}}|{{.Names}}|{{.Image}}|{{.Status}}|{{.Ports}}'"
            exit_code, output, error = self.exec_command(cmd)
            if exit_code != 0:
                logger.error(f"docker ps 执行失败: {error}")
                return []

            containers = []
            for line in output.strip().split("\n"):
                line = line.strip()
                if not line:
                    continue
                parts = line.split("|", 4)
                if len(parts) >= 4:
                    containers.append({
                        "id": parts[0],
                        "name": parts[1],
                        "image": parts[2],
                        "status": parts[3],
                        "ports": parts[4] if len(parts) > 4 else "",
                    })
            return containers
        except Exception as e:
            logger.error(f"列出容器失败: {str(e)}")
            return []

    def _resolve_model_dir(self, root_path: str) -> str:
        """挂载点是模型"根目录"（如 /data/models）时，找出其下唯一的子目录作为真实模型目录。

        场景：容器 CMD 用 `vllm serve /workspace/llm_models/<model_name>` 启动，
        /data/models -> /workspace/llm_models 是父目录挂载。
        仅当根目录下恰好有 1 个子目录（且该子目录包含模型文件特征）时返回，
        否则返回空字符串（让上层走 generic-name 兜底逻辑）。
        """
        if not root_path:
            return ""
        try:
            # 只取一层子目录；safetensors/bin/pt 任一即视为模型目录
            cmd = (
                f"find {root_path} -mindepth 1 -maxdepth 2 -type f "
                f"\\( -name '*.safetensors' -o -name '*.bin' -o -name '*.pt' \\) "
                f"-printf '%h\\n' 2>/dev/null | sort -u | head -1"
            )
            exit_code, output, _ = self.exec_command(cmd, timeout=15)
            if exit_code != 0:
                return ""
            first_dir = output.strip().split("\n")[0].strip() if output.strip() else ""
            return first_dir if first_dir else ""
        except Exception:
            return ""

    def inspect_container(self, container_name):
        """获取容器完整配置信息 (docker inspect)"""
        try:
            cmd = f"docker inspect {shlex.quote(container_name)}"
            exit_code, output, error = self.exec_command(cmd)
            if exit_code != 0:
                err_text = f"{error or ''} {output or ''}"
                logger.error(f"docker inspect 执行失败: {error}")
                # 只有明确「对象不存在」才当成容器没了；daemon/权限错误必须抛出，
                # 否则扫描清理会把探测失败当成容器消失。
                if "No such object" in err_text or "No such container" in err_text:
                    return None
                raise RuntimeError(f"docker inspect 失败: {error or output or exit_code}")

            data = json.loads(output)
            if not data:
                return None

            c = data[0]
            config = c.get("Config", {})
            host_config = c.get("HostConfig", {})
            state = c.get("State", {})
            mounts = c.get("Mounts", [])

            # Extract GPU information
            gpus = []
            env_vars = config.get("Env", [])
            env_dict = {}
            for e in env_vars:
                if "=" in e:
                    k, v = e.split("=", 1)
                    env_dict[k] = v

            device_requests = host_config.get("DeviceRequests", [])
            if device_requests:
                for req in device_requests:
                    capabilities = req.get("Capabilities", [])
                    for cap_group in capabilities:
                        for cap in cap_group:
                            if cap == "gpu" or cap == "nvidia":
                                gpus = req.get("DeviceIDs", [])
                                break

            # Fallback: check CUDA_VISIBLE_DEVICES or NVIDIA_VISIBLE_DEVICES
            if not gpus:
                cuda_val = env_dict.get("CUDA_VISIBLE_DEVICES", "")
                nvidia_val = env_dict.get("NVIDIA_VISIBLE_DEVICES", "")
                visible = cuda_val or nvidia_val
                if visible and visible != "all":
                    gpus = [x.strip() for x in visible.split(",") if x.strip()]

            # Internal listener port from env (container-side)
            internal_listen_port = None
            for env in env_vars:
                if env.startswith("PORT="):
                    try:
                        internal_listen_port = int(env.split("=", 1)[1])
                    except (ValueError, TypeError):
                        pass
                    break

            # Published ports: container TCP port -> host port (+ HostIp for reachability)
            published_ports = {}
            port_bindings_detail = []
            port_bindings = host_config.get("PortBindings") or {}
            for container_port_key, bindings in port_bindings.items():
                if not bindings:
                    continue
                inner = container_port_key.split("/")[0].strip()
                for b in bindings:
                    hp = (b or {}).get("HostPort")
                    hip = (b or {}).get("HostIp") or "0.0.0.0"
                    if hp and inner.isdigit():
                        published_ports[inner] = int(hp)
                        port_bindings_detail.append({
                            "container_port": inner,
                            "host_port": int(hp),
                            "host_ip": hip,
                        })

            # Legacy single port: prefer first published host port, else internal env port
            port = None
            if published_ports:
                port = next(iter(published_ports.values()))
            if port is None:
                port = internal_listen_port

            network_mode = host_config.get("NetworkMode") or ""

            container_ipv4 = ""
            ns = c.get("NetworkSettings") or {}
            nets = ns.get("Networks") or {}
            for _net_name, net_conf in nets.items():
                ip = (net_conf or {}).get("IPAddress") or ""
                if ip and ip != "":
                    container_ipv4 = ip
                    break

            # Extract model path from mounts (both /opt/models/ and /workspace/)
            # Containers may have multiple mounts; skip auxiliary ones like logs/cache/tmp
            skip_dest_patterns = {"logs", "tmp", "cache", "cache_fsm", "config", "data"}
            # "通用父目录" — 容器把整个模型根目录（如 /data/models）挂到 /workspace/llm_models，
            # 真正的模型目录是其下唯一的子目录。需要 SSH 探测子目录才能拿到准确模型名。
            generic_root_names = {"llm_models", "models", "model", "data", "workspace", "opt", "home"}
            model_path = None
            model_name_from_host = None
            for mount in mounts:
                dest = mount.get("Destination", "")
                source = mount.get("Source", "")
                if "/opt/models/" in dest or "/workspace/" in dest:
                    if not source:
                        continue
                    # Skip auxiliary mounts (logs, cache, tmp, etc.)
                    dest_base = dest.rstrip("/").split("/")[-1].lower()
                    if dest_base in skip_dest_patterns:
                        continue
                    model_path = source
                    model_name_from_host = source.rstrip("/").split("/")[-1]
                    # 挂的是模型根目录（如 /data/models）→ 探测其下唯一子目录作为真实模型目录
                    if model_name_from_host.lower() in generic_root_names:
                        resolved = self._resolve_model_dir(source)
                        if resolved:
                            model_path = resolved
                            model_name_from_host = resolved.rstrip("/").split("/")[-1]
                    break

            entrypoint = config.get("Entrypoint") or []
            cmd_list = config.get("Cmd") or []
            argv = list(entrypoint) + list(cmd_list)

            return {
                "name": c.get("Name", "").lstrip("/"),
                "id": c.get("Id", "")[:12],
                "image": config.get("Image", ""),
                "status": state.get("Status", "unknown"),
                "running": state.get("Running", False),
                "created_at": c.get("Created", ""),
                "gpus": gpus,
                "port": port,
                "internal_listen_port": internal_listen_port,
                "published_ports": published_ports,
                "port_bindings_detail": port_bindings_detail,
                "network_mode": network_mode,
                "container_ipv4": container_ipv4,
                "env": config.get("Env", []),
                "mounts": mounts,
                "command": cmd_list,
                "entrypoint": list(entrypoint),
                "argv": argv,
                "model_path": model_path,
                "model_name_from_host": model_name_from_host,
            }
        except Exception as e:
            logger.error(f"检查容器配置失败: {str(e)}")
            raise

    def upload_file(self, local_path, remote_path):
        try:
            sftp = self.client.open_sftp()
            remote_dir = os.path.dirname(remote_path)
            if remote_dir:
                try:
                    sftp.stat(remote_dir)
                except FileNotFoundError:
                    self.mkdir(remote_dir)
            sftp.put(local_path, remote_path)
            sftp.close()
            logger.info(f"文件上传成功: {local_path} -> {remote_path}")
        except Exception as e:
            logger.error(f"文件上传失败: {local_path} -> {remote_path} - {str(e)}")
            raise

    def upload_content(self, content, remote_path):
        """字符串内容上传到远端。SFTP 子系统不可用（部分机器 sshd 未配置
        Subsystem sftp，open_sftp 即 Channel closed）时降级为 exec+base64 写入。
        """
        try:
            sftp = self.client.open_sftp()
            remote_dir = os.path.dirname(remote_path)
            if remote_dir:
                try:
                    sftp.stat(remote_dir)
                except FileNotFoundError:
                    self.mkdir(remote_dir)
            with sftp.open(remote_path, "w") as f:
                f.write(content)
            sftp.close()
            logger.info(f"内容上传成功: {remote_path}")
        except Exception as sftp_err:
            logger.warning(f"SFTP 上传失败，降级 exec 写入: {remote_path} - {sftp_err}")
            self._upload_content_via_exec(content, remote_path)

    def _upload_content_via_exec(self, content, remote_path):
        """exec + base64 兜底写文件。仅适用于小内容（部署 YAML / 探测请求体）。"""
        b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
        remote_dir = os.path.dirname(remote_path)
        pre = f"mkdir -p {shlex.quote(remote_dir)} && " if remote_dir else ""
        cmd = f"{pre}printf %s {shlex.quote(b64)} | base64 -d > {shlex.quote(remote_path)}"
        exit_code, output, error = self.exec_command(cmd, timeout=30)
        if exit_code != 0:
            detail = (error or output or "").strip()
            raise RuntimeError(f"exec 兜底写入失败 ({remote_path}): {detail or f'exit_code={exit_code}'}")
        logger.info(f"exec 兜底写入成功: {remote_path}")

    def file_exists(self, remote_path):
        try:
            sftp = self.client.open_sftp()
            sftp.stat(remote_path)
            sftp.close()
            return True
        except FileNotFoundError:
            return False
        except Exception as e:
            logger.error(f"检查文件失败: {remote_path} - {str(e)}")
            return False

    def mkdir(self, remote_path):
        try:
            sftp = self.client.open_sftp()
            parts = remote_path.split("/")
            current = ""
            for part in parts:
                if not part:
                    continue
                current += f"/{part}"
                try:
                    sftp.stat(current)
                except FileNotFoundError:
                    sftp.mkdir(current)
            sftp.close()
            logger.info(f"目录创建成功: {remote_path}")
        except Exception as e:
            logger.error(f"目录创建失败: {remote_path} - {str(e)}")
            raise

    def close(self):
        if self.client:
            self.client.close()
            logger.info(f"SSH 连接关闭: {self.host}")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
