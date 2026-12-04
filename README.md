# novel-platform

个人网文创作平台 · foundation 服务（作品、三区存储、本地安全与权威 Git 仓）。

纯 Python 3.11 标准库实现，无第三方依赖、无页面，纯 HTTP API。

## 启动

```bash
export NOVEL_DATA_ROOT=/path/to/data-root   # 必填：数据根目录
export NOVEL_PLATFORM_TOKEN=<本地令牌>        # 或数据根 config/local.json 提供 {"token": ...}
export NOVEL_HOST=127.0.0.1                  # 默认 127.0.0.1（仅 loopback）
export NOVEL_PORT=8080                       # 默认 8080，0 = OS 分配
python -m novel_platform
```

安全默认：仅绑定 loopback；无令牌配置拒绝启动；「关认证 + 非 loopback 绑定」组合拒绝启动。

## 三区布局（数据根下）

- `runtime-workspaces/<work_id>/` — Runtime 工作区（非权威，可随意写）
- `candidate-store/<work_id>/` — 不可变候选存储
- `repos/<work_id>/` — 权威 Git 仓库（平台独占逻辑写入口，路径不对 Agent 暴露）

## 调用示例（Windows / Git Bash）

```bash
export NOVEL_TOKEN=<令牌>
curl -s http://127.0.0.1:8080/api/health
curl -s -H "Authorization: Bearer $NOVEL_TOKEN" http://127.0.0.1:8080/api/v1/works
curl -s -X POST -H "Authorization: Bearer $NOVEL_TOKEN" -H "Content-Type: application/json" \
  -d '{"title":"示例作品","source_type":"original","seed":"一句话创意"}' \
  http://127.0.0.1:8080/api/v1/works
```

## 端点面（/api/v1，统一包络 ok/result | ok/error{code,message,details}）

- 作品：`POST/GET /works`、`GET /works/{id}`、`GET /works/{id}/overview`、`GET /works/{id}/operations`
- 候选与晋升：`POST/GET /works/{id}/candidates`、`GET /candidates/{id}`、`POST /candidates/{id}/confirm`、`POST /works/{id}/finalize`、`POST /works/{id}/re-baseline`
- 快照/存稿/导出/发布：`POST/GET /works/{id}/snapshots`、`GET /works/{id}/stockpile`、`POST /works/{id}/exports`、`POST /works/{id}/releases`、`POST /releases/{id}/schedule`、`POST /releases/{id}/mark-published`
- 系统：`GET /api/health`、`GET /openapi.json`（匿名）、`GET /api/v1/agent-bundle`

约定：写冲突 409（`*.conflict` 族，details 含期望/实际）；校验与门禁拒绝 422（`request.validation_failed` / `checkpoint.rejected`，details 含 checkpoint 与 failed_rules）；关键写操作支持 `Idempotency-Key` 幂等重放。MVP 不提供 API 硬回退端点。
