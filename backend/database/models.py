from sqlalchemy import create_engine, Column, Integer, String, Text, DateTime, text, Boolean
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

# SQLite uses StaticPool for threaded access; pool_size etc are for connection-pooling DBs
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False},
    pool_pre_ping=True,
)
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
    weight_bytes = Column(Integer, nullable=True)
    vram_overhead_gb = Column(Integer, default=15)
    vram_override_gb = Column(Integer, nullable=True)


class ModelLocation(Base):
    __tablename__ = "model_locations"

    id = Column(Integer, primary_key=True, index=True)
    model_id = Column(Integer, nullable=False, index=True)
    server_id = Column(Integer, nullable=False, index=True)
    path = Column(String(500), nullable=False)
    source = Column(String(20), default="manual")
    size_bytes = Column(Integer, nullable=True)
    verified = Column(Integer, default=0)
    last_seen_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Deployment(Base):
    __tablename__ = "deployments"

    id = Column(Integer, primary_key=True, index=True)
    service_name = Column(String(100), nullable=False)
    server_id = Column(Integer, nullable=False)
    model_id = Column(Integer, nullable=False)
    image = Column(String(100), nullable=False)
    port = Column(Integer, nullable=False)
    gpus = Column(String(50), nullable=False)
    status = Column(String(20), default="pending")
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

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False, unique=True)
    version = Column(String(50), nullable=False)
    image_url = Column(String(500), nullable=False)
    is_latest = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)


def init_db():
    import os as _os
    from datetime import datetime as _dt

    # 自动备份：启动时若默认 DB 存在，复制一份到 backend/backups/（保留最近 7 份）
    if DATABASE_URL.startswith("sqlite:///"):
        db_path = DATABASE_URL[len("sqlite:///"):]
        if db_path and not _os.path.isabs(db_path) and not db_path.startswith("./"):
            db_path = "./" + db_path
        if db_path and _os.path.exists(db_path):
            try:
                import shutil
                backup_dir = _os.path.join(_os.path.dirname(_os.path.abspath(db_path)) or ".", "backups")
                _os.makedirs(backup_dir, exist_ok=True)
                stamp = _dt.utcnow().strftime("%Y%m%dT%H%M%SZ")
                backup_path = _os.path.join(backup_dir, f"deploy_platform-{stamp}.db")
                shutil.copy2(db_path, backup_path)
                # 保留最近 7 份
                backups = sorted(
                    f for f in _os.listdir(backup_dir) if f.startswith("deploy_platform-") and f.endswith(".db")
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
        ]
        for col_name, col_type in server_meta_columns:
            try:
                conn.execute(text(f"ALTER TABLE servers ADD COLUMN {col_name} {col_type}"))
                conn.commit()
                logger.info(f"添加列 servers.{col_name}")
            except Exception:
                pass  # 列已存在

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

        # 将 service_name 的旧唯一约束改为 (server_id, service_name) 联合唯一
        # SQLite 不支持直接修改约束, 需要重建表
        try:
            from sqlalchemy import inspect as sa_inspect
            # Check table schema for old UNIQUE(service_name) constraint
            result = conn.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='deployments'"))
            row = result.fetchone()
            if row and row[0]:
                schema = row[0]
                # Detect old constraint: UNIQUE (service_name) in table DDL
                has_old_unique = "UNIQUE (service_name)" in schema or "UNIQUE(service_name)" in schema
                has_new_unique = "UNIQUE (server_id, service_name)" in schema
                if has_old_unique and not has_new_unique:
                    logger.info("检测到旧唯一约束, 开始迁移部署表唯一索引...")
                    conn.execute(text("""
                        CREATE TABLE deployments_new (
                            id INTEGER PRIMARY KEY,
                            service_name VARCHAR(100) NOT NULL,
                            server_id INTEGER NOT NULL,
                            model_id INTEGER NOT NULL,
                            image VARCHAR(100) NOT NULL,
                            port INTEGER NOT NULL,
                            gpus VARCHAR(50) NOT NULL,
                            status VARCHAR(20) DEFAULT 'pending',
                            yaml_content TEXT,
                            from_source VARCHAR(20) DEFAULT 'manual',
                            detected_model_name VARCHAR(200),
                            created_at DATETIME DEFAULT (datetime('now')),
                            UNIQUE (server_id, service_name)
                        )
                    """))
                    conn.execute(text("""
                        INSERT INTO deployments_new
                        SELECT id, service_name, server_id, model_id, image, port, gpus,
                               status, yaml_content, from_source, detected_model_name, created_at
                        FROM deployments
                    """))
                    conn.execute(text("DROP TABLE deployments"))
                    conn.execute(text("ALTER TABLE deployments_new RENAME TO deployments"))
                    conn.commit()
                    logger.info("部署表唯一索引迁移完成: (server_id, service_name) 联合唯一")
        except Exception as e:
            logger.warning(f"部署表唯一索引迁移可能已完成: {e}")
            conn.rollback()
