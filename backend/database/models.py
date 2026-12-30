from sqlalchemy import create_engine, BigInteger, Column, Integer, String, Text, DateTime, text, Boolean, UniqueConstraint, Index
from sqlalchemy.orm import sessionmaker
from sqlalchemy.ext.declarative import declarative_base
from datetime import datetime
import logging
import os

logger = logging.getLogger(__name__)

# 优先读取环境变量 LIUGUANG_DATABASE_URL / DATABASE_URL，便于测试与多环境部署
DATABASE_URL = (
    os.environ.get("LIUGUANG_DATABASE_URL")
    or os.environ.get("DATABASE_URL")
    or "sqlite:///./deploy_platform.db"
)

# SQLite Uses StaticPool for threaded access; pool_size etc are for connection-pooling DBs.
# timeout=30s：并发写（部署后台线程 + 扫描调度 + 请求）下等待锁而非立刻抛
# "database is locked"；WAL 模式允许读写并发，156 人在线时显著减少锁冲突。
_connect_args = {"check_same_thread": False}
if DATABASE_URL.startswith("sqlite"):
    _connect_args["timeout"] = 30

engine = create_engine(
    DATABASE_URL,
    connect_args=_connect_args,
    pool_pre_ping=True,
)

if DATABASE_URL.startswith("sqlite"):
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class Server(Base):
    __tablename__ = "servers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    ip = Column(String(50), nullable=False, unique=True)
    ssh_user = Column(String(50), nullable=False)
    ssh_password = Column(String(100), nullable=True)
    ssh_port = Column(Integer, default=22)
    ssh_key = Column(Text, nullable=True)
    status = Column(String(20), default="offline")
    gpu_count = Column(Integer, default=0)
    gpu_available = Column(Integer, default=0)
    gpu_name = Column(String(120), nullable=True)
    gpu_memory_mi = Column(Integer, nullable=True)
    # R2 SSH 熔断：连续失败计数与最后成功时间（不可达≠已下线，仅降低探测频率）
    ssh_consecutive_failures = Column(Integer, nullable=False, default=0, server_default="0")
    last_seen_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Model(Base):
    __tablename__ = "models"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False, unique=True)
    # 多机路径时代：中央源路径可空，实际位置由 ModelLocation 表达
    path = Column(String(500), nullable=True, default="")
    key_path = Column(String(500), nullable=True)
    gpu_required = Column(Integer, nullable=False, default=1)
    size = Column(String(50))
    created_at = Column(DateTime, default=datetime.utcnow)
    # 70GB+ 模型字节数远超 32-bit INT，必须用 BigInteger
    weight_bytes = Column(BigInteger, nullable=True)
    vram_overhead_gb = Column(Integer, default=15)
    vram_override_gb = Column(Integer, nullable=True)


class ModelLocation(Base):
    __tablename__ = "model_locations"
    __table_args__ = (
        # 同一 (model, server) 只能有一条记录；upsert 必须依赖此约束防并发重复
        UniqueConstraint("model_id", "server_id", name="uq_model_location"),
    )

    id = Column(Integer, primary_key=True, index=True)
    model_id = Column(Integer, nullable=False, index=True)
    server_id = Column(Integer, nullable=False, index=True)
    path = Column(String(500), nullable=False)
    source = Column(String(20), default="manual")
    # 70GB+ 模型字节数远超 32-bit INT，必须用 BigInteger
    size_bytes = Column(BigInteger, nullable=True)
    verified = Column(Integer, default=0)
    last_seen_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Deployment(Base):
    __tablename__ = "deployments"
    # 同一服务器上服务名唯一：create_deployment 的并发冲突兜底靠此索引
    # （IntegrityError → 409）。create_all 不改既有表，老库由迁移逻辑补建（见 init_db）。
    __table_args__ = (
        # 索引名与 init_db 迁移建的 uq_deploy_server_service 保持一致
        UniqueConstraint("server_id", "service_name", name="uq_deploy_server_service"),
    )

    id = Column(Integer, primary_key=True, index=True)
    service_name = Column(String(100), nullable=False)
    server_id = Column(Integer, nullable=False)
    model_id = Column(Integer, nullable=False)
    image = Column(String(100), nullable=False)
    port = Column(Integer, nullable=False)
    gpus = Column(String(50), nullable=False)
    status = Column(String(20), default="pending")
    # 可见性：public=上监控页；internal=仅平台内可见（默认，防内部 dev/test 服务外泄）
    visibility = Column(String(20), nullable=False, default="internal", server_default="internal")
    yaml_content = Column(Text)
    from_source = Column(String(20), default="manual")
    detected_model_name = Column(String(200), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    # v0.0.3 new fields
    template_name = Column(String(100), nullable=True)
    service_type = Column(String(20), default="chat")
    health_status = Column(String(20), default="unknown")
    health_reachability = Column(String(20), default="unknown")  # external | internal | unknown
    health_url = Column(String(500), nullable=True)
    api_key = Column(String(200), nullable=True)
    model_name = Column(String(200), nullable=True)
    protocol = Column(String(10), default="http")
    probe_endpoint = Column(String(500), nullable=True)
    consul_token_source = Column(String(20), nullable=True)
    consul_host = Column(String(200), nullable=True)
    consul_port = Column(Integer, default=8500)
    allow_consul = Column(Boolean, default=False)
    extra_env = Column(Text, nullable=True)  # JSON object as string
    # 自动清理：容器连续 N 个扫描周期不存在时自动下线（避免残留 running 记录）。
    # 每次扫描容器存在→重置 0；不存在→+1；达到阈值→状态置 stopped + 自动落库方案 + 删除记录
    missing_count = Column(Integer, default=0)


class StandardProfile(Base):
    """标准方案档案：以 (模型, 机型, 镜像) 为唯一键的部署参数真值。

    项目初衷：不熟悉部署的人只选模型即可部署稳定服务。
    - 参数来自成功部署的自动沉淀（sediment）或人工维护（manual）
    - success_count > 0 或 is_locked 视为「已验证」，可供标准部署一键使用
    - 纯规则推导（source=derived）不落库即用，需一次成功部署转正
    """

    __tablename__ = "standard_profiles"
    __table_args__ = (
        UniqueConstraint("model_id", "gpu_type", "image_key", name="uq_profile_3d"),
    )

    id = Column(Integer, primary_key=True, index=True)
    model_id = Column(Integer, nullable=False, index=True)
    gpu_type = Column(String(50), nullable=False)              # 机型短名：A800 / L20 / 4090D
    image_ref = Column(String(500), nullable=False)            # 完整镜像引用（含 registry 前缀）
    image_key = Column(String(300), nullable=False)            # image_ref_key() 归一化键
    template_name = Column(String(100), nullable=True)
    service_type = Column(String(20), default="chat")
    visibility = Column(String(20), nullable=False, default="internal", server_default="internal")  # public=上监控页
    gpu_count = Column(Integer, default=1)                     # tensor parallel 卡数（按机型）
    vllm_command = Column(Text, nullable=True)                 # JSON: 真实 vLLM 启动参数
    vllm_flags = Column(Text, nullable=True)                   # JSON: tensor_parallel/max_model_len/...
    extra_env = Column(Text, nullable=True)                    # JSON: 容器 env（同快照过滤口径）
    extra_volumes = Column(Text, nullable=True)                # JSON: 额外挂载
    is_vllm_serve_style = Column(Integer, default=0)           # 1 = 镜像 ENTRYPOINT 是 ["vllm","serve"]
    base_port = Column(Integer, default=34001)                 # 端口分配基准
    is_locked = Column(Integer, default=0)                     # 人工锁定后 sediment 只加计数不改参数
    source = Column(String(20), default="sediment")            # sediment | manual | recipe_adapted
    success_count = Column(Integer, default=0)
    last_success_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class DeploymentSnapshot(Base):
    """部署方案库：部署删除时自动落库，也可手动保存；可一键实例化到其他服务器/GPU。"""

    __tablename__ = "deployment_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False, index=True)
    description = Column(String(500), nullable=True)
    # 方案核心字段（从 Deployment 复制）
    image = Column(String(200), nullable=False)
    model_id = Column(Integer, nullable=True, index=True)     # 反查到的 Model，可空
    source_model_path = Column(String(500), nullable=True)    # 兜底：原始模型路径
    port = Column(Integer, nullable=True)
    gpu_count = Column(Integer, default=1)                    # 部署时挑 N 张空闲 GPU 的依据
    template_name = Column(String(100), nullable=True)
    service_type = Column(String(20), default="chat")
    visibility = Column(String(20), nullable=False, default="internal", server_default="internal")  # public=上监控页
    extra_env = Column(Text, nullable=True)                   # JSON: 容器 env（已过滤 CUDA 噪声）
    vllm_flags = Column(Text, nullable=True)                  # JSON: tensor_parallel/max_model_len/...
    vllm_command = Column(Text, nullable=True)                # JSON: 真实 vLLM 启动参数（不含 entrypoint）
    is_vllm_serve_style = Column(Integer, default=0)          # 1 = 镜像 ENTRYPOINT 已是 ["vllm","serve"]
    extra_volumes = Column(Text, nullable=True)               # JSON: 额外挂载（overlay/配置目录，含 :ro）
    source_deployment_id = Column(Integer, nullable=True)     # 源部署 ID（已删则保留作追溯）
    source_service_name = Column(String(200), nullable=True)
    source_server_id = Column(Integer, nullable=True)
    yaml_content = Column(Text, nullable=True)                # 完整 docker inspect JSON（兜底）
    content_fingerprint = Column(String(64), nullable=True, index=True)  # 内容指纹：同部署方式去重
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("name", "source_service_name", name="uq_snapshot_name_source"),
    )


class AgentConversation(Base):
    __tablename__ = "agent_conversations"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), default="新对话")
    status = Column(String(20), default="idle")
    codex_thread_id = Column(String(200), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


class AgentMessage(Base):
    __tablename__ = "agent_messages"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, nullable=False, index=True)
    role = Column(String(20), nullable=False)
    content = Column(Text, default="")
    event_type = Column(String(50), nullable=True)
    payload = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class AgentAction(Base):
    __tablename__ = "agent_actions"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, nullable=False, index=True)
    action_type = Column(String(50), nullable=False)
    status = Column(String(20), default="proposed")
    params_json = Column(Text, nullable=False)
    params_hash = Column(String(64), nullable=False)
    confirm_token = Column(String(128), nullable=True)
    token_expires_at = Column(DateTime, nullable=True)
    idempotency_key = Column(String(128), nullable=True)
    result_json = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    deployment_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


class AgentAuditLog(Base):
    __tablename__ = "agent_audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, nullable=True, index=True)
    action_id = Column(Integer, nullable=True, index=True)
    actor = Column(String(50), default="agent")
    event = Column(String(80), nullable=False)
    tool_name = Column(String(80), nullable=True)
    summary = Column(Text, nullable=True)
    status = Column(String(20), nullable=True)
    duration_ms = Column(Integer, nullable=True)
    client_id = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class AgentEvent(Base):
    __tablename__ = "agent_events"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, nullable=False, index=True)
    event_type = Column(String(50), nullable=False)
    payload = Column(Text, default="{}")
    created_at = Column(DateTime, default=datetime.utcnow)


class ImageVersion(Base):
    __tablename__ = "image_versions"
    __table_args__ = (
        # 同名多版本是合法场景，(name, version) 才是真值
        UniqueConstraint("name", "version", name="uq_image_name_version"),
    )

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    version = Column(String(50), nullable=False)
    image_url = Column(String(500), nullable=False)
    is_latest = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)


class ImageLocation(Base):
    """镜像在各服务器上的分布，对应 ModelLocation。"""

    __tablename__ = "image_locations"
    __table_args__ = (
        UniqueConstraint("image_id", "server_id", name="uq_image_location"),
    )

    id = Column(Integer, primary_key=True, index=True)
    image_id = Column(Integer, nullable=False, index=True)
    server_id = Column(Integer, nullable=False, index=True)
    # 该服务器上看到的完整镜像引用（仓库前缀可能与登记 image_url 不同）
    image_ref = Column(String(500), nullable=False)
    source = Column(String(20), default="manual")
    size_bytes = Column(BigInteger, nullable=True)
    verified = Column(Integer, default=0)
    last_seen_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class DownloadTask(Base):
    """外部资源拉取任务：模型下载（ModelScope 等）或镜像预拉取。

    远端 nohup 执行，控制机轮询日志/目录推进 progress；
    完成后由 download_task_service 登记 ModelLocation / ImageLocation。
    """

    __tablename__ = "download_tasks"

    id = Column(Integer, primary_key=True, index=True)
    kind = Column(String(10), nullable=False)  # model | image
    server_id = Column(Integer, nullable=False, index=True)
    # model: ModelScope repo id（如 Qwen/Qwen3-32B）；image: 完整镜像引用
    source_ref = Column(String(500), nullable=False)
    dest_path = Column(String(500), nullable=True)  # 模型目标目录；镜像任务为空
    status = Column(String(20), default="pending")  # pending|running|done|failed|canceled
    progress = Column(Integer, default=0)  # 0-100
    log_tail = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    # 远端 nohup 进程 pid（用于取消）；轮询失败时可据此判断进程是否还活着
    pid = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # 防重复提交（同服务器同源不允许两个未完成任务）由服务层查询保证；
    # 不能用唯一约束：done/canceled 任务允许多条历史。


class RecipeCache(Base):
    """vLLM Recipes 目录缓存（源：vllm-project/recipes 仓库 YAML，经 jsDelivr）。

    payload 存解析后的完整 recipe JSON；suggestion 相关字段（如机型换算）
    实时计算不落库，保证硬件信息更新后立即生效。
    """

    __tablename__ = "recipe_cache"

    id = Column(Integer, primary_key=True, index=True)
    slug = Column(String(200), nullable=False, unique=True, index=True)
    provider = Column(String(100), nullable=True, index=True)
    title = Column(String(200), nullable=True)
    payload = Column(Text, nullable=False)  # 完整 recipe JSON
    fetched_at = Column(DateTime, default=datetime.utcnow)


class GpuMetricSample(Base):
    """GPU 指标历史采样：每服务器每卡一行/次。

    由 GpuMetricsSampler 周期采集（默认 60s，SSH nvidia-smi 一条命令），
    保留窗口由 sampler 滚动清理（默认 14 天）。
    查询模式：(server_id, gpu_index, sampled_at) 范围扫描 → 联合索引覆盖。
    """

    __tablename__ = "gpu_metric_samples"

    id = Column(Integer, primary_key=True, index=True)
    server_id = Column(Integer, nullable=False, index=True)
    gpu_index = Column(Integer, nullable=False)
    sampled_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    gpu_util = Column(Integer, nullable=False, default=0)        # 0-100 %
    memory_used_mi = Column(Integer, nullable=False, default=0)  # MiB
    memory_total_mi = Column(Integer, nullable=False, default=0) # MiB
    temperature = Column(Integer, nullable=True)                 # °C
    power_w = Column(Integer, nullable=True)                     # W

    __table_args__ = (
        Index("ix_gpu_samples_lookup", "server_id", "gpu_index", "sampled_at"),
    )


def init_db():
    import os as _os
    from datetime import datetime as _dt

    # 自动备份：启动时若默认 DB 存在，复制一份到 backend/backups/（保留最近 7 份）
    # 防止频繁重启把有用的历史备份挤掉：距上次备份 < 10 分钟则跳过
    if DATABASE_URL.startswith("sqlite:///"):
        db_path = DATABASE_URL[len("sqlite:///"):]
        if db_path and not _os.path.isabs(db_path) and not db_path.startswith("./"):
            db_path = "./" + db_path
        if db_path and _os.path.exists(db_path):
            try:
                import shutil
                backup_dir = _os.path.join(_os.path.dirname(_os.path.abspath(db_path)) or ".", "backups")
                _os.makedirs(backup_dir, exist_ok=True)
                existing_backups = sorted(
                    f for f in _os.listdir(backup_dir) if f.startswith("deploy_platform-") and f.endswith(".db")
                )
                if existing_backups:
                    last_backup_path = _os.path.join(backup_dir, existing_backups[-1])
                    last_mtime = _os.path.getmtime(last_backup_path)
                    if _dt.utcnow().timestamp() - last_mtime < 600:
                        logger.info("距上次备份不足 10 分钟，跳过启动备份")
                        existing_backups = None  # 标记跳过
                if existing_backups is not None:
                    stamp = _dt.utcnow().strftime("%Y%m%dT%H%M%SZ")
                    backup_path = _os.path.join(backup_dir, f"deploy_platform-{stamp}.db")
                    shutil.copy2(db_path, backup_path)
                    backups = sorted(
                        f for f in _os.listdir(backup_dir)
                        if f.startswith("deploy_platform-") and f.endswith(".db")
                    )
                    for old in backups[:-7]:
                        _os.remove(_os.path.join(backup_dir, old))
                    logger.info("数据库已备份: %s", backup_path)
            except Exception as exc:
                logger.warning("数据库备份失败（不阻断启动）: %s", exc)


    # 防呆：默认数据库文件若意外缺失，写 ERROR 日志并要求显式确认
    # （防止脚本悄悄重建空库覆盖丢失感知窗口）
    if DATABASE_URL.startswith("sqlite:///"):
        db_path = DATABASE_URL[len("sqlite:///"):]
        if db_path.lstrip("./") == ":memory:" or db_path == ":memory:":
            db_path = ""
        if db_path and not _os.path.isabs(db_path) and not db_path.startswith("./"):
            db_path = "./" + db_path
        if db_path and not _os.path.exists(db_path):
            logger.error(
                "数据库文件不存在，将创建空库: %s "
                "（若是误删，请立即停止服务并从备份恢复；确认要新建请设置 LIUGUANG_ALLOW_DB_CREATE=1）",
                db_path,
            )
            if _os.environ.get("LIUGUANG_ALLOW_DB_CREATE") != "1":
                raise RuntimeError(
                    f"拒绝静默新建数据库 {db_path}。如确要新建空库，请设置 LIUGUANG_ALLOW_DB_CREATE=1 后重试。"
                )

    Base.metadata.create_all(bind=engine)
    # 兼容旧数据库: 逐列添加新字段
    with engine.connect() as conn:
        try:
            conn.execute(text("ALTER TABLE deployments ADD COLUMN from_source VARCHAR(20) DEFAULT 'manual'"))
            conn.commit()
        except Exception:
            pass

        try:
            conn.execute(text("ALTER TABLE deployments ADD COLUMN detected_model_name VARCHAR(200)"))
            conn.commit()
        except Exception:
            pass

        # v0.0.3 新增字段
        v003_columns = [
            ("template_name", "VARCHAR(100)"),
            ("service_type", "VARCHAR(20) DEFAULT 'chat'"),
            ("health_status", "VARCHAR(20) DEFAULT 'unknown'"),
            ("health_url", "VARCHAR(500)"),
            ("api_key", "VARCHAR(200)"),
            ("model_name", "VARCHAR(200)"),
            ("protocol", "VARCHAR(10) DEFAULT 'http'"),
            ("probe_endpoint", "VARCHAR(500)"),
            ("consul_token_source", "VARCHAR(20)"),
            ("health_reachability", "VARCHAR(20) DEFAULT 'unknown'"),
            ("consul_host", "VARCHAR(200)"),
            ("consul_port", "INTEGER DEFAULT 8500"),
            ("allow_consul", "INTEGER DEFAULT 0"),
            ("extra_env", "TEXT"),
        ]
        for col_name, col_type in v003_columns:
            try:
                conn.execute(text(f"ALTER TABLE deployments ADD COLUMN {col_name} {col_type}"))
                conn.commit()
                logger.info(f"添加列: {col_name}")
            except Exception:
                pass  # 列已存在

        server_meta_columns = [
            ("gpu_name", "VARCHAR(120)"),
            ("gpu_memory_mi", "INTEGER"),
            ("ssh_consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
            ("last_seen_at", "DATETIME"),
        ]
        for col_name, col_type in server_meta_columns:
            try:
                conn.execute(text(f"ALTER TABLE servers ADD COLUMN {col_name} {col_type}"))
                conn.commit()
                logger.info(f"添加列 servers.{col_name}")
            except Exception:
                pass  # 列已存在

        # v0.0.6 监控可见性：deployments.visibility（internal 默认隐藏监控页）。
        # 只在列首次添加时回填一次，避免之后每次启动把人工改过的标记覆盖回去。
        # 白名单来自 fc3ad54 的 code_audit_monitor.json：34003-34008、35003-35007。
        visibility_added = False
        try:
            conn.execute(text(
                "ALTER TABLE deployments ADD COLUMN visibility VARCHAR(20) NOT NULL DEFAULT 'internal'"
            ))
            conn.commit()
            visibility_added = True
            logger.info("添加列 deployments.visibility")
        except Exception:
            pass  # 列已存在
        # 方案库快照同样携带可见性（克隆/实例化时透传）
        try:
            conn.execute(text(
                "ALTER TABLE deployment_snapshots ADD COLUMN visibility VARCHAR(20) NOT NULL DEFAULT 'internal'"
            ))
            conn.commit()
            logger.info("添加列 deployment_snapshots.visibility")
        except Exception:
            pass  # 列已存在
        # 标准方案档案同样携带可见性
        try:
            conn.execute(text(
                "ALTER TABLE standard_profiles ADD COLUMN visibility VARCHAR(20) NOT NULL DEFAULT 'internal'"
            ))
            conn.commit()
            logger.info("添加列 standard_profiles.visibility")
        except Exception:
            pass  # 列已存在
        if visibility_added:
            try:
                public_ports = (
                    "34003,34004,34005,34006,34007,34008,"
                    "35003,35004,35005,35006,35007"
                )
                updated = conn.execute(text(
                    "UPDATE deployments SET visibility='public' "
                    f"WHERE port IN ({public_ports})"
                ))
                conn.commit()
                if updated.rowcount:
                    logger.info("存量回填：%d 个部署按旧监控白名单端口标记为 public", updated.rowcount)
            except Exception as exc:
                conn.rollback()
                logger.warning("visibility 存量回填失败（跳过，全部保持 internal）: %s", exc)

        model_meta_columns = [
            ("weight_bytes", "INTEGER"),
            ("vram_overhead_gb", "INTEGER DEFAULT 15"),
            ("vram_override_gb", "INTEGER"),
        ]
        for col_name, col_type in model_meta_columns:
            try:
                conn.execute(text(f"ALTER TABLE models ADD COLUMN {col_name} {col_type}"))
                conn.commit()
                logger.info(f"添加列 models.{col_name}")
            except Exception:
                pass  # 列已存在

        # deployment_snapshots 新增列：保存源部署真实 vLLM 启动参数与镜像 ENTRYPOINT 风格
        # （vllm serve 风格镜像必须用原始 command，否则 vLLM 报 unrecognized arguments）
        snapshot_meta_columns = [
            ("vllm_command", "TEXT"),
            ("is_vllm_serve_style", "INTEGER DEFAULT 0"),
            ("extra_volumes", "TEXT"),
        ]
        for col_name, col_type in snapshot_meta_columns:
            try:
                conn.execute(text(f"ALTER TABLE deployment_snapshots ADD COLUMN {col_name} {col_type}"))
                conn.commit()
                logger.info(f"添加列 deployment_snapshots.{col_name}")
            except Exception:
                pass  # 列已存在

        # deployment_snapshots 新增列：内容指纹（同一部署方式去重的依据）
        try:
            conn.execute(text("ALTER TABLE deployment_snapshots ADD COLUMN content_fingerprint VARCHAR(64)"))
            conn.commit()
            logger.info("添加列 deployment_snapshots.content_fingerprint")
        except Exception:
            pass  # 列已存在
        try:
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_deployment_snapshots_content_fingerprint "
                "ON deployment_snapshots(content_fingerprint)"
            ))
            conn.commit()
        except Exception:
            conn.rollback()

        # deployments 新增列：自动清理用的连续缺失计数
        try:
            conn.execute(text("ALTER TABLE deployments ADD COLUMN missing_count INTEGER DEFAULT 0"))
            conn.commit()
            logger.info("添加列 deployments.missing_count")
        except Exception:
            pass  # 列已存在

        # 旧库曾用 UNIQUE(service_name)，迁移到 (server_id, service_name) 联合唯一。
        # 历史版本里曾通过"重建表"完成迁移——那种做法会丢掉 v0.0.3 新增列，
        # 已改为：保留所有列，仅重建索引（SQLite 不支持直接改约束，但唯一索引可以删建）
        try:
            # 无条件幂等创建：老库无论带着哪种旧约束，联合唯一索引缺了就补
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_deploy_server_service ON deployments(server_id, service_name)"
            ))
            conn.commit()
        except Exception as e:
            logger.warning(f"deployments 唯一索引迁移失败（可能已存在）: {e}")
            conn.rollback()

        # ModelLocation 复合唯一：同一 (model, server) 只允许一条
        try:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_model_location ON model_locations(model_id, server_id)"
            ))
            conn.commit()
        except Exception as e:
            logger.warning(f"创建 uq_model_location 失败（可能存在重复行，需先清理）: {e}")
            conn.rollback()

        # ImageVersion 复合唯一：同一 (name, version) 只允许一条
        try:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_image_name_version ON image_versions(name, version)"
            ))
            conn.commit()
        except Exception as e:
            logger.warning(f"创建 uq_image_name_version 失败（可能存在重复行，需先清理）: {e}")
            conn.rollback()

        # ImageLocation 复合唯一：同一 (image, server) 只允许一条
        try:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_image_location ON image_locations(image_id, server_id)"
            ))
            conn.commit()
        except Exception as e:
            logger.warning(f"创建 uq_image_location 失败（可能存在重复行，需先清理）: {e}")
            conn.rollback()

        # RecipeCache slug 唯一：create_all 建表时已带 unique=True，老库兜底补索引
        try:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_recipe_cache_slug ON recipe_cache(slug)"
            ))
            conn.commit()
        except Exception as e:
            logger.warning(f"创建 uq_recipe_cache_slug 失败（可能已存在）: {e}")
            conn.rollback()

        # StandardProfile 复合唯一：同一 (model, gpu_type, image) 只允许一条
        try:
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_profile_3d "
                "ON standard_profiles(model_id, gpu_type, image_key)"
            ))
            conn.commit()
        except Exception as e:
            logger.warning(f"创建 uq_profile_3d 失败（可能已存在）: {e}")
            conn.rollback()

        # DownloadTask 无唯一约束（允许多条历史 done/canceled），无需索引迁移


        # === 孤儿数据清理（外键约束缺失的补偿） ===
        # 删 Server 后遗留的 ModelLocation
        try:
            conn.execute(text(
                "DELETE FROM model_locations WHERE server_id NOT IN (SELECT id FROM servers)"
            ))
            conn.commit()
        except Exception:
            conn.rollback()

        # 删 Model 后遗留的 ModelLocation
        try:
            conn.execute(text(
                "DELETE FROM model_locations WHERE model_id NOT IN (SELECT id FROM models)"
            ))
            conn.commit()
        except Exception:
            conn.rollback()

        # 删 Server / ImageVersion 后遗留的 ImageLocation
        try:
            conn.execute(text(
                "DELETE FROM image_locations WHERE server_id NOT IN (SELECT id FROM servers)"
            ))
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            conn.execute(text(
                "DELETE FROM image_locations WHERE image_id NOT IN (SELECT id FROM image_versions)"
            ))
            conn.commit()
        except Exception:
            conn.rollback()

        # 删 Server 后遗留的 AgentAction.deployment_id 悬空引用
        try:
            conn.execute(text(
                "UPDATE agent_actions SET deployment_id = NULL "
                "WHERE deployment_id IS NOT NULL AND deployment_id NOT IN (SELECT id FROM deployments)"
            ))
            conn.commit()
        except Exception:
            conn.rollback()

        # 进程崩溃后卡死的 conversation（status='running' 但启动时无任务）
        try:
            conn.execute(text(
                "UPDATE agent_conversations SET status='idle' WHERE status='running'"
            ))
            conn.commit()
        except Exception:
            conn.rollback()

        # === 列类型升级：weight_bytes / size_bytes 在 PG/MySQL 是 32-bit INT，扩到 BigInteger ===
        try:
            # SQLite 是动态类型不需要 ALTER；PG/MySQL 走此分支才会真正生效
            conn.execute(text("ALTER TABLE models ALTER COLUMN weight_bytes TYPE BIGINT"))
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            conn.execute(text("ALTER TABLE model_locations ALTER COLUMN size_bytes TYPE BIGINT"))
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            conn.execute(text("ALTER TABLE image_locations ALTER COLUMN size_bytes TYPE BIGINT"))
            conn.commit()
        except Exception:
            conn.rollback()

    # 方案库去重：回填历史行内容指纹 + 合并同部署方式的重复方案（幂等，二次启动无重复即空跑）
    try:
        from services.deployment_snapshot_service import (
            backfill_fingerprints, merge_duplicate_snapshots,
        )
        session = SessionLocal()
        try:
            patched = backfill_fingerprints(session)
            merged = merge_duplicate_snapshots(session)
            if patched or merged.get("deleted_rows"):
                logger.info(
                    "方案库启动去重完成: 补算指纹 %s 条, 合并 %s 组/删 %s 行, 剩余 %s 条",
                    patched, merged.get("merged_groups", 0),
                    merged.get("deleted_rows", 0), merged.get("final_count"),
                )
        finally:
            session.close()
    except Exception as exc:
        logger.warning("方案库启动去重失败（不阻断启动）: %s", exc)

    # 存量快照回填 StandardProfile：按 (model, gpu_type, image) 分组，
    # 每组取最新快照参数建档案，success_count 取组内快照数（都是历史成功部署的证据）。
    # 幂等：已有同键档案则跳过；gpu_type 未知（源服务器已删）的快照丢弃。
    try:
        session = SessionLocal()
        try:
            from services.standard_profile_service import backfill_from_snapshots
            result = backfill_from_snapshots(session)
            if result.get("created"):
                logger.info(
                    "标准方案存量回填完成: 新建 %s 条档案, 跳过 %s 组（已存在）, 丢弃 %s 组（机型未知）",
                    result["created"], result.get("skipped", 0), result.get("dropped", 0),
                )
        finally:
            session.close()
    except Exception as exc:
        logger.warning("标准方案存量回填失败（不阻断启动）: %s", exc)
