---
name: restart-liuguang
description: >-
  Start and restart the LiuGuang backend and publish frontend builds.
  Use whenever this repo needs the running service updated: 重启, 启动,
  重新编译前端, rebuild, npm run build, systemctl, uvicorn, nginx, or
  after backend or frontend changes that should go live.
---

# 重启流光服务

线上只有一个后端进程，由 systemd 管理。前端没有独立进程，nginx 直接读 `frontend/dist`。

| 部分 | 怎么跑 | 对外 |
|---|---|---|
| 后端 | `liuguang.service`，用户 `qjsys`，工作目录 `backend/`，`venv/bin/uvicorn app:app --host 127.0.0.1 --port 8100 --workers 1` | 只监听本机 8100 |
| 前端 | nginx 站点 `liuguang`，`root` 为 `frontend/dist`，`/api/` 和 `/ws/` 反代到 `127.0.0.1:8100` | 80 端口 |

仓库根目录：`/home/qjsys/lq/projects/26_projects/liuguang`。

## 只改了前端

编译进 dist 即可。不要重启 systemd，也不要 reload nginx。Vite 会给资源换文件名，`index.html` 不走长缓存，刷新页面就能拿到新包。

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/frontend && npm run build
```

## 改了后端，或前后端都改了

前端有改动时先执行上面的 `npm run build`，再重启后端。用 systemd，不要另起 uvicorn。

```bash
sudo systemctl restart liuguang.service
```

服务没在跑时用启动：

```bash
sudo systemctl start liuguang.service
```

`TimeoutStopSec` 是 10 秒。启动后容器扫描在后台线程里跑，接口大约几秒内可访问。数字孪生第一次采集大约要一分钟，这不代表启动失败。

## 确认已经起来

```bash
systemctl is-active liuguang.service
curl -sf -o /dev/null -w 'api:%{http_code}\n' http://127.0.0.1:8100/api/servers
curl -sf -o /dev/null -w 'ui:%{http_code}\n' http://127.0.0.1/
```

`is-active` 为 `active`，两个 curl 都是 `200`，才算更新完成。告诉用户刷新浏览器。

## 不要这样做

- 不要 `pkill` uvicorn，也不要 `nohup` 再起一个进程。端口 8100 归这个 unit，第二个进程会抢端口。
- 只改前端时不要重启后端。
- 不要为了前端编译去改 nginx 或 systemd unit，除非用户明确要求。
