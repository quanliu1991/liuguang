# Changelog

## [v0.0.7] - 2026-12-30

- **Deployment lifecycle**: stop / start / restart keep the DB row; start and restart enter `starting` until watch/scan confirms the container is back
- **Faster status sync**: TCP port heartbeat, SSE deploy events, periodic health probe, GPU metric history, and Prometheus scrape targets
- **Safer scan and cleanup**: inspect/GPU probe failures skip deletion; manual scan bypasses the background SSH circuit breaker
- **Deploy correctness**: clone/profile/agent clone keep `api_key` and protocol; `--port=` rewrite; failed remote delete keeps the row; recipe deploy auto-picks free GPUs
- **Observability**: twin keeps unreachable servers; monitor keeps unreachable services; agent redaction/clip/`get_deployment`/profile command passthrough fixes

## [v0.0.6] - 2026-10-19 (dev branch)

Evidence-driven release (see `docs/PRD-v0.0.6.md`): every requirement traces to production DB, real user messages, git history, or nginx/journal logs.

- **Connection info cards (R1)**: unified `base_url` / `model_name` / api-key status for third-party integrations — `GET /api/connection-cards`, per-deployment card, api-key backfill/rotation endpoint, agent tool `get_connection_info`, deploy-list UI with copy buttons
- **SSH circuit breaker (R2)**: background collectors (digital twin / container scan / GPU) fast-fail on unreachable hosts with exponential backoff (1→5→15 min cap after 3 consecutive failures); `servers.last_seen_at` + `ssh_consecutive_failures` persisted; server list shows 「不可达 · 上次成功 X 分钟前」
- **Tiered deployment timeouts (R3)**: readiness wait scales with model weight (<20GB 15 min / 20–60GB 25 min / ≥60GB 40 min), progress messages show remaining time, timeout keeps the container for inspection; startup reaping of stale agent deploy actions stuck in `running`
- **Monitor config derived from deployments (R4)**: `/api/code-audit/monitor` targets auto-derived from running deployments + `extra_targets`/`exclude_urls` in hot-reloaded JSON config
- **Secret redaction (R5)**: high-confidence bare-password patterns (privileged username followed by strong secret line) redacted on persist; history cleanup script `scripts/redact_history_secrets.py` (applied to production: message #98 root password removed)

## [v0.0.5] - 2026-10-19

- Standard profiles & one-click standard deploy (`(model × gpu_type × image)` → verified parameters, sediment-on-success, locked profiles never overwritten)
- Agent `prepare_deployment` defaults everything from the profile; overrides surface as `deviations`
- Recipe market: new-model onboarding via official vLLM recipes, verification deploy sediments into a profile
- Two rounds of full defect fixes (backend pytest 316 passed, flake8 clean; frontend tsc/eslint/vitest clean)

## [v0.0.4] - 2026-10 (approx.)

- External resource pulling & recipes foundation (download tasks, recipe cache)
- Recipes agent tools + AI hardware-adaptation prompts
- Recipes page & download task panel
- Directory concurrent fetching and route/serialization fixes

## [v0.0.3] - 2026-09 (approx.)

- Workbench-style agent conversation shell & theming
- Image location service, deployment clone & snapshot services
- Container scan hardening (7 fix rounds: vLLM serve CMD parsing, external-change sync, two-phase stale cleanup)
- Model discovery via recursive `find`; card estimation driven by real measurements (SSH `du` / location size), name-based inference forbidden
- Database guardrails: refuse silent fresh-DB creation, startup auto-backup to `backend/backups/`
- SSE idle timeouts (no more TestClient hang / slow shutdown)
- Deployment switched from `das-start` to direct `docker run` (das-start injected invalid extra hosts)

## [v0.0.2] - 2026 (approx.)

- WebSocket-era notes moved: agent streaming shipped as SSE instead
- Misc hardening between MVP and v0.0.3 ramp-up

## [v0.0.1] - 2026-05-09

### Initial Release - MVP

#### Features

- **Server Management**: CRUD operations for GPU servers with SSH credentials (user/password/key-based auth)
- **GPU Status Monitoring**: Real-time GPU memory usage collection via `nvidia-smi`
- **Model Registry**: Register models with path, GPU requirements, and size metadata
- **Image Version Management**: Track deployment image versions with version tagging
- **One-Click Deployment**: Form-based deployment with server, GPU, model, and image selection
- **Automatic YAML Generation**: Jinja2 template renders `deploy_chat.yaml` from deployment parameters
- **Model Syncing**: Automatic `rsync` model transfer to target servers
- **Deployment Execution**: Automatic `das-start start deploy_chat.yaml` via SSH
- **Deployment Tracking**: Record all deployments with status in SQLite database
- **GPU Visualization**: Frontend displays GPU memory usage for informed selection

#### Tech Stack

- Frontend: React 19, Vite 8, Ant Design 6, TypeScript, TailwindCSS, Framer Motion, Lucide Icons
- Backend: FastAPI, SQLAlchemy, Jinja2, Paramiko
- Database: SQLite
- Deployment: das-start CLI tool

#### Architecture

- Service-layer architecture with clear separation between API routes and business logic
- Unified SSH service abstraction via Paramiko
- Jinja2-based YAML templating (no hardcoded deploy configs)
- SQLite database with SQLAlchemy ORM

#### Known Limitations

- No WebSocket real-time log streaming
- No Consul health monitoring UI
- Manual port allocation
- No auto-restart on deployment failure
- Single SQLite database (PostgreSQL upgrade planned)
- No multi-tenant or permission system
