from fastapi import FastAPI, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, Response
from sqlalchemy.orm import Session
from database.models import init_db, SessionLocal
from api.server import (
    ServerCreate,
    ServerUpdate,
    ServerResponse,
    AutoSetupRequest,
    get_servers,
    get_server,
    create_server,
    update_server,
    delete_server,
    auto_setup_server,
)
from api.model import (
    ModelCreate,
    ModelUpdate,
    get_models,
    get_model,
    create_model,
    update_model,
    delete_model,
)
from api.deploy import (
    DeployCreate,
    get_deployments,
    get_deployment,
    create_deployment,
)
from api.image import (
    ImageVersionCreate,
    ImageVersionUpdate,
    get_image_versions,
    get_image_version,
    create_image_version,
    update_image_version,
    delete_image_version,
)
from services.container_scan_service import align_stored_deployments
from services.deploy_service import (
    run_deployment_async,
    get_deploy_progress,
    mark_interrupted_pending_failed,
)
from services.gpu_meta_service import detect_gpu_meta
from services.gpu_service import get_gpu_status
from services.digital_twin_service import (
    get_digital_twin_data,
    get_resource_summary,
    get_fragment_alerts,
    get_schedule_suggestions,
)
from services.code_audit_monitor_service import get_monitor_snapshot
from api.agent_routes import create_agent_router
from services.agent.action_executor import ActionExecutor, delete_runtime_deployment
from services.agent.codex_runtime import build_runtime
from services.agent.orchestrator import AgentOrchestrator
from services.template_service import get_template_service
from services.consul_service import get_consul_service
from services.curl_generate_service import (
    effective_service_type_for_deploy,
    generate_curl_command,
    generate_health_check_url,
)
from services.deployment_runtime_service import fetch_runtime_inference_meta
from services.connection_card_service import (
    build_connection_card_from_runtime,
    list_connection_cards,
)
from services.model_location_service import (
    list_locations,
    upsert_location,
    delete_location as delete_model_location,
    lookup_locations_by_name,
    discover_on_server,
    discover_by_name,
    patch_vram,
)
from pydantic import BaseModel
from typing import Optional as _Optional
import asyncio
import logging
import shlex

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="GPU Model Deploy Platform", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(create_agent_router())

# v0.0.4：recipes 目录 + 外部资源下载任务
from api.recipes import router as recipes_router  # noqa: E402

app.include_router(recipes_router)


@app.on_event("startup")
def startup():
    init_db()
    # Initialize template service
    get_template_service()
    # v0.0.4：恢复进程重启前进行中的下载任务轮询
    from services.download_task_service import resume_pending_tasks

    try:
        resume_pending_tasks()
    except Exception as exc:
        # 恢复失败不阻断启动（多为网络/SSH 问题，任务可手动轮询）
        import logging as _logging

        _logging.getLogger(__name__).warning("恢复下载任务轮询失败: %s", exc)
    app.state.orchestrator = AgentOrchestrator(runtime=build_runtime())
    app.state.executor = ActionExecutor()
    app.state.session_factory = SessionLocal
    app.state.shutting_down = False
    # 进程重启恢复：把残留 running 的会话重置为 error（否则重启后永久拒绝新消息）
    from services.agent.orchestrator import recover_stale_conversations
    db = SessionLocal()
    try:
        recovered = recover_stale_conversations(db)
        if recovered:
            logger.info("已恢复 %d 个残留 running 状态的会话（重置为 error）", recovered)
        # 清理超时 pending 部署：部署线程随进程死掉后 DB 停留 pending，
        # 前端轮询永远等不到结果；重启时统一落 failed。
        # 生命周期 starting 不在此列，避免把仍在拉起的容器误标失败。
        stale_pending = mark_interrupted_pending_failed(db)
        if stale_pending:
            logger.info("已清理 %d 个残留 pending 状态的部署（置为 failed）", stale_pending)
        aligned = align_stored_deployments(db)
        if aligned:
            logger.info("已按容器快照对齐 %d 条部署的模型名/GPU/健康状态", aligned)
        # R3：收割遗留卡死的部署类智能体动作（记录已删/长时间无进度）
        from services.deploy_service import reap_stale_agent_deploy_actions
        reaped = reap_stale_agent_deploy_actions()
        if reaped:
            logger.info("已收割 %d 个卡死的部署类智能体动作（置为 failed）", reaped)
    except Exception as exc:
        logger.warning("恢复残留会话状态失败（忽略）: %s", exc)
    finally:
        db.close()
    from services.scan_scheduler import ScanScheduler
    # 兜底全量扫描间隔可配（默认仍 1 小时）。watch 服务负责分钟级感知，
    # 这里只兜「发现未登记新服务」的长尾，不必调短。
    import os as _os
    _scan_interval = int(_os.environ.get("LIUGUANG_SCAN_INTERVAL", "3600"))
    scheduler = ScanScheduler(app, interval=_scan_interval)
    scheduler.start()
    logger.info("定时容器扫描调度器已启动 (间隔 %d 秒)", _scan_interval)

    # 部署端口心跳监视：TCP 毫秒级探测已知部署端口，状态翻转才触发
    # 单机深扫（带防抖）。LIUGUANG_WATCH_INTERVAL=0 可关闭。
    from services.deploy_watch_service import DeployWatchService
    app.state.deploy_watcher = DeployWatchService()
    app.state.deploy_watcher.start()

    # 健康状态自动探测：纯外部 HTTP 巡检（无 SSH），周期写库。
    # LIUGUANG_HEALTH_PROBE_INTERVAL=0 可关闭。
    from services.health_probe_scheduler import HealthProbeScheduler
    app.state.health_prober = HealthProbeScheduler()
    app.state.health_prober.start()

    # GPU 指标历史采样：周期 nvidia-smi 入库（滚动保留），
    # 供数字孪生「历史趋势」查询。LIUGUANG_GPU_SAMPLE_INTERVAL=0 可关闭。
    from services.gpu_metrics_sampler import GpuMetricsSampler
    app.state.gpu_sampler = GpuMetricsSampler()
    app.state.gpu_sampler.start()


@app.on_event("shutdown")
def shutdown():
    """标记关机中，让 SSE 流式响应尽快返回，避免 uvicorn 'Waiting for connections to close' 卡住。"""
    app.state.shutting_down = True
    watcher = getattr(app.state, "deploy_watcher", None)
    if watcher:
        watcher.stop()
    prober = getattr(app.state, "health_prober", None)
    if prober:
        prober.stop()
    sampler = getattr(app.state, "gpu_sampler", None)
    if sampler:
        sampler.stop()
    logger.info("应用关机：通知 SSE 连接尽快结束")


# ====== Database ======
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ====== Server API ======
@app.get("/api/servers", response_model=list[ServerResponse])
def list_servers(db: Session = Depends(get_db)):
    servers = get_servers(db)
    return servers


@app.get("/api/servers/{server_id}", response_model=ServerResponse)
def get_server_detail(server_id: int, db: Session = Depends(get_db)):
    server = get_server(db, server_id)
    if not server:
        raise HTTPException(404, "Server not found")
    return server


@app.post("/api/servers", response_model=ServerResponse)
def add_server(data: ServerCreate, db: Session = Depends(get_db)):
    try:
        server = create_server(db, data)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return server


@app.put("/api/servers/{server_id}", response_model=ServerResponse)
def edit_server(server_id: int, data: ServerUpdate, db: Session = Depends(get_db)):
    try:
        server = update_server(db, server_id, data)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not server:
        raise HTTPException(404, "Server not found")
    return server


@app.delete("/api/servers/{server_id}")
def remove_server(server_id: int, db: Session = Depends(get_db)):
    if not delete_server(db, server_id):
        raise HTTPException(404, "Server not found")
    return {"status": "deleted"}


@app.get("/api/servers/{server_id}/gpu-status")
def server_gpu_status(server_id: int, db: Session = Depends(get_db)):
    server = get_server(db, server_id)
    if not server:
        raise HTTPException(404, "Server not found")
    try:
        gpu_status = get_gpu_status(server)
        return {"gpus": gpu_status}
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/api/servers/{server_id}/gpu-history")
def server_gpu_history(
    server_id: int,
    hours: int = 24,
    gpu: int | None = None,
    db: Session = Depends(get_db),
):
    """GPU 指标历史时间序列（采样器周期入库）。

    hours: 查询窗口（1-720h）；gpu: 可选过滤单卡。
    点数超限自动按小时聚合降采样。
    """
    from services.gpu_metrics_sampler import query_gpu_history

    server = get_server(db, server_id)
    if not server:
        raise HTTPException(404, "Server not found")
    hours = max(1, min(int(hours), 720))
    return query_gpu_history(db, server_id, hours=hours, gpu_index=gpu)


@app.post("/api/servers/{server_id}/auto-setup")
def server_auto_setup(server_id: int, data: AutoSetupRequest, db: Session = Depends(get_db)):
    try:
        result = auto_setup_server(db, server_id, data.ssh_password, data.ssh_port)
        return result
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(500, f"自动配置失败: {str(e)}")


@app.post("/api/servers/{server_id}/health-check")
def server_health_check(server_id: int, db: Session = Depends(get_db)):
    server = get_server(db, server_id)
    if not server:
        raise HTTPException(404, "Server not found")
    try:
        from services.ssh_service import SSHService
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key,
            port=getattr(server, "ssh_port", None) or 22,
        )
        try:
            exit_code, output, error = ssh.exec_command("echo ok", timeout=10)
        finally:
            ssh.close()
        if exit_code == 0:
            server.status = "online"
            db.commit()
            db.refresh(server)
            return {"status": "online", "message": "服务器连接成功"}
        else:
            server.status = "offline"
            db.commit()
            return {"status": "offline", "message": f"连接异常: {error}"}
    except Exception as e:
        server.status = "offline"
        db.commit()
        raise HTTPException(500, f"健康检查失败: {str(e)}")


@app.post("/api/servers/{server_id}/detect-gpu")
def server_detect_gpu(server_id: int, db: Session = Depends(get_db)):
    server = get_server(db, server_id)
    if not server:
        raise HTTPException(404, "Server not found")
    try:
        gpu_status = get_gpu_status(server)
        total_count = len(gpu_status)
        available_count = sum(1 for g in gpu_status if g["free"])
        meta = detect_gpu_meta(server)
        server.gpu_count = total_count
        server.gpu_available = available_count
        server.gpu_name = meta["gpu_name"]
        server.gpu_memory_mi = meta["gpu_memory_mi"]
        db.commit()
        db.refresh(server)
        return {
            "total": total_count,
            "available": available_count,
            "gpus": gpu_status,
            "gpu_name": server.gpu_name,
            "gpu_memory_mi": server.gpu_memory_mi,
        }
    except Exception as e:
        raise HTTPException(500, f"GPU 检测失败: {str(e)}")


# ====== Model API ======
@app.get("/api/models")
def list_models(db: Session = Depends(get_db)):
    return get_models(db)


@app.post("/api/models")
def add_model(data: ModelCreate, db: Session = Depends(get_db)):
    try:
        return create_model(db, data)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.put("/api/models/{model_id}")
def edit_model(model_id: int, data: ModelUpdate, db: Session = Depends(get_db)):
    try:
        model = update_model(db, model_id, data)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not model:
        raise HTTPException(404, "Model not found")
    return model


@app.delete("/api/models/{model_id}")
def remove_model(model_id: int, db: Session = Depends(get_db)):
    if not delete_model(db, model_id):
        raise HTTPException(404, "Model not found")
    return {"status": "deleted"}


# ====== ModelLocation / VRAM / GPU Estimate API ======
class ModelLocationCreate(BaseModel):
    server_id: int
    path: str
    source: str = "manual"
    size_bytes: _Optional[int] = None


class ModelLocationUpdate(BaseModel):
    path: str
    source: _Optional[str] = None
    size_bytes: _Optional[int] = None


class VramPatch(BaseModel):
    weight_bytes: _Optional[int] = None
    vram_overhead_gb: _Optional[int] = None
    vram_override_gb: _Optional[int] = None


@app.get("/api/models/lookup")
def model_lookup(name: str, db: Session = Depends(get_db)):
    model, locations = lookup_locations_by_name(db, name)
    if not model:
        return {"name": name, "model": None, "locations": []}
    return {
        "name": name,
        "model": {"id": model.id, "name": model.name, "path": model.path},
        "locations": [
            {
                "id": loc.id,
                "server_id": loc.server_id,
                "path": loc.path,
                "source": loc.source,
                "size_bytes": loc.size_bytes,
                "verified": bool(loc.verified),
            }
            for loc in locations
        ],
    }


@app.get("/api/models/{model_id}/locations")
def model_list_locations(model_id: int, db: Session = Depends(get_db)):
    if not get_model(db, model_id):
        raise HTTPException(404, "Model not found")
    locations = list_locations(db, model_id)
    return [
        {
            "id": loc.id,
            "model_id": loc.model_id,
            "server_id": loc.server_id,
            "path": loc.path,
            "source": loc.source,
            "size_bytes": loc.size_bytes,
            "verified": bool(loc.verified),
            "last_seen_at": loc.last_seen_at.isoformat() if loc.last_seen_at else None,
            "updated_at": loc.updated_at.isoformat() if loc.updated_at else None,
        }
        for loc in locations
    ]


@app.post("/api/models/{model_id}/locations")
def model_add_location(model_id: int, data: ModelLocationCreate, db: Session = Depends(get_db)):
    if not get_model(db, model_id):
        raise HTTPException(404, "Model not found")
    loc = upsert_location(
        db,
        model_id=model_id,
        server_id=data.server_id,
        path=data.path,
        source=data.source,
        size_bytes=data.size_bytes,
        verified=True,
    )
    return {"id": loc.id, "model_id": loc.model_id, "server_id": loc.server_id, "path": loc.path}


@app.put("/api/models/{model_id}/locations/{location_id}")
def model_update_location(
    model_id: int,
    location_id: int,
    data: ModelLocationUpdate,
    db: Session = Depends(get_db),
):
    if not get_model(db, model_id):
        raise HTTPException(404, "Model not found")
    loc = next((l for l in list_locations(db, model_id) if l.id == location_id), None)
    if not loc:
        raise HTTPException(404, "Location not found")
    updated = upsert_location(
        db,
        model_id=model_id,
        server_id=loc.server_id,
        path=data.path,
        source=data.source or loc.source,
        size_bytes=data.size_bytes if data.size_bytes is not None else loc.size_bytes,
        verified=bool(loc.verified),
    )
    return {"id": updated.id, "model_id": updated.model_id, "server_id": updated.server_id, "path": updated.path}


@app.delete("/api/models/{model_id}/locations/{location_id}")
def model_remove_location(model_id: int, location_id: int, db: Session = Depends(get_db)):
    if not delete_model_location(db, model_id, location_id):
        raise HTTPException(404, "Location not found")
    return {"status": "deleted"}


@app.post("/api/models/{model_id}/discover")
def model_discover_on_server(model_id: int, server_id: int, db: Session = Depends(get_db)):
    result = discover_on_server(db, model_id, server_id)
    if result.get("error") == "model_not_found":
        raise HTTPException(404, "Model not found")
    if result.get("error") == "server_not_found":
        raise HTTPException(404, "Server not found")
    return result


@app.post("/api/models/discover-by-name")
def model_discover_by_name(name: str, db: Session = Depends(get_db)):
    return discover_by_name(db, name)


@app.patch("/api/models/{model_id}/vram")
def model_patch_vram(model_id: int, data: VramPatch, db: Session = Depends(get_db)):
    try:
        model = patch_vram(
            db,
            model_id,
            weight_bytes=data.weight_bytes,
            vram_overhead_gb=data.vram_overhead_gb,
            vram_override_gb=data.vram_override_gb,
        )
    except ValueError:
        raise HTTPException(404, "Model not found")
    return {
        "id": model.id,
        "weight_bytes": model.weight_bytes,
        "vram_overhead_gb": model.vram_overhead_gb,
        "vram_override_gb": model.vram_override_gb,
    }


@app.get("/api/models/{model_id}/gpu-estimates")
def model_gpu_estimates(model_id: int, refresh: bool = False, db: Session = Depends(get_db)):
    """按所有服务器上的显卡型号分别估算卡数。

    weight_bytes 优先取实际查询值：
    - ModelLocation 历史实测 size_bytes（discovery 时的 du 输出）
    - refresh=true 时 SSH 到所有服务器搜索模型并 du 实测
    - 兜底 Model.path 本地测量
    - 不做名字推断（那是猜测，不能作为部署依据）

    GPU 元数据缺失的服务器会自动补探测（SSH 失败时按 server.name 机型标注兜底），
    避免 estimates 里出现大量 "unknown / cards=null"。
    """
    model = get_model(db, model_id)
    if not model:
        raise HTTPException(404, "Model not found")
    from api.server import get_servers as _get_servers
    from services.gpu_meta_service import ensure_servers_gpu_meta as _ensure_gpu_meta
    from services.model_location_service import (
        auto_fill_weight_bytes as _auto_fill,
        estimate_gpus_per_gpu_type as _per_type,
    )
    servers = _get_servers(db)
    if not servers:
        return {"model_id": model.id, "name": model.name, "weight_bytes": model.weight_bytes, "estimates": [], "reason": "no_servers"}
    # 先补全 GPU 元数据，再分组估算；refresh=True 时强制重新探测
    try:
        _ensure_gpu_meta(db, servers, force=False)
        db.refresh(model)  # commit 后 model 过期，刷新避免后续访问触发刷新 SQL 失败
        servers = _get_servers(db)
    except Exception as e:
        logger.warning("GPU 元数据自动补全失败（忽略，继续用现有数据估算）: %s", e)
        db.rollback()
    weight_before = model.weight_bytes
    weight = _auto_fill(db, model, servers if refresh else None)
    return {
        "model_id": model.id,
        "name": model.name,
        "weight_bytes": weight,
        "weight_source": ("user" if weight_before else "measured") if weight else None,
        "estimates": _per_type(model, servers),
    }


# ====== Deploy API ======
@app.get("/api/deployments")
def list_deployments(
    status: str | None = None,
    server_id: int | None = None,
    search: str | None = None,
    db: Session = Depends(get_db),
):
    return get_deployments(db, status=status, server_id=server_id, search=search)


@app.post("/api/deployments")
def create_deploy(data: DeployCreate, db: Session = Depends(get_db)):
    server = get_server(db, data.server_id)
    if not server:
        raise HTTPException(404, "Server not found")

    model = get_model(db, data.model_id)
    if not model:
        raise HTTPException(404, "Model not found")

    # Auto-detect Consul ACL if enabled
    consul_host = data.consul_host or "consul.internal"
    consul_token = "auto-generated-token"
    consul_port = data.consul_port

    if data.allow_consul:
        consul_svc = get_consul_service()
        token, source = consul_svc.get_token_source(consul_host)
        consul_token = token
        logger.info(f"Consul Token 来源: {source}")

    try:
        deployment = create_deployment(db, data)
    except ValueError as e:
        raise HTTPException(400, str(e))

    # Start deployment in background thread
    run_deployment_async(
        deploy_id=deployment.id,
        server_id=data.server_id,
        model_id=data.model_id,
        image=data.image,
        port=data.port,
        gpus=data.gpus,
        consul_host=consul_host,
        consul_token=consul_token,
        service_name=data.service_name,
        template_name=data.template_name,
        service_type=data.service_type,
        api_key=data.api_key,
        protocol=data.protocol,
        consul_port=consul_port,
        allow_consul=data.allow_consul,
        extra_env=data.extra_env,
    )

    return deployment


@app.delete("/api/deployments/{deploy_id}")
def delete_deploy(deploy_id: int, db: Session = Depends(get_db)):
    try:
        return delete_runtime_deployment(db, deploy_id)
    except Exception as exc:
        if "not found" in str(exc).lower():
            raise HTTPException(404, "Deployment not found") from exc
        raise HTTPException(500, str(exc)) from exc


class BatchDeleteRequest(BaseModel):
    ids: list[int]


@app.post("/api/deployments/batch-delete")
def batch_delete_deployments(data: BatchDeleteRequest, db: Session = Depends(get_db)):
    """批量删除部署（治理 stopped 残留等场景）。

    逐条复用单删逻辑（docker rm -f + 自动落库方案 + 删记录），
    单条失败不中断整体，返回逐条结果由前端汇总展示。
    """
    results = []
    for deploy_id in data.ids:
        try:
            delete_runtime_deployment(db, deploy_id)
            results.append({"id": deploy_id, "ok": True})
        except Exception as exc:
            db.rollback()
            results.append({"id": deploy_id, "ok": False, "error": str(exc)})
    return {"results": results, "deleted": sum(1 for r in results if r["ok"])}


class LifecycleActionRequest(BaseModel):
    action: str  # stop | start | restart


@app.post("/api/deployments/{deploy_id}/lifecycle")
def deployment_lifecycle(deploy_id: int, data: LifecycleActionRequest, db: Session = Depends(get_db)):
    """停止 / 启动 / 重启部署容器（保留记录与容器本身）。

    异步执行：容器操作（尤其大模型优雅退出）可能耗时数十秒，
    请求立即返回 accepted，最终状态由 watch / 扫描回写。
    """
    from services.deployment_lifecycle_service import (
        control_deployment_async,
        LifecycleError,
    )

    try:
        return control_deployment_async(db, deploy_id, data.action)
    except LifecycleError as exc:
        msg = str(exc)
        if "不存在" in msg:
            raise HTTPException(404, msg)
        raise HTTPException(400, msg)


@app.get("/api/deployments/{deploy_id}/yaml")
def get_deploy_yaml(deploy_id: int, db: Session = Depends(get_db)):
    deploy = get_deployment(db, deploy_id)
    if not deploy:
        raise HTTPException(404, "Deployment not found")
    return {"yaml": deploy.yaml_content}


class ApiKeyUpdateRequest(BaseModel):
    api_key: str = ""


class VisibilityUpdateRequest(BaseModel):
    visibility: str  # "public" | "internal"


@app.put("/api/deployments/{deploy_id}/visibility")
def update_deploy_visibility(deploy_id: int, data: VisibilityUpdateRequest, db: Session = Depends(get_db)):
    """切换部署的监控页可见性（public=上监控页 / internal=隐藏）。"""
    if data.visibility not in ("public", "internal"):
        raise HTTPException(400, "visibility 只允许 public 或 internal")
    deploy = get_deployment(db, deploy_id)
    if not deploy:
        raise HTTPException(404, "Deployment not found")
    deploy.visibility = data.visibility
    db.commit()
    return {"deploy_id": deploy_id, "visibility": deploy.visibility}


@app.put("/api/deployments/{deploy_id}/api-key")
def update_deploy_api_key(deploy_id: int, data: ApiKeyUpdateRequest, db: Session = Depends(get_db)):
    """补填/轮换部署的 api_key（R1）。仅落库 + 回写容器环境变量，不重建容器。

    vLLM 侧鉴权以容器实际环境为准：已在跑的容器读的是启动时环境，
    轮换后旧 key 到容器重启才失效——响应里明确提示这一点。
    """
    deploy = get_deployment(db, deploy_id)
    if not deploy:
        raise HTTPException(404, "Deployment not found")

    deploy.api_key = data.api_key or ""
    db.commit()

    # 回写容器环境变量（尽力而为，失败不影响库内值）
    env_applied = False
    env_error = ""
    server = None
    try:
        from api.server import get_server
        server = get_server(db, deploy.server_id)
    except Exception:
        server = None
    if server:
        try:
            from services.ssh_service import SSHService
            import shlex as _shlex
            ssh = SSHService(
                host=server.ip,
                username=server.ssh_user,
                key_content=getattr(server, "ssh_key", None),
                password=getattr(server, "ssh_password", None),
                port=getattr(server, "ssh_port", None) or 22,
            )
            quoted = _shlex.quote(deploy.service_name)
            if data.api_key:
                cmd = f"docker update --env-add VLLM_API_KEY={_shlex.quote(data.api_key)} {quoted} 2>/dev/null || true"
            else:
                cmd = f"docker update --env-rm VLLM_API_KEY {quoted} 2>/dev/null || true"
            ssh.exec_command(cmd, timeout=30)
            ssh.close()
            env_applied = True
        except Exception as exc:
            env_error = str(exc)
            logger.warning("回写容器 VLLM_API_KEY 失败 deployment=%s: %s", deploy_id, exc)

    return {
        "deploy_id": deploy_id,
        "api_key_updated": True,
        "env_applied_to_container": env_applied,
        "env_error": env_error or None,
        "note": "库内值已更新；运行中容器需重启后才按新 key 鉴权（docker 不支持热改环境变量）",
    }


class DeployCloneRequest(BaseModel):
    target_server_id: int
    service_name: str = ""
    gpus: str = ""        # 形如 "0,1"；空则自动挑空闲
    port: _Optional[int] = None  # 空 = 复用源端口，占用则 +1
    preview_only: bool = False  # True 只返回组装参数不真正部署


@app.post("/api/deployments/{deploy_id}/clone")
def clone_deploy(deploy_id: int, data: DeployCloneRequest, db: Session = Depends(get_db)):
    """克隆部署到目标服务器；preview_only=True 只返回组装结果给前端展示。"""
    from services.deployment_clone_service import build_clone_payload
    from database.models import Deployment as _Deploy, Server as _Server

    source = db.query(_Deploy).filter(_Deploy.id == deploy_id).first()
    if not source:
        raise HTTPException(404, "Source deployment not found")
    target = db.query(_Server).filter(_Server.id == data.target_server_id).first()
    if not target:
        raise HTTPException(404, "Target server not found")

    try:
        payload = build_clone_payload(
            db,
            source,
            target,
            service_name=data.service_name or None,
            gpus=data.gpus or None,
            port=data.port,
        )
        if data.preview_only:
            payload["source_service_name"] = source.service_name
            payload["source_server_id"] = source.server_id
            payload["target_server_name"] = target.name
            return payload
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc

    # 真正部署：复用现有 DeployCreate 流程
    from api.deploy import DeployCreate, create_deployment
    from services.deploy_service import run_deployment_async

    create_req = DeployCreate(
        service_name=payload["service_name"],
        server_id=payload["server_id"],
        model_id=payload["model_id"],
        image=payload["image"],
        port=payload["port"],
        gpus=payload["gpus"],
        template_name=payload["template_name"],
        service_type=payload["service_type"],
        visibility=payload.get("visibility") or "internal",
        api_key=payload.get("api_key") or "",
        protocol=payload.get("protocol") or "http",
        extra_env={
            **payload["extra_env"],
            # 源部署真实 vLLM 启动参数（已剥离 entrypoint），用于模板渲染 command；
            # 镜像 ENTRYPOINT 为 ["vllm","serve"] 时模板必须用此参数否则 vLLM 报 unrecognized arguments
            "vllm_command": payload.get("vllm_command") or [],
            "is_vllm_serve_style": bool(payload.get("is_vllm_serve_style")),
            # 源部署的模型宿主路径前缀，用于把 --chat-template 等子路径重写为新容器内路径
            "source_model_path": payload.get("_source_model_path") or "",
            # 源部署解析出的额外挂载（overlay 卷）
            "extra_volumes": payload.get("extra_volumes") or [],
        },
    )

    consul_host = "consul.internal"
    consul_token = "auto-generated-token"
    try:
        deployment = create_deployment(db, create_req)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e

    run_deployment_async(
        deploy_id=deployment.id,
        server_id=create_req.server_id,
        model_id=create_req.model_id,
        image=create_req.image,
        port=create_req.port,
        gpus=create_req.gpus,
        consul_host=consul_host,
        consul_token=consul_token,
        service_name=create_req.service_name,
        template_name=create_req.template_name,
        service_type=create_req.service_type,
        api_key=create_req.api_key,
        protocol=create_req.protocol,
        consul_port=create_req.consul_port,
        allow_consul=create_req.allow_consul,
        extra_env=create_req.extra_env,
    )
    return deployment


# ====== 部署方案库（DeploymentSnapshot） ======

class SnapshotSaveRequest(BaseModel):
    deployment_id: int
    name: str = ""
    description: str = ""


class SnapshotDeployRequest(BaseModel):
    target_server_id: int
    service_name: str = ""
    gpus: str = ""
    port: _Optional[int] = None
    preview_only: bool = False


@app.get("/api/deployment-snapshots")
def list_deployment_snapshots(db: Session = Depends(get_db)):
    from services.deployment_snapshot_service import list_snapshots
    return list_snapshots(db)


@app.post("/api/deployment-snapshots")
def save_deployment_snapshot(data: SnapshotSaveRequest, db: Session = Depends(get_db)):
    """手动把部署保存为方案。同名 + 同源服务名幂等 upsert。"""
    from services.deployment_snapshot_service import save_snapshot, snapshot_to_dict
    from database.models import Deployment as _Deploy

    deploy = db.query(_Deploy).filter(_Deploy.id == data.deployment_id).first()
    if not deploy:
        raise HTTPException(404, "Deployment not found")
    try:
        snap = save_snapshot(db, deploy, name=data.name, description=data.description)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return snapshot_to_dict(snap, db)


@app.get("/api/deployment-snapshots/{snapshot_id}")
def get_deployment_snapshot(snapshot_id: int, db: Session = Depends(get_db)):
    from services.deployment_snapshot_service import get_snapshot, snapshot_to_dict
    snap = get_snapshot(db, snapshot_id)
    if not snap:
        raise HTTPException(404, "Snapshot not found")
    return snapshot_to_dict(snap, db)


@app.delete("/api/deployment-snapshots/{snapshot_id}")
def delete_deployment_snapshot(snapshot_id: int, db: Session = Depends(get_db)):
    from services.deployment_snapshot_service import delete_snapshot
    ok = delete_snapshot(db, snapshot_id)
    if not ok:
        raise HTTPException(404, "Snapshot not found")
    return {"status": "deleted", "snapshot_id": snapshot_id}


@app.post("/api/deployment-snapshots/{snapshot_id}/deploy")
def deploy_from_snapshot(snapshot_id: int, data: SnapshotDeployRequest, db: Session = Depends(get_db)):
    """从方案实例化部署；preview_only=True 只返回组装结果。"""
    from services.deployment_snapshot_service import get_snapshot
    from services.deployment_clone_service import build_clone_payload
    from database.models import Server as _Server

    snap = get_snapshot(db, snapshot_id)
    if not snap:
        raise HTTPException(404, "Snapshot not found")
    target = db.query(_Server).filter(_Server.id == data.target_server_id).first()
    if not target:
        raise HTTPException(404, "Target server not found")

    try:
        payload = build_clone_payload(
            db,
            snap,
            target,
            service_name=data.service_name or None,
            gpus=data.gpus or None,
            port=data.port,
        )
        if data.preview_only:
            payload["snapshot_id"] = snap.id
            payload["snapshot_name"] = snap.name
            payload["target_server_name"] = target.name
            return payload
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc

    # 真正部署：复用 DeployCreate 流程
    from api.deploy import DeployCreate, create_deployment
    from services.deploy_service import run_deployment_async

    create_req = DeployCreate(
        service_name=payload["service_name"],
        server_id=payload["server_id"],
        model_id=payload["model_id"],
        image=payload["image"],
        port=payload["port"],
        gpus=payload["gpus"],
        template_name=payload["template_name"],
        service_type=payload["service_type"],
        visibility=payload.get("visibility") or "internal",
        api_key=payload.get("api_key") or "",
        protocol=payload.get("protocol") or "http",
        extra_env={
            **payload["extra_env"],
            "vllm_command": payload.get("vllm_command") or [],
            "is_vllm_serve_style": bool(payload.get("is_vllm_serve_style")),
            "source_model_path": payload.get("_source_model_path") or "",
            "extra_volumes": payload.get("extra_volumes") or [],
        },
    )
    try:
        deployment = create_deployment(db, create_req)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    run_deployment_async(
        deploy_id=deployment.id,
        server_id=create_req.server_id,
        model_id=create_req.model_id,
        image=create_req.image,
        port=create_req.port,
        gpus=create_req.gpus,
        consul_host="consul.internal",
        consul_token="auto-generated-token",
        service_name=create_req.service_name,
        template_name=create_req.template_name,
        service_type=create_req.service_type,
        api_key=create_req.api_key,
        protocol=create_req.protocol,
        consul_port=8500,
        allow_consul=False,
        extra_env=create_req.extra_env,
    )
    return deployment


@app.post("/api/deployments/scan")
def scan_deployments(db: Session = Depends(get_db)):
    """手动触发全量容器扫描"""
    from services.container_scan_service import scan_server_containers
    servers = get_servers(db)
    result = {"scanned": 0, "added": 0, "synced": 0, "skipped": 0, "removed": 0, "errors": []}
    for server in servers:
        try:
            # 手动扫描：missing_threshold=1 确认即删（用户点扫描就是要看真实状态；
            # 自动路径保持默认阈值 2 保守确认）
            r = scan_server_containers(db, server, missing_threshold=1, bypass_circuit=True)
            for k in ["scanned", "added", "synced", "skipped", "removed"]:
                result[k] += r.get(k, 0)
            if "errors" in r:
                result["errors"].extend(r["errors"])
        except Exception as e:
            result["errors"].append(f"{server.name}: {e}")
            logger.error(f"扫描服务器 {server.name} 时出错: {e}")
    return result


@app.post("/api/deployments/scan/{server_id}")
def scan_single_server(server_id: int, db: Session = Depends(get_db)):
    """手动触发单台服务器的容器扫描"""
    from services.container_scan_service import scan_server_containers
    from api.server import get_server
    server = get_server(db, server_id)
    if not server:
        raise HTTPException(404, "Server not found")
    # 手动扫描：missing_threshold=1 确认即删（理由同上）
    result = scan_server_containers(db, server, missing_threshold=1, bypass_circuit=True)
    return result


# ====== Standard Profile API（标准方案）======
from services.standard_profile_service import (  # noqa: E402
    list_profiles as _sp_list,
    get_profile as _sp_get,
    set_locked as _sp_lock,
    update_profile as _sp_update,
    delete_profile as _sp_delete,
    recommend_default as _sp_recommend,
)


@app.get("/api/standard-profiles")
def list_standard_profiles(
    model_id: _Optional[int] = None,
    gpu_type: str = None,
    db: Session = Depends(get_db),
):
    return _sp_list(db, model_id=model_id, gpu_type=gpu_type)


@app.get("/api/standard-profiles/{profile_id}")
def get_standard_profile(profile_id: int, db: Session = Depends(get_db)):
    profile = _sp_get(db, profile_id)
    if not profile:
        raise HTTPException(404, "Profile not found")
    return profile


class ProfileUpdateBody(BaseModel):
    image_ref: _Optional[str] = None
    template_name: _Optional[str] = None
    service_type: _Optional[str] = None
    gpu_count: _Optional[int] = None
    base_port: _Optional[int] = None
    is_vllm_serve_style: _Optional[bool] = None
    vllm_command: _Optional[list] = None
    vllm_flags: _Optional[dict] = None
    extra_env: _Optional[dict] = None
    extra_volumes: _Optional[list] = None


@app.put("/api/standard-profiles/{profile_id}")
def update_standard_profile(profile_id: int, data: ProfileUpdateBody, db: Session = Depends(get_db)):
    updates = {k: v for k, v in data.model_dump().items() if v is not None}
    profile = _sp_update(db, profile_id, updates)
    if not profile:
        raise HTTPException(404, "Profile not found")
    return profile


@app.post("/api/standard-profiles/{profile_id}/lock")
def lock_standard_profile(profile_id: int, db: Session = Depends(get_db)):
    profile = _sp_lock(db, profile_id, True)
    if not profile:
        raise HTTPException(404, "Profile not found")
    return profile


@app.post("/api/standard-profiles/{profile_id}/unlock")
def unlock_standard_profile(profile_id: int, db: Session = Depends(get_db)):
    profile = _sp_lock(db, profile_id, False)
    if not profile:
        raise HTTPException(404, "Profile not found")
    return profile


@app.delete("/api/standard-profiles/{profile_id}")
def delete_standard_profile(profile_id: int, db: Session = Depends(get_db)):
    if not _sp_delete(db, profile_id):
        raise HTTPException(404, "Profile not found")
    return {"status": "deleted", "profile_id": profile_id}


@app.get("/api/standard-profiles-recommend/{model_id}")
def recommend_profile(model_id: int, db: Session = Depends(get_db)):
    """给定模型的默认推荐方案（锁定 > 成功次数 > 最近成功）。"""
    return _sp_recommend(db, model_id)


class CommandPreviewRequest(BaseModel):
    target_server_id: _Optional[int] = None  # 缺省取该机型第一台
    gpus: str = ""
    port: _Optional[int] = None
    service_name: str = ""
    check_mounts: bool = True


@app.post("/api/standard-profiles/{profile_id}/command-preview")
def profile_command_preview(profile_id: int, data: CommandPreviewRequest, db: Session = Depends(get_db)):
    """渲染方案的完整 docker run 启动命令 + 挂载文件存在性检查。

    预览与真实部署走同一渲染管线（apply_extra_env_to_params → render →
    build_docker_run_command），看到的命令即实际执行的命令。
    """
    from database.models import Server as _Server, StandardProfile as _SP
    from services.standard_profile_service import build_deploy_command_preview, gpu_type_of

    profile = db.query(_SP).filter(_SP.id == profile_id).first()
    if not profile:
        raise HTTPException(404, "Profile not found")

    if data.target_server_id:
        server = db.query(_Server).filter(_Server.id == data.target_server_id).first()
        if not server:
            raise HTTPException(404, "Target server not found")
        if gpu_type_of(server) != profile.gpu_type:
            raise HTTPException(400, f"目标服务器机型 {gpu_type_of(server)} 与方案机型 {profile.gpu_type} 不匹配")
    else:
        candidates = [s for s in get_servers(db) if gpu_type_of(s) == profile.gpu_type]
        if not candidates:
            raise HTTPException(400, f"没有机型为 {profile.gpu_type} 的服务器，无法预览命令")
        server = candidates[0]

    try:
        return build_deploy_command_preview(
            db, profile, server,
            gpus=data.gpus, port=data.port, service_name=data.service_name,
            check_mounts=data.check_mounts,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


# ====== Standard Deploy API（标准部署：零参数一键）======
class StandardDeployRequest(BaseModel):
    model_id: int
    profile_id: _Optional[int] = None
    gpu_type: str = ""            # 缺省取推荐档案的机型
    target_server_id: _Optional[int] = None  # 缺省自动选择
    service_name: str = ""        # 缺省 {model}-{gpu_type} 冲突递增
    preview_only: bool = False


def _build_standard_deploy_payload(db: Session, req: StandardDeployRequest) -> dict:
    """组装标准部署参数：解析档案 → 选目标服务器 → 挑卡 → 分配端口。

    返回 payload（供 DeployCreate）+ preview 元数据；不执行任何部署动作。
    """
    from services.standard_profile_service import resolve_for_deploy, gpu_type_of
    from services.deployment_clone_service import pick_free_gpus, pick_free_port
    from database.models import Server as _Server, StandardProfile as _SP
    from api.deploy import DeployCreate

    model = get_model(db, req.model_id)
    if not model:
        raise ValueError("模型不存在")

    # 1. 确定档案：profile_id 显式指定 > (gpu_type) 定位 > 模型默认推荐
    profile_row = None
    if req.profile_id:
        profile_row = db.query(_SP).filter(_SP.id == req.profile_id).first()
        if not profile_row:
            raise ValueError(f"标准方案 {req.profile_id} 不存在")
        if not profile_row.model_id == req.model_id:
            raise ValueError("标准方案与模型不匹配")
        if not ((profile_row.success_count or 0) > 0 or profile_row.is_locked):
            raise ValueError(
                "该方案未经验证（无成功部署记录）。请先通过高级部署验证一次，成功后自动转正。"
            )
    elif req.gpu_type:
        rows = (
            db.query(_SP)
            .filter(_SP.model_id == req.model_id, _SP.gpu_type == req.gpu_type)
            .all()
        )
        if not rows:
            raise ValueError(f"模型在机型 {req.gpu_type} 下没有标准方案")
        from services.standard_profile_service import _pick_best
        profile_row = _pick_best(rows)
    else:
        rec = _sp_recommend(db, req.model_id)
        if not rec.get("found") or rec.get("needs_verification"):
            hint = rec.get("hint") or "该模型没有可用的已验证标准方案"
            raise ValueError(hint)
        profile_row = db.query(_SP).filter(_SP.id == rec["profile"]["id"]).first()

    gpu_type = profile_row.gpu_type
    image = profile_row.image_ref

    # 2. 目标服务器：显式指定（校验机型匹配）或按机型自动选
    target = None
    if req.target_server_id:
        target = db.query(_Server).filter(_Server.id == req.target_server_id).first()
        if not target:
            raise ValueError("目标服务器不存在")
        if gpu_type_of(target) != gpu_type:
            raise ValueError(
                f"目标服务器机型 {gpu_type_of(target)} 与方案机型 {gpu_type} 不匹配"
            )
    else:
        candidates = [s for s in get_servers(db) if gpu_type_of(s) == gpu_type]
        if not candidates:
            raise ValueError(f"没有机型为 {gpu_type} 的服务器")
        target = candidates[0]

    # 3. 解析部署参数（档案即真相；到这一步 resolved_from 必为 locked/sedimented）
    resolved = resolve_for_deploy(db, model, target, image)
    if resolved.get("resolved_from") not in ("locked", "sedimented"):
        raise ValueError("标准部署只允许使用已验证方案")

    gpu_count = int(resolved.get("gpu_count") or 1)

    # 4. 挑卡 + 端口 + 服务名
    from database.models import Deployment as _Deployment

    gpus = pick_free_gpus(target, gpu_count)
    port = pick_free_port(target, int(resolved.get("base_port") or 34001))

    service_name = (req.service_name or "").strip() or f"{model.name}-{gpu_type}".lower()
    base_name = service_name
    suffix = 2
    taken = {d.service_name for d in db.query(_Deployment).filter(_Deployment.server_id == target.id).all()}
    while service_name in taken:
        service_name = f"{base_name}-{suffix}"
        suffix += 1

    extra_env: dict = dict(resolved.get("extra_env") or {})
    if resolved.get("vllm_command"):
        extra_env["vllm_command"] = resolved["vllm_command"]
        extra_env["is_vllm_serve_style"] = bool(resolved.get("is_vllm_serve_style"))
        extra_env["source_model_path"] = ""
        extra_env["extra_volumes"] = resolved.get("extra_volumes") or []

    create_req = DeployCreate(
        service_name=service_name,
        server_id=target.id,
        model_id=req.model_id,
        image=image,
        port=port,
        gpus=",".join(str(g) for g in gpus),
        template_name=resolved.get("template_name") or "",
        service_type=resolved.get("service_type") or "chat",
        visibility="public" if resolved.get("visibility") == "public" else "internal",
        extra_env=extra_env,
    )
    return {
        "create_req": create_req,
        "profile_row": profile_row,
        "target_server": target,
        "preview": {
            "profile_id": profile_row.id,
            "model_name": model.name,
            "gpu_type": gpu_type,
            "image": image,
            "template_name": create_req.template_name,
            "service_type": create_req.service_type,
            "gpu_count": gpu_count,
            "gpus": create_req.gpus,
            "port": port,
            "service_name": service_name,
            "target_server": {"id": target.id, "name": target.name, "ip": target.ip},
            "resolved_from": resolved.get("resolved_from"),
            "success_count": resolved.get("success_count"),
            "verified": resolved.get("verified"),
            "vllm_command": resolved.get("vllm_command") or [],
        },
    }


@app.post("/api/standard-deploy")
def standard_deploy(data: StandardDeployRequest, db: Session = Depends(get_db)):
    """标准部署：只传 model_id（可选 profile/服务器/服务名），其余取标准方案。

    preview_only=True 只返回组装结果；纯推导（未验证）方案一律拒绝。
    """
    from services.deploy_service import run_deployment_async
    from services.consul_service import get_consul_service

    try:
        payload = _build_standard_deploy_payload(db, data)
    except (ValueError, RuntimeError) as exc:
        # RuntimeError：挑卡/分配端口失败（空闲卡不足、端口段占满等）
        raise HTTPException(400, str(exc)) from exc

    if data.preview_only:
        # 附带完整启动命令与挂载检查（与真实部署同一渲染管线）
        cmd: dict = {}
        try:
            from services.standard_profile_service import build_deploy_command_preview
            cmd = build_deploy_command_preview(
                db, payload["profile_row"], payload["target_server"],
                gpus=payload["create_req"].gpus,
                port=payload["create_req"].port,
                service_name=payload["create_req"].service_name,
                check_mounts=True,
            )
        except Exception as exc:  # 预览命令失败不阻断参数预览
            cmd = {"error": f"启动命令生成失败: {exc}"}
        payload["preview"]["docker_run"] = cmd.get("docker_run", "")
        payload["preview"]["yaml_content"] = cmd.get("yaml_content", "")
        payload["preview"]["mounts"] = cmd.get("mounts", [])
        payload["preview"]["mount_warnings"] = cmd.get("warnings", [])
        payload["preview"]["gpu_mode"] = cmd.get("gpu_mode", "")
        if cmd.get("error"):
            payload["preview"]["command_error"] = cmd["error"]
        return {"preview": payload["preview"]}

    create_req = payload["create_req"]
    try:
        deployment = create_deployment(db, create_req)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    consul_host = "consul.internal"
    consul_token = ""
    if create_req.allow_consul:
        consul_svc = get_consul_service()
        token, _source = consul_svc.get_token_source(consul_host)
        consul_token = token

    run_deployment_async(
        deploy_id=deployment.id,
        server_id=create_req.server_id,
        model_id=create_req.model_id,
        image=create_req.image,
        port=create_req.port,
        gpus=create_req.gpus,
        consul_host=consul_host,
        consul_token=consul_token,
        service_name=create_req.service_name,
        template_name=create_req.template_name,
        service_type=create_req.service_type,
        api_key=create_req.api_key,
        protocol=create_req.protocol,
        consul_port=create_req.consul_port,
        allow_consul=create_req.allow_consul,
        extra_env=create_req.extra_env,
    )
    return {
        "deployment": deployment,
        "preview": payload["preview"],
    }


# ====== Image Version API ======
@app.get("/api/images")
def list_images(db: Session = Depends(get_db)):
    return get_image_versions(db)


@app.post("/api/images")
def add_image(data: ImageVersionCreate, db: Session = Depends(get_db)):
    try:
        return create_image_version(db, data)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.put("/api/images/{image_id}")
def edit_image(image_id: int, data: ImageVersionUpdate, db: Session = Depends(get_db)):
    try:
        image = update_image_version(db, image_id, data)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not image:
        raise HTTPException(404, "Image version not found")
    return image


@app.delete("/api/images/{image_id}")
def remove_image(image_id: int, db: Session = Depends(get_db)):
    if not delete_image_version(db, image_id):
        raise HTTPException(404, "Image version not found")
    return {"status": "deleted"}


class ImageLocationCreate(BaseModel):
    server_id: int
    image_ref: str
    source: str = "manual"
    size_bytes: _Optional[int] = None


@app.post("/api/images/discover-runtime")
def image_discover_runtime(server_id: _Optional[int] = None, db: Session = Depends(get_db)):
    """扫描服务器上的 vLLM / hb-serve 镜像并登记分布。"""
    from services.image_location_service import discover_all_runtime_images

    return discover_all_runtime_images(db, server_id=server_id)


@app.get("/api/images/{image_id}/locations")
def image_list_locations(image_id: int, db: Session = Depends(get_db)):
    from services.image_location_service import list_locations_with_servers

    if not get_image_version(db, image_id):
        raise HTTPException(404, "Image version not found")
    return list_locations_with_servers(db, image_id)


@app.post("/api/images/{image_id}/locations")
def image_add_location(image_id: int, data: ImageLocationCreate, db: Session = Depends(get_db)):
    from services.image_location_service import upsert_location

    if not get_image_version(db, image_id):
        raise HTTPException(404, "Image version not found")
    loc = upsert_location(
        db,
        image_id=image_id,
        server_id=data.server_id,
        image_ref=data.image_ref,
        source=data.source,
        size_bytes=data.size_bytes,
        verified=True,
    )
    return {
        "id": loc.id,
        "image_id": loc.image_id,
        "server_id": loc.server_id,
        "image_ref": loc.image_ref,
    }


@app.delete("/api/images/{image_id}/locations/{location_id}")
def image_remove_location(image_id: int, location_id: int, db: Session = Depends(get_db)):
    from services.image_location_service import delete_location

    if not delete_location(db, image_id, location_id):
        raise HTTPException(404, "Image location not found")
    return {"status": "deleted"}


@app.post("/api/images/{image_id}/discover")
def image_discover_locations(image_id: int, db: Session = Depends(get_db)):
    from services.image_location_service import discover_image_on_servers

    if not get_image_version(db, image_id):
        raise HTTPException(404, "Image version not found")
    return discover_image_on_servers(db, image_id=image_id)


# ====== Deploy Log Streaming API ======
def generate_deploy_log(deploy_id: int, tail: int = 10):
    from api.deploy import get_deployment
    from api.server import get_server
    from services.ssh_service import SSHService

    # SSE 生成器在响应阶段才执行，依赖注入的请求级 Session 那时已被 FastAPI 关闭；
    # 必须自建短生命周期 Session（照抄 agent_routes 的做法）。
    db_gen = SessionLocal()
    ssh = None
    try:
        deploy = get_deployment(db_gen, deploy_id)
        if not deploy:
            yield "data: [ERROR] 部署不存在\n\n"
            return

        server = get_server(db_gen, deploy.server_id)
        if not server:
            yield "data: [ERROR] 服务器不存在\n\n"
            return

        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key,
            port=getattr(server, "ssh_port", None) or 22,
        )
        service_name = deploy.service_name

        status = ssh.check_container_status(service_name)
        yield f"data: [STATUS] 容器状态: {status}\n\n"

        for line in ssh.exec_command_stream(f"docker logs --follow --tail {int(tail)} {shlex.quote(service_name)}", timeout=600):
            yield f"data: {line}\n\n"
            if "Error" in line or "error" in line or "Exception" in line or "failed" in line.lower():
                yield f"data: [ALERT] {line}\n\n"
    except Exception as e:
        yield f"data: [ERROR] {str(e)}\n\n"
    finally:
        # GeneratorExit（客户端断开）不会走 except Exception，必须 finally 兜底
        if ssh is not None:
            try:
                ssh.close()
            except Exception:
                pass
        db_gen.close()


@app.get("/api/deployments/{deploy_id}/logs")
def stream_deploy_logs(deploy_id: int, tail: int = 10):
    """SSE 实时日志流。tail 控制回看行数（断线重连时前端可加大）。"""
    return StreamingResponse(
        generate_deploy_log(deploy_id, tail=tail),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/deployments/{deploy_id}/logs/export")
def export_deploy_logs(deploy_id: int, tail: int = 5000):
    """导出完整容器日志为文本文件（供下载）。

    一次性读取（--tail 上限防 OOM），不走 SSE；大日志走 chunked 文件流。
    """
    from api.deploy import get_deployment
    from api.server import get_server
    from services.ssh_service import SSHService

    db = SessionLocal()
    ssh = None
    try:
        deploy = get_deployment(db, deploy_id)
        if not deploy:
            raise HTTPException(404, "Deployment not found")
        server = get_server(db, deploy.server_id)
        if not server:
            raise HTTPException(404, "Server not found")

        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key,
            port=getattr(server, "ssh_port", None) or 22,
        )
        tail_n = max(1, min(int(tail), 100000))
        # exit_code 非容器名错误不阻塞：容器不存在时返回提示文本
        code, out, err = ssh.exec_command(
            f"docker logs --tail {tail_n} --timestamps {shlex.quote(deploy.service_name)} 2>&1",
            timeout=120,
        )
        if code != 0:
            content = f"# 导出失败: {err or f'exit={code}'}\n"
        else:
            content = out or "# 容器无日志输出\n"
    finally:
        if ssh is not None:
            try:
                ssh.close()
            except Exception:
                pass
        db.close()

    from datetime import datetime as _dt

    filename = f"{deploy.service_name}-logs-{_dt.now().strftime('%Y%m%d-%H%M%S')}.txt"
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ====== Realtime Events SSE ======
def generate_events():
    """SSE 事件流：部署状态变化实时推送。

    实现为轮询订阅者 buffer（100ms 间隔）而非条件变量——简单可靠，
    空闲时每秒 10 次空转开销可忽略；客户端断开时 GeneratorExit
    走 finally 注销订阅者。
    """
    import time as _time

    from services import event_bus

    sub_id, buf = event_bus.subscribe()
    try:
        yield ": connected\n\n"
        heartbeat = 0.0
        while True:
            # 关机中：立即结束生成器，避免 uvicorn 等待连接关闭卡住
            if getattr(app.state, "shutting_down", False):
                return
            if buf:
                while buf:
                    yield f"data: {buf.popleft()}\n\n"
                heartbeat = _time.monotonic()
            else:
                # 15s 无事件发 SSE 注释心跳，防 nginx/代理掐空闲连接
                if _time.monotonic() - heartbeat > 15:
                    yield ": ping\n\n"
                    heartbeat = _time.monotonic()
                _time.sleep(0.1)
    finally:
        event_bus.unsubscribe(sub_id)


@app.get("/api/events")
def stream_events():
    return StreamingResponse(
        generate_events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# ====== Deploy Progress API ======
@app.get("/api/deployments/{deploy_id}/progress")
def get_deployment_progress(deploy_id: int):
    """获取部署进度 (JSON, 用于前端轮询)"""
    progress = get_deploy_progress(deploy_id)
    if progress:
        return progress
    db = SessionLocal()
    try:
        deploy = get_deployment(db, deploy_id)
        if deploy and deploy.status == "running":
            return {"step": "done", "message": "部署完成", "percent": 100, "status": "done"}
        if deploy and deploy.status == "failed":
            return {"step": "failed", "message": "部署失败", "percent": 100, "status": "failed"}
    finally:
        db.close()
    return {"step": "none", "message": "", "percent": 0, "status": "pending"}


# ====== Template API ======
@app.get("/api/templates")
def list_templates():
    """列出所有可用模板"""
    ts = get_template_service()
    return {"templates": [t.to_dict() for t in ts.list_templates()]}


@app.get("/api/templates/{template_name}")
def get_template(template_name: str):
    """获取模板详情"""
    ts = get_template_service()
    tpl = ts.get_template(template_name)
    if not tpl:
        raise HTTPException(404, f"模板不存在: {template_name}")
    return {
        "template": tpl.to_dict(),
        "yaml_preview": ts.get_yaml_content(template_name),
    }


@app.post("/api/templates/{template_name}/validate")
def validate_template_params(template_name: str, params: dict):
    """校验模板参数"""
    ts = get_template_service()
    errors = ts.validate_params(template_name, params)
    return {"valid": len(errors) == 0, "errors": errors}


# ====== Consul API ======
@app.post("/api/consul/detect-acl")
def detect_consul_acl(consul_host: str, consul_port: int = 8500):
    """自动检测 Consul ACL Token"""
    consul_svc = get_consul_service()
    token = consul_svc.detect_acl_token(consul_host, consul_port)
    if token:
        return {"success": True, "token": token, "source": "kubectl"}
    return {"success": False, "message": "未能自动检测到 ACL Token", "token": "auto-generated-token"}


@app.post("/api/consul/validate-token")
def validate_consul_token(consul_host: str, token: str, consul_port: int = 8500):
    """验证 Consul Token 是否有效"""
    consul_svc = get_consul_service()
    valid = consul_svc.validate_token(consul_host, token, consul_port)
    return {"valid": valid}


# ====== Health Check API ======
@app.post("/api/deployments/{deploy_id}/health-check")
async def trigger_health_check(deploy_id: int, db: Session = Depends(get_db)):
    """手动触发服务健康检查"""
    from api.server import get_server
    from api.model import get_model
    from services.service_probe_service import run_health_check

    deploy = get_deployment(db, deploy_id)
    if not deploy:
        raise HTTPException(404, "Deployment not found")

    server = get_server(db, deploy.server_id)
    if not server:
        raise HTTPException(404, "Server not found")

    model = get_model(db, deploy.model_id)
    # 优先用运行时探测回写的 served-model-name（可能与登记名不同），
    # 避免健康检查 404 误报；fetch_runtime_inference_meta 拿到实时值时再覆盖。
    model_name = (
        getattr(deploy, "detected_model_name", None)
        or deploy.model_name
        or (model.name if model else "")
    )

    service_type = effective_service_type_for_deploy(
        getattr(deploy, "service_type", None),
        getattr(deploy, "image", None),
        getattr(deploy, "service_name", None),
        getattr(deploy, "template_name", None),
    )
    api_key = getattr(deploy, "api_key", "") or ""
    protocol = getattr(deploy, "protocol", "http") or "http"
    probe_port = deploy.port

    # SSH + docker inspect/kubectl 可能耗时数分钟，必须放线程池，
    # 否则同步调用会挂死整个 asyncio 事件循环（所有请求/SSE 停摆）
    runtime = await asyncio.to_thread(
        fetch_runtime_inference_meta, server, deploy.service_name, deploy.port or 0
    )
    if runtime:
        if runtime.get("model"):
            model_name = runtime["model"]
        if runtime.get("api_key"):
            api_key = runtime["api_key"]
        if runtime.get("protocol"):
            protocol = runtime["protocol"]
        probe_port = runtime.get("effective_host_port") or probe_port

    result = await run_health_check(
        deploy_id=deploy_id,
        host=server.ip,
        port=int(probe_port),
        model_name=model_name,
        service_type=service_type,
        api_key=api_key,
        protocol=protocol,
        verify_ssl=False,
        server=server,
        runtime=runtime,
    )

    # Update DB。没有 HTTP 状态码的超时/连接失败不能把运行中的服务标成异常。
    status = result["status"]
    reach = result.get("reachability") or "unknown"
    code = int(result.get("status_code") or 0)
    proto = (result.get("protocol") or "").lower()
    if code > 0 and proto in ("http", "https"):
        deploy.protocol = proto
    if deploy.status == "running" and code == 0 and status in ("timeout", "unhealthy"):
        deploy.health_status = "unknown"
        deploy.health_reachability = "unknown"
    else:
        deploy.health_status = status
        deploy.health_reachability = reach
    db.commit()

    return {"deploy_id": deploy_id, "health_check": result}


@app.get("/api/deployments/{deploy_id}/probe")
async def get_probe_status(deploy_id: int):
    """获取服务探测状态"""
    from services.service_probe_service import get_probe_result
    result = await get_probe_result(deploy_id)
    if result is None:
        return {"deploy_id": deploy_id, "status": "not_probed"}
    return result


@app.get("/api/deployments/health-all")
async def get_all_health(db: Session = Depends(get_db)):
    """获取所有部署的健康状态。

    旧路径 POST /api/deployments/{deploy_id}/health-all 有两个问题：
    1. 前端以 GET 调用 → 405；2. 集合语义放在 {deploy_id} 路径段下，会被
    /{deploy_id} 数字转换挤占。改为 GET /api/deployments/health-all。
    """
    del db
    from services.service_probe_service import get_all_probe_results
    results = await get_all_probe_results()
    return {"results": results}


# ====== CURL API ======
@app.get("/api/deployments/{deploy_id}/curl")
def get_deployment_curl(deploy_id: int, db: Session = Depends(get_db)):
    """获取部署的 CURL（优先从运行容器解析启动参数与网络配置）"""
    from api.server import get_server
    from api.model import get_model

    deploy = get_deployment(db, deploy_id)
    if not deploy:
        raise HTTPException(404, "Deployment not found")

    server = get_server(db, deploy.server_id)
    if not server:
        raise HTTPException(404, "Server not found")

    model = get_model(db, deploy.model_id)
    # 优先用运行时探测回写的 served-model-name（可能与登记名不同），
    # 生成的 curl 才能直接跑通；fetch_runtime_inference_meta 拿到实时值时再覆盖。
    model_name = (
        getattr(deploy, "detected_model_name", None)
        or deploy.model_name
        or (model.name if model else "")
    )

    service_type = effective_service_type_for_deploy(
        getattr(deploy, "service_type", None),
        getattr(deploy, "image", None),
        getattr(deploy, "service_name", None),
        getattr(deploy, "template_name", None),
    )
    api_key = getattr(deploy, "api_key", "") or ""
    protocol = getattr(deploy, "protocol", "http") or "http"
    port = deploy.port

    meta_source = "database"
    runtime = fetch_runtime_inference_meta(server, deploy.service_name, deploy.port or 0)

    if runtime:
        meta_source = runtime.get("source") or "container"
        if runtime.get("model"):
            model_name = runtime["model"]
        if runtime.get("api_key"):
            api_key = runtime["api_key"]
        protocol = runtime.get("protocol") or protocol
        port = int(runtime.get("effective_host_port") or port)

    curl_cmd = generate_curl_command(
        host=server.ip,
        port=int(port),
        model_name=model_name,
        service_type=service_type,
        api_key=api_key,
        protocol=protocol,
        verify_ssl=False,
    )

    health_url = generate_health_check_url(server.ip, int(port), service_type, protocol)

    return {
        "curl": curl_cmd,
        "health_url": health_url,
        "service_type": service_type,
        "model": model_name,
        "meta_source": meta_source,
        "runtime": runtime,
        "access_host": server.ip,
        "access_port": int(port),
        "protocol": protocol,
    }


# ====== Digital Twin API ======
@app.get("/api/digital-twin")
def digital_twin(db: Session = Depends(get_db)):
    data = get_digital_twin_data(db)
    summary = get_resource_summary(data)
    fragment_alerts = get_fragment_alerts(data)
    schedule_suggestions = get_schedule_suggestions(data)
    return {
        "data": data,
        "summary": summary,
        "fragment_alerts": fragment_alerts,
        "schedule_suggestions": schedule_suggestions,
    }


# ====== Code Audit Monitor API ======
@app.get("/api/code-audit/monitor")
def code_audit_monitor(db: Session = Depends(get_db)):
    # R4：目标从 running 部署派生（配置仅存例外），增删部署自动跟上
    return get_monitor_snapshot(db=db)


# ====== Connection Card API（R1：服务目录与连接信息卡）======
@app.get("/api/connection-cards")
def connection_cards(db: Session = Depends(get_db)):
    """全部部署的统一连接信息卡（base_url / model_name / api_key 状态）。"""
    return {"cards": list_connection_cards(db)}


@app.get("/api/deployments/{deploy_id}/connection-card")
def deployment_connection_card(deploy_id: int, db: Session = Depends(get_db)):
    """单个部署的连接信息卡（详情/复制场景）。"""
    from api.model import get_model
    from api.server import get_server

    deploy = get_deployment(db, deploy_id)
    if not deploy:
        raise HTTPException(404, "Deployment not found")
    server = get_server(db, deploy.server_id)
    if not server:
        raise HTTPException(404, "Server not found")
    model = get_model(db, deploy.model_id)
    runtime = None
    try:
        runtime = fetch_runtime_inference_meta(server, deploy.service_name, deploy.port or 0)
    except Exception:
        runtime = None
    return build_connection_card_from_runtime(deploy, server, model, runtime)
