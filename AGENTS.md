# Oh-My-CSM 开发指南

本文件适用于整个仓库。项目是运维资产与网络拓扑台账，界面、业务错误提示和文档沿用中文。修改前用 `git status --short` 区分已有改动，保留用户的未提交工作。

## 从哪里开始

- **改 API** 时从 `backend/app/api/v1/` 找路由，在 `__init__.py` 注册新路由。请求和响应定义在 `backend/app/schemas/`，跨接口共用的业务规则放在 `backend/app/services/`。同步更新 `frontend/src/api/` 中的 TypeScript 类型和调用方。
- **改界面** 时沿用 Vue 3、`<script setup lang="ts">`、Naive UI 和 UnoCSS。页面在 `frontend/src/views/`，共享组件在 `frontend/src/components/`。复用 `frontend/src/api/client.ts`，它已设置 `/api/v1` 前缀和令牌刷新。新增页面时同时检查路由和侧栏入口。
- **改表结构** 时同步修改 `backend/app/models/` 和 `backend/alembic/versions/`。在模型包的 `__init__.py` 导入新模型，确保 Alembic 能发现。已部署的结构变更用新迁移，核对索引、外键和软删除条件。
- **改写入流程** 时注意 `backend/app/core/database.py` 的 `get_db` 统一提交或回滚，且 `autoflush=False`。需要新 ID 或后续查询依赖本次写入时用 `await db.flush()`。通过 `record_audit` 在同一事务记录变更前后的字段值。

## 按任务检查业务规则

详见 [设计文档](docs/DESIGN.md)。下面的路径相对于 `backend/app/`。

- **资产关系与冲突（§3.2）**　IP 唯一性按网络域判断。设备可加入多个集群，同一活跃集群内同名返回 409，互不相交的集群允许同名。存在同名游离设备时，在可读范围内提示。改关联逻辑时检查双向详情、全局搜索、看板、批量操作和回收站恢复。
- **权限与凭据（§5）**　从 `core/permissions.py` 和 `services/scope.py` 按具体操作解析分组与集群 ACL。列表、计数和搜索先限定范围再分页，详情和写入校验目标实体。跨组迁移检查源组和目标组权限。跨组摘要仅保留允许的基础标识。查看凭据明文同时校验目标的 `asset:read` 与 `credential:reveal`，记录审计并排除明文。
- **端口映射与白名单（§3.2 第 7 条）**　复用 `services/port_mappings.py` 的端口段、冲突和白名单权限逻辑。映射可读不代表关联私有地址组可读。详情、CIDR 反查、风险统计和 Excel 导出都要检查对应权限。编辑时区分未变更的关联与新绑定，至少保留一个私网目标。
- **Excel（§6）**　入口是 `services/excel_engine.py` 和 `services/import_preview.py`。保留标准 8 表、旧 6 表导入和单表宽表映射。预览回滚业务写入，提交校验 `preview_token` 并重新检查权限和冲突。复用 `_apply_field_update`，默认 `merge_non_empty` 保留空单元格对应的原值，显式 `false` 仍须生效。分别校验 `excel:import` 和 `excel:export`。

## 开发与验证

按改动范围选择命令，在表中指定的目录执行。首次安装或依赖变更时，后端用 `uv sync --extra dev`，前端用 `npm ci`。

| 目录 | 用途 | 命令 |
| --- | --- | --- |
| `backend/` | 启动开发 API | `uv run uvicorn app.main:app --reload --port 8000` |
| `backend/` | 后端检查和测试 | `uv run ruff check .`、`uv run pytest -q` |
| `frontend/` | 启动开发页面，5173 代理 API 到 8000 | `npm run dev` |
| `frontend/` | Vitest、类型检查和生产构建 | `npm test`、`npm run build` |
| `deploy/` | 重建与检查本地服务 | `docker compose up -d --build`、`docker compose ps`、`docker compose logs --tail 30 backend` |

- **开发库与测试库分开。** 本地 API 默认连接 PostgreSQL。确认 `DATABASE_URL` 指向开发库后，在 `backend/` 执行 `uv run alembic upgrade head` 和 `uv run python -m app.cli seed`。Compose 后端启动时自动执行这两步，默认未向宿主机发布数据库端口。
- **数据库测试。** [测试夹具](backend/tests/conftest.py) 默认用内存 SQLite 从模型建表，无法验证 Alembic 迁移或 PostgreSQL 行锁。涉及迁移、原生网络类型、约束或并发时，设置 `TEST_POSTGRES_URL` 指向独立 PostgreSQL 测试实例再运行相关 pytest。测试账号需能创建数据库，每个用例自动创建并清理自己的临时库。
- **回归测试。** 在 `backend/tests/` 或 `frontend/tests/` 补充能复现问题的用例。权限变更覆盖授权成功和跨组拒绝或脱敏，Excel 变更覆盖预览、提交和回导。交付时说明实际验证结果及跳过项。
- **部署与数据保护。** 参考 [README](README.md) 配置环境、离线打包或备份恢复。保留已有 `deploy/.env` 和 `pg_data` 卷，常规重建不要执行 `docker compose down -v`。密钥、令牌和数据库备份不得写入版本库。默认部署后检查 `http://localhost:8080/` 返回 200，`/api/v1/health` 返回 `status=ok`。
