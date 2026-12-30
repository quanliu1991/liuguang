# LiuGuang - GPU Model Deployment Platform

> Turn model deployment from 30 minutes to 30 seconds.

LiuGuang (流光) is an internal web platform for one-click deployment of AI models onto GPU servers. It simplifies the entire workflow: pick a server, select GPUs, choose a model and image version, and let the platform handle model syncing, YAML generation, and deployment execution.

## Features

- **Standard Deploy (one-click)**: Pick a model only — template, GPU count, image, port all come from the verified `StandardProfile` keyed by (model × GPU type × image). Zero parameters for newcomers
- **Standard Profiles**: Successful deployments automatically sediment into standard profiles (locked ones are never overwritten); experts can lock / edit / delete them
- **Agent Copilot defaults to standard profiles**: `prepare_deployment` accepts only `model_id` + `server_id`; every other parameter is optional and defaults to the verified profile, with explicit overrides surfaced as `deviations`
- **Server Management**: Add, edit, and remove GPU servers with SSH connectivity
- **GPU Status Monitoring**: Real-time GPU memory usage visualization via `nvidia-smi`
- **Model Registry**: Register models with path, GPU requirements, and size metadata
- **Advanced Deploy**: Full-parameter form (pre-filled from standard profiles) for experts and recipe verification
- **Recipe Market**: New-model onboarding via official vLLM recipes; a successful verification deployment sediments into a standard profile automatically
- **Automatic YAML Generation**: Jinja2 template renders `deploy_chat.yaml` automatically
- **Model Syncing**: Automatic `rsync` model transfer to target servers
- **Image Version Management**: Track and select deployment image versions

## Tech Stack

| Layer      | Technology                          |
| ---------- | ----------------------------------- |
| Frontend   | React, Vite, Ant Design, TypeScript |
| Backend    | FastAPI, SQLAlchemy, Jinja2         |
| Database   | SQLite                              |
| SSH        | Paramiko                            |
| Deployment | `docker run` (from rendered YAML)   |

## Standard Profile Workflow

The platform's guiding principle: people unfamiliar with deployment should be able to deploy **stable** models without touching any parameter.

```
expert onboarding                verification                consumer one-click
────────────────► Recipe Market ───────► Advanced Deploy ───────► Standard Deploy page
                    │                        │                          │
                    │  adapt / AI adapt      │  success sediments       │  pick a model only
                    ▼                        ▼                          ▼
              derived (unverified)    StandardProfile (verified)   auto server/GPU/port/name
```

- Key: `(model, gpu_type, image)` → one set of fixed deploy parameters (`template / gpu_count / vllm_command / base_port / ...`)
- Resolution order: **locked profile > sedimented profile > rule-derived** (derived-only is rejected by `/api/standard-deploy`)
- Every successful deployment (UI, agent, clone, snapshot, recipe) calls `sediment_from_success`; locked profiles only bump `success_count`
- Agent `prepare_deployment` keeps free parameters but defaults everything from the profile; overrides are reported as `deviations`

## Project Structure

```
├── backend/
│   ├── app.py              # FastAPI application entry point
│   ├── api/                # API routes (server, model, deploy, image)
│   ├── services/           # Business logic (SSH, deploy, GPU, YAML)
│   ├── database/           # SQLAlchemy models & DB setup
│   └── templates/          # Jinja2 deploy template
├── frontend/
│   ├── src/
│   │   ├── pages/          # Deploy, Server, Model, Status pages
│   │   ├── components/     # Layout, Header, Sidebar, Logo
│   │   └── App.tsx         # App root & routing
│   └── package.json
└── README.md
```

## Quick Start

### Prerequisites

- Python 3.10+
- Node.js 18+
- SSH access to target GPU servers

### Backend

```bash
cd backend
python -m venv venv
source venv/bin/activate
pip install fastapi uvicorn sqlalchemy paramiko jinja2 pydantic
python app.py
```

In production the backend runs as the systemd unit `liuguang.service` (`uvicorn app:app --host 127.0.0.1 --port 8100`), with nginx serving `frontend/dist` and reverse-proxying `/api/` and `/ws/` to port 8100. For local development the API listens on `http://localhost:8000`.

### Frontend

```bash
cd frontend
npm install
npm run dev
```

See `docs/AGENT.md` for Codex API key configuration, the tool allowlist, and undeploy risk notes.

## Usage

1. **Add Servers**: Register GPU servers with SSH credentials
2. **Add Models**: Register model paths with GPU requirements
3. **Add Image Versions**: Register deployment image versions
4. **Deploy**: Select server, GPUs, model, image version, and port → click deploy

The platform will:

1. Validate GPU availability and port conflicts
2. Check if model exists on target server
3. Sync model via `rsync` if needed
4. Generate deployment config from Jinja2 template
5. Upload config and execute `docker run` directly on the target server (the legacy `das-start` launcher is no longer used — it injected invalid extra hosts)
6. Wait for the service to pass one real inference request (tiered readiness timeout by model size), then record deployment status in database

## Service Monitoring (code-audit)

The platform ships a service monitoring page at `/code-audit` (`GET /api/code-audit/monitor`): it probes each running deployment's `/metrics` and `/v1/models` endpoints and links to per-instance Grafana dashboards.

- Targets are **derived automatically from running deployments** — deploy or undeploy and the monitor follows within one refresh, no restart needed.
- Exceptions live in `backend/config/code_audit_monitor.json` (`extra_targets` for services outside the platform, `exclude_urls` to hide specific instances); the file hot-reloads on change.
- Unreachable servers are circuit-broken (see below) so a dead host doesn't flood the logs.

## Server Reachability (SSH circuit breaker)

Background collectors (digital twin, container scan, GPU status) share an SSH circuit breaker: after 3 consecutive failures a server enters backoff (1 min → 5 min → 15 min cap) and probes fast-fail instead of hammering the host. The server list shows `不可达 · 上次成功 X 分钟前` — unreachable does not mean deregistered; the server recovers automatically on the next successful connection. User-initiated actions (deploy/undeploy) always run for real and surface genuine SSH errors.

## API Endpoints

| Method | Path                         | Description              |
| ------ | ---------------------------- | ------------------------ |
| GET    | `/api/servers`               | List all servers         |
| POST   | `/api/servers`               | Create server            |
| GET    | `/api/servers/{id}`          | Get server details       |
| PUT    | `/api/servers/{id}`          | Update server            |
| DELETE | `/api/servers/{id}`          | Delete server            |
| GET    | `/api/models`                | List all models          |
| POST   | `/api/models`                | Create model             |
| GET    | `/api/deployments`           | List all deployments     |
| POST   | `/api/deployments`           | Create deployment        |
| GET    | `/api/image-versions`        | List image versions      |
| POST   | `/api/image-versions`        | Create image version     |
| GET    | `/api/gpu-status`            | Get GPU status by server |

## Configuration

### Backend Configuration

Database and SSH settings are configured in:

- `backend/database/models.py` - Database URL (default: SQLite)
- `backend/services/ssh_service.py` - SSH connection handling

### Deployment Template

The `deploy_chat.yaml` template lives at `backend/templates/deploy_chat.yaml.j2` and uses Jinja2 variables for image, GPUs, model path, port, and Consul settings.

## Roadmap

### Shipped after Phase 1 (v0.0.2 – v0.0.7)

- [x] SSE real-time agent conversation streaming (`/api/agent/conversations/{id}/stream`)
- [x] Standard profiles: successful deployments sediment into verified one-click parameters
- [x] Agent copilot with whitelisted tools and confirm-before-execute proposals
- [x] Recipe market for new-model onboarding
- [x] Digital twin resource visualization
- [x] Service monitoring page derived from live deployments (v0.0.6)
- [x] SSH failure circuit breaker for background collectors (v0.0.6)
- [x] Tiered deployment readiness timeouts + stale-action reaping (v0.0.6)
- [x] Connection info cards for third-party integrations (v0.0.6)
- [x] Secret redaction in stored conversations (v0.0.6)
- [x] Deployment lifecycle, port heartbeat, health probe, and GPU history (v0.0.7)

### Not planned for now (no usage evidence — see docs/PRD-v0.0.6.md)

- [ ] WebSocket transport (SSE covers current needs)
- [ ] PostgreSQL migration
- [ ] Platform authentication / multi-tenancy (intranet by design)
- [ ] Auto-restart, image pre-warming, multi registry

## License

Internal use only.
