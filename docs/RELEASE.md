# 发布路径与发布依据

本文只记录**仓库里写明的**启动与更新入口。线上机器是否正在跑这些脚本、计划任务是否已注册、GitHub Secrets 是否可用，仓库本身看不到，不能据此声称已经核对过线上部署。

## 仓库里写明的路径

| 环境 | 入口 | 启动命令 | 说明 |
|---|---|---|---|
| Windows 物理机生产更新 | 计划任务 `LocaStudentAutoUpdate` → `scripts/windows/Update-And-Restart.ps1` | `Start-KnowledgeCenter`：`python -m daphne -b 0.0.0.0 -p 8000 loca_stude_django.asgi:application` | 与登录启动 `Start-AllServices.ps1` / `Start-KnowledgeCenter.ps1` 同一 Daphne 入口。更新前先跑 `scripts/run_release_regression.py`。回归或构建失败时保留当前健康服务。 |
| Windows 开机 | `scripts/windows/Start-AllServices.ps1` | 同上 Daphne，另起 Celery worker/beat 和可选 Actuator | 依赖先于知识中心。 |
| Windows 本机手工（开发/局域网说明） | `scripts/start_backend.ps1` | `python backend\manage.py runserver 0.0.0.0:8000` | 开发入口，不是物理机自动更新入口。UI 自动化 WebSocket 需要 Daphne。 |
| Linux / macOS 本地 | `scripts/start_backend.sh` | `python backend/manage.py runserver 127.0.0.1:8000` | 本地开发。前端热更新另用 `scripts/start_frontend.sh`。 |
| 执行器 | `loca_stude_Actuator/start.bat` 或 `python main.py --id ...` | Actuator 自己的进程 | 版本见 `websocket_client.py` 的 `VERSION`，连接后上报后端。 |
| GitHub Actions | `.github/workflows/deploy.yml` | **不启动线上进程** | 在 `pull_request` 和 `push main` 上跑发布回归。不再 SSH，也不使用 `pm2` / `app.js`。 |

旧的 GitHub Actions 脚本是：

```text
git pull origin main; npm install; pm2 restart my-app || pm2 start app.js --name 'my-app'
```

它与 Windows 更新脚本的 Daphne 启动不一致，仓库里也没有 `app.js`。现流程改为：CI 只回归；Windows 物理机继续走 `Update-And-Restart.ps1`。

## 发布顺序

1. 拉到候选提交。
2. 当前健康服务保持运行。
3. 跑发布回归；失败则不切换。
4. 按需安装依赖、migrate、构建前端（写入 `frontend/dist/build-id.json`）。这些步骤仍不停止健康服务。
5. 构建就绪且对话空闲后，再切换进程。嵌入式 Qdrant 与业务 SQLite 按仓库说明只允许单 Django 进程占用，因此切换窗口仍是先停旧进程再启新进程；停之前新版本必须已经就绪。
6. 等待 `GET /api/health/` 返回新后端提交后，写入 `data/logs/release.json`。

本仓库改动不会替你 SSH 到线上，也不会触发生产发布。

## 每次验收记录的版本

`apply_acceptance` 把下列字段写入任务 `acceptance.release`，任务快照、`/api/orchestrator/agent-loop/metrics/` 的 `deploy`、以及 `/api/health/` 都能回读：

- `frontend_build_id`：前端构建号
- `backend_commit`：后端运行提交
- `executor_version`：已连接执行器版本，未连接时用仓库 Actuator `VERSION`
- `model_version`：当前激活模型的供应商和名称
- `strategy_version`：任务或当前编排策略版本

记录里不包含密码、验证码、API Key 或部署凭据。
