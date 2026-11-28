# 瓷汀工场·釉料版次留存

以活跃快照低水位计算可见版本和可安全清理的历史版本。面向演示数据和本地复现，场景、操作剧本和业务边界见 [BUSINESS.md](BUSINESS.md)。

## 业务模块

- 配方版本
- 读快照
- 回收预检
- 留存批单

## 本地运行

```sh
cp -n .env.example .env
docker compose up -d --build --wait
```

- 工作台 `http://127.0.0.1:18295`
- FastAPI 文档 `http://127.0.0.1:19295/docs`
- MySQL 8.0 端口 `127.0.0.1:17795`，账号 `app`，演示库 `workflow`
- `docker compose exec -T backend python -m scripts.seed_demo` 手动重跑演示数据
- `docker compose logs -f backend worker` 查看运行情况
- `docker compose down` 停容器并保留演示卷

### 演示账号

统一密码 `Demo-Walkthrough-2026`。

| 账号 | 角色 | 能执行的操作 |
|---|---|---|
| `operator` | 经办员 | 读取档案、创建实验输入、提交执行、导出结果 |
| `reviewer` | 复核员 | 读取、导出和签署结果 |
| `viewer` | 观察员 | 读取、导出已有结果 |

`SEED_DEMO=true` 启动时生成账号与一个业务样例。工作台新建档案会预填样例。可编辑表单中的数值、文本和结构化 JSON 后提交。业务说明中的原始文件是上游示例，演示数据通过表单录入。角色枚举位于后端 `src/constants/workflow.py` 与前端 `src/constants/workflow.js`。执行状态枚举也位于这两个文件，使用于队列、列表和执行详情。证据校验码是报告 JSON 按 UTF-8、键排序且省略多余空格序列化后的 SHA-256。

### 分段存证

大档报告可能比后台可用内存还大，证据因此按段保存，而不是整份装进一个字段：

- 工作线程逐行生成报告，并把行装进有上限的段（`EVIDENCE_SEGMENT_BYTES`，默认 256 KiB），边生成边累计整份规范 JSON 的 SHA-256，不整体拼接报告。
- 每段单独保存为 JSON 数组，带段内校验码与字节数，按 `(run_id, segment_index)` 唯一。段内容在 MySQL 用 `LONGTEXT`，不会被 64 KiB 截断。
- 中断或失败后重试沿用同一执行与同一批段：已核对完好且内容一致的段原样复用，损坏或缺段的段就地重算，绝不追加重复的版次或快照读数。重试只在 `attempt_token` 仍属于当前尝试时写段。
- 每次执行有独立编号，同一档案并发预检时各段归各次执行，互不覆盖。
- 整份核对通过（段数齐全、逐段校验码相符、整份 SHA-256 与存证一致）后才开放复核签署和下载。复核接口与下载接口都会现场复算；缺段或篡改返回 409。
- 证据页按原顺序分节逐段载入，每段核对通过才显示。下载得到规范 JSON，可用同一口径复算校验码：`sha256(UTF-8, 键排序, 无多余空白的 JSON)`。旧版整份证据（`report` 列）照常打开、下载与校验，无需迁移。

`backend/src/services/evidence.py` 是纯分段生成器，`evidence_store.py` 负责落库、续跑与核验，`evidence_store.DbStore` 是唯一写段入口。

## 工程结构

| 服务 | 实现 |
|---|---|
| frontend | Nginx 与原生 HTML、CSS、JavaScript |
| backend | Python 3.11、FastAPI、SQLAlchemy |
| worker | Python 持久队列执行与 Redis 唤醒信号 |
| db | MySQL 8.0，持久卷保存档案、执行、证据及审计 |
| redis | Redis 7，追加日志卷保存队列唤醒信号 |

编辑 `backend/src/services/domain.py` 可修改试算方法与业务表单说明。API 路由、数据定义和页面位于 `backend/src/routes/`、`backend/src/models/` 与 `frontend/src/pages/`。开发时更新源文件后重新构建对应服务。

`.env.example` 提供 `FRONTEND_PORT`、`BACKEND_PORT`、`DB_PORT`、`DB_PASSWORD`、`AUTH_KEY` 、`SEED_DEMO` 与 `NETWORK_SUBNET`。修改 `NETWORK_SUBNET` 可避开本机现有容器网段。所有发布的端口绑定本机回环地址。接入独立部署前需配置自己的凭据并按业务范围做独立验收。

[MIT License](LICENSE)
