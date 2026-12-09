# 运动地垫底纹分级

弈田体育地材厂两条覆纹线的来料实验室的纯后端工作流。每班从底纹卷材上裁片并在三个档位量摩擦、凸纹深度和压回量。原先把三读数换算成一个等级，双纹过渡片易碰到切线，返样又不能看见两种相邻等级的隶属差。向裁片复核台交接有序纹组、次选等级和两组隶属度，过渡片可两档对照复测。

## 目录结构

```text
├── backend/                   构建 FastAPI 服务和后台计算进程
│   ├── migrations/            PostgreSQL 建表脚本，定义用户、数据集、计算任务和审核记录
│   ├── scripts/               装载演示账号和样本数据
│   │   └── seed_demo.py       创建演示用户并导入本项目的样本批次
│   ├── src/                   API 和后台任务共用的 Python 源码
│   │   ├── app.py             FastAPI 应用入口，挂载路由和中间件
│   │   ├── worker.py          后台进程入口，领取并执行队列中的计算任务
│   │   ├── domain/            运动地垫底纹分级的输入约束、算法和样本生成逻辑
│   │   │   ├── contract.py    定义观测字段、取值范围和计算参数
│   │   │   ├── algorithm.py   实现模糊 C 均值
│   │   │   └── fixture.py     生成演示用的合成观测数据
│   │   ├── models/            读写 PostgreSQL 中的用户、数据集、任务和审计记录
│   │   ├── routes/            提供登录、数据集导入、任务查询和结果审核接口
│   │   ├── schemas/           校验数据集和计算任务的请求字段
│   │   └── services/          处理数据导入、执行计算，并导出审核通过的结果
│   ├── Dockerfile             构建 API 和后台进程共用的镜像
│   └── requirements.txt       后端 Python 依赖
├── gateway/                   Nginx 入口配置，将 HTTP 请求转发至后端 API
└── docker-compose.yml         配置网关、API、后台进程、PostgreSQL 和 Redis
```

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18284/healthz
curl --fail http://127.0.0.1:18284/api/workflow
```

直接访问 API 使用端口 19284，通过网关使用 18284，PostgreSQL 映射至 17784。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `mat-grip-crossline-Q8.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-mat-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/mat-underside-coupons` 定位 `mat-grip-crossline-Q8.csv`。自有批次通过 `POST /api/mat-underside-coupons` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项（含双纹过渡片与冲顶片）。
5. 审核员检查 模糊 C 均值 指标 `holdout_mean_distance`。门槛为 ≤ 0.52，该指标只按准予分级的正常片计算；低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

### 冲顶片隔离与冲突处置（单片冲顶不连累整批）

来料批中混入一片“范围内冲顶片”（读数仍在合同区间内但顶到包络上限、相对三档结构成为极端上尾）时，旧流程会让该片参与三档中心拟合，导致原最高档正常片被改判、冲顶片反成唯一最高档，并因指标被污染而整批退回。修复后的流程在拟合前确定性筛查冲顶片（`src/domain/quarantine.py`，合同包络多通道/触顶规则加模型残差与最高档 singleton 安全网）：

- 冲顶片在拟合前剔除，**不改写同批正常片档位、不占用 `texture_grade` 档位**；正常片按剔除后的同一确定性模型复算，档位与干净批完全一致（演示批 180 片仍为 55/65/60，原最高档 60 片不变）。
- 冲顶片**保留在 `artifact.records` 中不丢失**：`texture_grade`/`admitted_grade` 为 `null`，`provisional_texture_grade` 保留模型的临时判档与两组隶属度供复测对照，`review=true`、`disposition=qc_retest_hold`、`qc_intercept=true`，并标明复测去向 `retest_destination=qc-retest-bench`（`retest_destination_name=质检复测台（两档对照复测）`，另有 `retest_route`/`retest_target` 别名）。
- 质检必须拦截：`handoff.qc_hold_ids`、`handoff.retest_items` 与 `GET /api/runs/{id}/qc-holds` 给出拦截片和复测路由；复核片清单见 `handoff.review_coupons`。
- 现场不愿整批陪停与质检拦截发生冲突时，流程**明确选一边**：采用“单片隔离、批次继续”的定向拦截策略（`handoff.resolution_policy=quarantine_single_coupon_continue_lot`，`resolution.chosen_side=targeted_qc_interception_with_lot_continuation`，`whole_lot_stop_required=false`）。此时正常片指标达标即 `eligible=true`，动作码为 `release_texture_grade_guide_with_qc_retest_hold`，审核员可 `approve` 并在说明中写明处置；`handoff.admission`（别名 `admission_changes`）写明准入变化：`mode=partial_quarantine`、`total_rows/admitted_count/held_count`、`admitted_grade_counts` 与每片 held 记录的去向。
- 若剔除冲顶片后正常 population 自身仍未过门槛，则回到原规则 `repeat_mixed_texture_coupons`，整批退回、审核只能拒绝；冲顶片记录仍保留并带复测去向。

读接口对同一已发布运行做进程内短缓存并在终审时失效，数据库连接池放宽到 32；32 路并发回读（memberships / run 详情 / release / CSV / qc-holds）在本机实测最大延迟远低于 2 秒。

登录请求样例

```bash
curl --fail http://127.0.0.1:18284/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-mat-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 业务发布接口

审批通过后，`GET /api/runs/{id}/release/mat-grade-memberships` 发布运动地垫底纹分级的交接结果，主字段为 `texture_grade`。
参数 `mode=all|routine|review` 用于筛选，`limit` 和 `offset` 用于分页。
按 `texture_grade` 返回分组数量和复核数，可把 `group_totals` 中的键传给 `group` 取得组内分页。
被隔离的冲顶片 `texture_grade` 为 `null`，不计入任何档位分组（计入 `unscored_count`），其复测去向等字段随记录返回；准入与拦截清单见发布体的 `handoff.admission`，也可用 `GET /api/runs/{id}/qc-holds` 单独读取。
响应包含原始观测批次 SHA-256，便于下游追踪。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `dry_grip` | 0.05–2 |
| `wet_grip` | 0.02–1.6 |
| `relief_mm` | 0.03–5 |
| `recovery_pct` | 0–100 |

调优字段为 `fuzziness`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛、冲顶片筛查隔离（`quarantine.py`）和样本。
- `backend/tests/` 为冲顶片交接修复的纯领域回归测试（`pytest`）。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
