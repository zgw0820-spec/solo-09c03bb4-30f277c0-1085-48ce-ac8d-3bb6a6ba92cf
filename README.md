# MinIO 录像保全与单键清理 API（FastAPI）

面向取证与下架两个环节：

1. **保全 API**：取证员用**案号**把同一段录像的指定**内容版本**锁到约定的 UTC 截止时间
   （COMPLIANCE 保留期），全部版本核实达标后出具**回执**；回执与登记持久化，服务重启不丢。
2. **清理 API**：录像下架（普通 `DeleteObject`）后清理旧版本。**仍在保全期内的版本和
   删除标记保留**，同键未受锁保护的旧版本照常回收；删除标记只有在旧内容确认全删后才回收。

## 1. 保全业务规则

| 规则 | 实现方式 |
| --- | --- |
| 提交案号 + 桶 + 键 + 内容版本 ID 清单 + UTC 截止时间 | `POST /preservations`；截止时间必须带时区（建议 `Z`），统一归一到 UTC |
| 首次申请截止时间须在未来 | 新案号登记前校验，否则 HTTP 400 `deadline_not_future`，且不消耗该案号 |
| 同案号登记后参数固定 | 登记内容 = 桶、键、**版本集合**（与顺序无关）、截止时间（同一时刻即可，与时区写法无关）；冲突请求 HTTP 409 `case_conflict`，**在任何改锁调用之前**退回，响应列出冲突字段 |
| 设置或延长 COMPLIANCE 保留期 | 无锁版本：新设 `COMPLIANCE` 至截止时间；已有更早保留期：延长到截止时间 |
| 已有更晚保留期继续沿用 | 现有 `retain-until ≥ 截止时间` 时不改写，标注 `kept_existing_retention`；两个案号可保全同一版本，互不影响 |
| 改锁应答丢失也要按版本核实 | `put_object_retention` 报错（含超时/连接中断）后**逐版本重新读取保留状态**再判定；核实通过仍算达标并注明 `note` |
| 全部达标才出具回执 | 每个版本都以读回的 `retain-until ≥ 截止时间` 为准；回执含案号、桶、键、版本清单、截止时间、签发时间与逐版本保留详情，`receipt_id` 为登记内容的 SHA-256 |
| 未全部达标 | 响应 `status=incomplete`：`confirmed_versions` 列已达标版本，`failed_versions` 逐版本给出原因；**已生效的锁继续保留**，不回滚 |
| 截止前可重提原申请补办 | 相同参数重提是幂等修复：重新核实/补锁，回执不变（`receipt_id`、`issued_at` 稳定） |
| 回执可重取，重启也一样 | 登记与回执落盘（JSON 文件，原子写），`GET /preservations/{案号}` 随时重取；compose 中用命名卷持久化 |
| 下架后清理 | 保全锁（COMPLIANCE 未到期）使批量删除逐版本返回 `AccessDenied` → 版本与删除标记保留；未受锁保护的旧版本正常删除 |

### 保全流程

```text
POST /preservations {case_number, bucket, key, version_ids[], deadline}
  1. 案号已登记？
     ├─ 是 → 逐字段比对（桶/键/版本集合/截止时间），不一致 → 409 case_conflict（未碰任何锁）
     └─ 否 → 截止时间须在未来（400）；list_object_versions 校验桶/键存在（404）；
             原子登记（register_if_absent，并发下同案号只登记一次）
  2. 逐版本处理（删除标记 ID → delete_marker_not_preservable；未知 ID → version_not_found）：
     ├─ 读当前保留状态（get_object_retention；5xx 时回退 head_object 读锁元数据）
     ├─ 已覆盖截止时间 → 不动（kept_existing_retention）
     └─ 否则 put_object_retention(COMPLIANCE, deadline)；
        无论写调用成败，都重新读回核实 —— 应答丢失以读回为准
  3. 全部达标 → 出具并持久化回执（status=preserved）
     否则 → status=incomplete，列明已确认版本与其余版本原因，已生效锁保留
```

### `failed_versions[].reason` 取值

- `version_not_found`：该键下不存在此内容版本
- `delete_marker_not_preservable`：该 ID 是删除标记，不能作为保全对象
- `lock_update_failed`：改锁被拒绝（如后端 4xx），读回确认未达标
- `retention_insufficient`：写调用未报错但读回仍不达标
- `verification_unavailable`：改锁后无法读回核实（应答丢失且重读也失败）
- `deadline_passed`：补办时截止时间已过且版本未锁到约定时间（过期后不再改锁）

### `confirmed_versions[].action` 取值

- `retention_set`：新设 COMPLIANCE 锁
- `retention_extended`：已有更早保留期，延长到截止时间
- `kept_existing_retention`：已有更晚/同等保留期，原样沿用

## 2. 清理业务规则（沿用既有契约）

| 规则 | 实现方式 |
| --- | --- |
| 桶开启版本控制与对象锁 | 演示脚本建桶时带 `ObjectLockEnabledForBucket` 并启用 Versioning |
| 每键最多 100 个版本（含删除标记） | 首次列举后计数，`> 100` 直接拒绝（HTTP 409 `too_many_versions`） |
| 只受理最新版本为删除标记的键 | 否则 HTTP 409 `latest_not_delete_marker` |
| 按首次列出的版本 ID 清理 | 删除请求只使用首次快照中的 ID；快照后新版本标注 `concurrent_new_version` |
| 确认旧内容全删后才回收删除标记 | 删除后重新列举逐版本核对，再做最终列举确认 |
| 锁保护 / 删除失败 / 未确认 → 保留标记 | 任一内容版本仍在，则所有删除标记保留，原地址继续 404/405 |

## 3. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/preservations` | 提交保全申请（幂等；冲突 409；返回回执或失败原因） |
| GET | `/preservations/{case_number}` | 重取案号登记与回执（未知案号 404 `case_not_found`） |
| GET | `/buckets/{bucket}/keys/{key:path}/versions` | 查看某键的版本/删除标记（取证选版本用） |
| POST | `/cleanup` | 下架后的单键清理 |

保全请求体：

```json
{
  "case_number": "CASE-2026-0001",
  "bucket": "videos",
  "key": "evidence-recording.mp4",
  "version_ids": ["b4b6c018-…", "f8b71228-…"],
  "deadline": "2026-12-01T19:00:28Z"
}
```

保全响应（`status` 为 `preserved` 或 `incomplete`；完整样例见 `demo/sample-response.json`）：

```json
{
  "case_number": "CASE-2026-0001",
  "status": "preserved",
  "message": "all 2 version(s) confirmed locked until at least 2026-12-01T…; receipt issued",
  "confirmed_versions": [
    {"version_id": "b4b6c018-…", "action": "retention_set", "mode": "COMPLIANCE",
     "retain_until": "2026-12-01T19:00:28+00:00", "verified": true}
  ],
  "failed_versions": [],
  "receipt": {"receipt_id": "abf54706…", "issued_at": "2026-11-30T19:00:28+00:00", …}
}
```

交互式文档：服务启动后访问 `http://localhost:8000/docs`。

## 4. 用 Docker Compose 启动

```bash
docker compose up -d --build
# MinIO:       http://localhost:9000  控制台 http://localhost:9001 (minioadmin/minioadmin)
# 保全/清理 API: http://localhost:8000
```

环境变量（`docker-compose.yml` 已配默认值）：
`MINIO_ENDPOINT`、`MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY`、`MINIO_REGION`、
`MINIO_MAX_VERSIONS_PER_KEY`（默认 100）、
`MINIO_STORE_PATH`（保全登记/回执落盘路径，默认挂到命名卷 `preserve-data`）。

## 5. 演示：保全 + 清理全流程

样例数据（桶 `videos`，建桶即开启对象锁 + 版本控制）：

| 键 | 内容 | 演示点 |
| --- | --- | --- |
| `evidence-recording.mp4` | 3 个无锁内容版本 | 案号保全 2 个版本 → 下架 → 清理：保全版本与删除标记留下，第 3 个版本被回收 |
| `archive-recording.mp4` | 1 个内容版本 | 部分失败分支（真实 ID + 不存在的 ID → `incomplete`，无回执） |
| `locked-recording.mp4` | v1 COMPLIANCE 24h；v2 Legal Hold；已下架 | 清理全保留，原地址持续 404 |
| `expired-lock-recording.mp4` | 保留期已过 + 无锁版本；已下架 | 全清，同名可重传 |
| `not-taken-down.mp4` | 活键 | 清理被拒（409） |

```bash
# 1) 注入样例数据
docker compose exec cleaner python -m demo.seed
# 2) 保全端到端演示（申请→回执→重取→冲突→两案号→部分失败→下架→清理，全断言）
docker compose exec cleaner python -m demo.preserve_demo
# 3) 清理端到端演示（既有）
docker compose exec cleaner python -m demo.run_demo
# 4) 或者在宿主机用 curl 试跑保全+清理（脚本见下）
bash demo/preserve_requests.sh
```

等价 curl（脚本 `demo/preserve_requests.sh` 即这套请求，可直接跑）：

```bash
# 发现版本 ID
curl -s http://localhost:8000/buckets/videos/keys/evidence-recording.mp4/versions
# 提交保全
curl -s -X POST http://localhost:8000/preservations -H 'Content-Type: application/json' -d '{
  "case_number":"CASE-2026-0001","bucket":"videos","key":"evidence-recording.mp4",
  "version_ids":["<v1>","<v2>"],"deadline":"2026-12-02T00:00:00Z"}'
# 重取回执
curl -s http://localhost:8000/preservations/CASE-2026-0001
# 下架（普通删除，产生删除标记）
docker compose exec cleaner python -m demo.takedown videos evidence-recording.mp4
# 清理：保全版本与删除标记保留，未受锁版本回收
curl -s -X POST http://localhost:8000/cleanup -H 'Content-Type: application/json' \
  -d '{"bucket":"videos","key":"evidence-recording.mp4"}'
```

> 注意：`preserve_requests.sh` 每次用当前时间 +24h 生成截止时间；同一案号重复跑会因
> 截止时间不同而得到 409——这正是「同案号参数固定」契约的表现，换案号即可重跑。

## 6. 目录结构

```text
app/
  config.py        # MINIO_* 环境变量配置（pydantic-settings）
  s3.py            # boto3 客户端（path-style、SigV4）
  preservation.py  # 保全核心逻辑（登记/冲突/改锁/核实/回执，无 Web 依赖，可单测）
  store.py         # 案号登记与回执的 JSON 落盘存储（原子写、进程内锁）
  cleanup.py       # 清理核心逻辑（无 Web 依赖，可单测）
  main.py          # FastAPI 路由与错误映射
demo/
  seed.py              # 建桶 + 样例数据（含保全演示键）
  preserve_demo.py     # 保全端到端演示（真实 HTTP + S3 交叉核实，带断言）
  run_demo.py          # 清理端到端演示（既有）
  takedown.py          # 下架辅助（普通 DeleteObject）
  preserve_requests.sh # curl 版保全+清理试跑脚本
  sample-response.json # 真实响应样例
tests/
  fake_s3.py           # 实现对象锁语义的内存 S3（含改锁故障注入）
  test_cleanup.py      # 清理契约测试
  test_preservation.py # 保全契约测试
docker-compose.yml / Dockerfile / requirements.txt
```

## 7. 自测结果（本仓库交付前实测）

- 单元测试：`pytest` **41/41 通过**（清理 18 + 保全 23）。保全覆盖：首次截止时间校验、
  登记/冲突（逐字段，且断言冲突前零改锁调用）、新设/延长/沿用更晚保留期、两案号保全同一
  版本、改锁应答丢失读回核实、改锁失败与补办重提、部分失败原因清单且已生效锁保留、
  无法核实分支、删除标记/未知版本 ID、截止后重提不再改锁、回执与登记重启后仍在
  （新 store 实例同文件重取）、存储文件损坏拒绝启动、保全+清理联动（保全版本与删除标记
  留下、未受锁版本回收）、HTTP 层全部状态码（200/400/404/409/422）。
- 端到端：当前沙箱**没有 Docker 守护进程**，MinIO 官方二进制下载站此前返回 410，
  故用 PyPI 的 `moto[server]==5.2.6` 独立 S3 服务做真实 HTTP 验证：
  - `demo/preserve_demo.py` 全部断言通过：申请→回执→S3 直读锁状态交叉核实→回执重取→
    相同重提回执不变→冲突 409→第二案号沿用更晚保留期→过期首申 400→部分失败无回执→
    下架后清理只回收未受锁版本、原地址保持 404；
  - **服务重启后回执重取一致**（重启前后 `receipt_id` 相同）；
  - `demo/run_demo.py`（清理既有演示）全部通过；
  - `demo/preserve_requests.sh`（curl 脚本）全流程跑通。
- 自测中发现并修复的真实问题：
  1. botocore 的 `ClientError` **不继承** `BotoCoreError`，单捕后者会漏掉 4xx/5xx 错误 →
     改锁与核实的异常捕获改为显式 `(ClientError, BotoCoreError)`；
  2. 清理侧锁详情解析只认扁平键名，真实 boto3 响应（`Retention.Mode`）会丢模式信息 →
     兼容两种返回结构；
  3. moto 的 `get_object_retention` 直接 500（其自身缺陷）→ 核实路径增加
     `head_object` 锁元数据回退读取（真实 MinIO 两种读法都支持）。

## 8. 未完成 / 限制项

- 未在真实 MinIO 容器中验证（环境无 Docker、MinIO 下载站 410）；`docker-compose.yml`
  固定了具体 RELEASE 镜像 tag，具备 Docker 的环境可直接 `docker compose up` 复现。
- moto 不强制「COMPLIANCE 锁不可缩短」，真实 MinIO/S3 在服务端强制；本服务自身也
  只做「新设或延长」，从不缩短保留期。
- moto 的 `get_object_retention` 返回 500，演示环境走 `head_object` 回退核实；清理响应
  中 `lock` 详情字段在 moto 下为 `null`（真实 MinIO 会显示保留模式与到期时间）。
- 持久化用单 JSON 文件 + 进程内锁，按**单副本**部署定位；多副本需要换共享存储
  （如数据库）并把登记改为条件写。
- API 未加认证/鉴权，按内网工具定位；如需暴露，应在反向代理或 FastAPI 层补齐。
- 保全与清理均为同步请求：单键版本上限 100，逐版本改锁+核实一次请求内完成，未做异步化。
