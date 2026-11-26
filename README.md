# 纸本展品解说场亮灯计划 · 展位册页轮展换页

展务用来确定哪些解说场能全程亮灯的服务：登记各件纸本展品当天的光照额度与
最多 18 场解说安排后，系统自动排定计划（必开场排足，再选出各件额度内可开灯
的最多可选场）；亮灯记账、实测补录/更正与重排在同一事务内生效；一旦
“已用量 + 剩余必开场预计用量”超额，照常记账、撤下旧计划并指出超额展品。

本版本新增**同一展位在两件已登记册页（原页 / 替换页）之间按场序轮展换页**：
展务按业务日为展位选定原页和替换页，当天可反复调整“从某个场序起展哪一页”的
换页表；首次换页前展原页。展位的预计量、实测量始终**沿用原页编号**填写，
但预计量按**排定展页**占额度，已亮场按核对一致的**实际展页**扣账。

## 做成的功能

### 基础亮灯计划（原有，保持兼容）

- **展品额度登记**：`POST /exhibits` 登记纸本展品光照额度（如 lux·h）。
- **场次安排**：`POST /sessions` 批量登记当天解说场次（累计 ≤18 场），
  每场含顺序 seq 1–18、是否必开灯、全程亮灯对每件展品的预计用量；登记后自动排计划。
- **自动排计划**：必开场全部排入；可选场用分支限界精确求解多维背包，选出
  不超各件剩余额度的**最多**可选场次，同数量时优先顺序靠前的场次。
- **亮灯记账 / 补录更正**：`POST /lighting-records` 不带 amounts 按预计量扣账；
  带 amounts 按最新实测扣账并替换原扣量，旧记录留痕（active=0）可审计。
- **超额处置**：照常记账、撤下旧计划（plans 置 `withdrawn`），响应与
  `GET /status` 指出超额展品；读数回落后自动重排恢复。

### 轮展换页（本次新增）

- **选定两页**：`POST /booth-rotations` 按业务日为一个展位（`booth_code`，
  可省略，缺省 `default`）选定 `original_page_code`（原页）与
  `replacement_page_code`（替换页），两页都必须是已登记展品。
- **换页表**：`PUT /booth-rotations/{booth_code}/schedule` 整体下发规则
  `{"rules":[{"from_seq":3,"page_code":"page-repl"}]}`——从第 3 场起展替换页；
  规则按 `from_seq` 排序解析，**第一条规则之前的场序一律展原页**；空表 = 全天原页。
  `page_code` 也接受角色名 `original` / `replacement` / `原页` / `替换页`。
- **预计量按排定展页占额度**：场次预计量仍写在原页编号下，排计划/额度总览时
  自动把该展位用量归集到换页表为该 seq 排定的册页（见各查询的
  `planned_estimates`）。
- **已亮场按实际展页扣账**：对含该展位的场次调用 `POST /lighting-records`
  （无论按预计量还是带 amounts 补录）原则上都必须用 `actual_page` 上报实际展页；
  系统核对其与**当前换页表**在该 seq 的排定页一致后才受理（不一致 `409`，
  首次登记缺报 `400`），并把扣款记到实际展页（响应的 `charged_amounts`，
  `usage_after` 按实际展页归集）。补录/更正时若沿用基线写法只发 `amounts`
  而不重复 `actual_page`，会自动继承该场上一条有效记录已核对的实际展页
  （响应的 `actual_page_inherited_from_previous` 标明）。
- **禁止单列替换页用量**：
  - 启用时，若当天已有场次预计量（或有效录入）单独写了替换页编码的用量，
    `POST .../enable` 返回 `409`，`detail.sessions` / `detail.conflicts`
    指出具体场次与用量来源；
  - 启用后，`POST /sessions`、`POST /lighting-records` 的报文里只要出现
    替换页编码的用量键，一律 `400` 退回。
- **改表冲突保护**：调整换页表若会改变任何已亮场（active 记录）已核对的
  实际展页，返回 `409` 与 `conflicts`（含 `session_code`、`seq`、
  `actual_page_code`、`scheduled_page_code` 等），并**保留原换页表和当前计划**
  （整个事务回滚，可用计划 id 不变验证）。
- **换页表与重排同时生效**：合法改表在同一 SQLite 事务内替换规则并重排计划，
  响应直接带 `plan_result`。
- **场次查询给出各场展页**：`GET /sessions` 每场返回 `display_page`
  （以及同义字段 `scheduled_page` / `page` / `display_page_code`、
  各展位映射 `display_pages` / `schedule_pages`、含用量口径 `included`
  的 `booth_pages`、归集后的 `planned_estimates`）；`GET /plan/current`
  的计划项也带 `display_page`；`GET /status` 同时给出轮展配置与各场展页。
- **持久化 / 迁移**：新增 `booth_rotations`、`booth_schedule_rules`、
  `record_actual_pages` 表，`record_amounts` 增加 `charge_code`（实际扣款页）。
  旧库启动时幂等 `ALTER TABLE` 并把 `charge_code` 回填为原展品编码，无需手工迁移。

> 命名兼容：除规范路径 `/booth-rotations...` 外，也注册了 `/rotations...`、
> `/page-rotations...`、`/booths/{code}/...` 以及单展位单例 `/rotation`、
> `/rotation/schedule`、`/rotation/enable` 等别名（别名默认不在 `/docs` 列出）；
> 报文字段同时兼容 `original_page`、`replacement_page`、`booth_id`、
> `start_seq`、`to_page`、`changes` 等常见写法。

## 用 Docker Compose 启动

```bash
docker compose up --build
```

服务监听 `http://127.0.0.1:8000`，SQLite 数据存于命名卷 `exhibition-data`
（容器内 `/data/exhibition.db`，可用环境变量 `APP_DB` 改路径）。
compose 已带基于 `/health` 的 healthcheck。

本地不用 Docker 时（Python 3.11+）：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # 运行服务
pip install -r requirements-dev.txt      # 额外装 pytest/httpx 跑自测
uvicorn app.main:app --port 8000         # 数据默认落 ./data/exhibition.db
```

## 从 /docs 演示“换页 + 补录”

浏览器打开 <http://127.0.0.1:8000/docs>（Swagger UI，接口均带示例报文，
**Try it out → Execute** 即可）。建议所有调用的 `day` 查询参数都填同一个
业务日，例如 `2026-11-27`（也可全部留默认，即服务器当天，但要始终一致）。

1. `POST /exhibits`：登记原页 `page-orig`（额度 100）与替换页 `page-repl`
   （额度 25）。可直接用 schema 示例，把 code 改成这两个。
2. `POST /sessions?day=2026-11-27`：登记 5 场（S1 必开，S2–S5 可选），
   每场预计量都**沿用原页编号** `{"page-orig": 10}`：
   ```json
   [
     {"code":"S1","seq":1,"mandatory":true, "estimates":{"page-orig":10}},
     {"code":"S2","seq":2,"mandatory":false,"estimates":{"page-orig":10}},
     {"code":"S3","seq":3,"mandatory":false,"estimates":{"page-orig":10}},
     {"code":"S4","seq":4,"mandatory":false,"estimates":{"page-orig":10}},
     {"code":"S5","seq":5,"mandatory":false,"estimates":{"page-orig":10}}
   ]
   ```
3. `POST /booth-rotations?day=2026-11-27`：选定两页并启用，换页表为
   “第 3 场起展替换页”：
   ```json
   {"booth_code":"booth-1",
    "original_page_code":"page-orig",
    "replacement_page_code":"page-repl",
    "enabled":true,
    "rules":[{"from_seq":3,"page_code":"page-repl"}]}
   ```
   响应 `plan_result.plan.items` 中 S1/S2 展 `page-orig`、S3/S4 展
   `page-repl`；因替换页额度只有 25，S3/S4 各占 10 可排、S5（再 10 会到 30）
   排不进，可选场为 S2、S3、S4。`GET /sessions` 可核对各场 `display_page`
   与归集后的 `planned_estimates`。
4. **实际展页校验**：`POST /lighting-records?day=2026-11-27` 先故意报错页
   `{"session_code":"S3","actual_page":"page-orig"}` → `409 actual_page_conflict`，
   指出按表应为 `page-repl`；不带 `actual_page` 则 `400 actual_page_required`。
5. **亮灯（按预计量）**：发
   `{"session_code":"S3","actual_page":"page-repl"}` → `201`，
   `applied_amounts` 仍是 `{"page-orig":10}`（原页编号录入），
   `charged_amounts` / `usage_after` 却是 `{"page-repl":10}`（实际展页扣账）。
6. **补录实测**：再发
   ```json
   {"session_code":"S3",
    "amounts":{"page-orig":12},
    "actual_page":"page-repl",
    "note":"补录：换页后实测"}
   ```
   → `charged_amounts={"page-repl":12}`、`usage_after={"page-repl":12}`，
   `replaced` 给出原扣量 10；`GET /lighting-records` 可见旧记录 `active=false` 留痕。
7. **改表冲突**：`PUT /booth-rotations/booth-1/schedule?day=2026-11-27`
   发 `{"rules":[{"from_seq":4,"page_code":"page-repl"}]}`（第 4 场起才换页，
   会让已亮的 S3 从替换页变成原页）→ `409 schedule_conflicts_with_lit_sessions`，
   `sessions=["S3"]`；再 `GET .../schedule` 与 `GET /plan/current`（计划 id
   不变）确认**原表、原计划都保留**。
8. **合法改表 + 同时重排**：下发
   ```json
   {"rules":[{"from_seq":3,"page_code":"page-repl"},
             {"from_seq":5,"page_code":"page-orig"}]}
   ```
   S3 展页不变、S5 第 5 场起换回原页；`200` 响应内 `plan_result` 已重排：
   替换页只剩 S4 占用，S5 回到充裕的原页额度，可选场变为 S2、S4、S5。
9. **启用后拦截单列替换页用量**：`POST /sessions?day=2026-11-27` 发
   `[{"code":"S6","seq":6,"estimates":{"page-orig":10,"page-repl":4}}]`
   → `400 replacement_page_usage_not_allowed`。
10. **启用前的同类拦截**（可另选业务日 `2026-11-28` 演示）：先建一场
    `[{"code":"X1","seq":1,"estimates":{"page-orig":5,"page-repl":7}}]`，
    再 `POST /booth-rotations?day=2026-11-28` 建 `"enabled":false` 的配置，
    然后 `POST /booth-rotations/booth-1/enable?day=2026-11-28`
    → `409 replacement_page_usage_exists`，`sessions=["X1"]`。

原有“亮灯 → 补录 → 超额撤计划 → 更正恢复”的 /docs 流程仍可照下文
“脚本一键演示”或旧版步骤操作（脚本 `scripts/demo.sh`）。

## 脚本一键演示

```bash
# 终端 A：启动服务
APP_DB=/tmp/demo.db /tmp/venv/bin/uvicorn app.main:app --port 8000   # 或 docker compose up

# 终端 B：
./scripts/demo_rotation.sh http://127.0.0.1:8000   # 换页 + 实际展页补录全流程（含预期 4xx）
./scripts/demo.sh          http://127.0.0.1:8000   # 原有亮灯/补录/超额流程
```

`demo_rotation.sh` 固定使用业务日 `2026-11-27` / `2026-11-28`，可重复对新库演示。

## API 一览

| 方法 & 路径 | 作用 |
| --- | --- |
| `POST /exhibits` · `GET /exhibits?day=` | 登记展品/额度；查当天用量（按实际展页归集） |
| `POST /sessions?day=` · `GET /sessions?day=` | 批量登记场次并自动排计划；查场次（含 `display_page`） |
| `POST /lighting-records?day=` · `GET /lighting-records?day=` | 亮灯/补录更正（轮展场次需 `actual_page`）；查留痕 |
| `POST /booth-rotations?day=` · `GET /booth-rotations?day=` | 选定原页/替换页（可带初始规则、是否启用）；查全部 |
| `GET/PUT /booth-rotations/{booth}?day=` | 查/整体改配置（PUT 带规则时同样做冲突校验+重排） |
| `POST /booth-rotations/{booth}/enable?day=` | 启用；单列替换页用量冲突时 409 指出场次 |
| `GET/PUT /booth-rotations/{booth}/schedule?day=` | 查/整体替换换页表；改已亮场展页则 409 保留原状 |
| `GET /plan/current?day=` · `GET /status?day=` · `GET /health` | 当前计划；当天总览；探活 |

## 自测与实测结果（本次收尾核对）

- **自动化测试：`pytest` 共 30 项全部通过**。
  - 原有 `tests/test_api.py` **7 项**全部仍通过（初始计划、扣账移出计划、
    更正替换、超额撤计划、18 场上限、未知展品、背包精确性）——旧 API 行为兼容。
  - 新增 `tests/test_rotation.py` **23 项**，覆盖：换页解析与
    “首次换页前展原页”、角色名规则、各场 `display_page`、预计量向排定展页
    归集并驱动背包、空表全天原页、启用冲突列场次、缺省建草稿+enable 再拒、
    启用后场次/实测单列替换页被退、亮灯缺报/错报实际展页（400/409）、
    预计扣账与实测补录/更正在实际展页额度上替换、补录不重复报页时继承已核对展页、
    原页场次扣原页、
    改表单场/多场冲突清单且原表与计划 id 不变、合法改表同事务重排、
    PUT 资源路径的规则省略沿用两页与同类冲突保护、单例 GET 不清空换页表、
    单例/别名路径、无展位用量场次的展页解析与
    免报 actual_page、`/status` 与 `/health`/`/docs`/OpenAPI。
- **真实 HTTP 实跑**（Python 3.11.2 + 本仓库 pin 的 fastapi 0.165.0 /
  uvicorn 0.54.0 / pydantic 2.14.4，独立临时 SQLite 库）：
  - `uvicorn app.main:app` 正常启动，`GET /health` → 200；
    `GET /docs` → 200，`GET /openapi.json` 含全部新路径且 operationId 无重复。
  - `scripts/demo_rotation.sh` 对全新库完整跑通：成功调用均为 2xx，
    四个预期拒绝分别为错报展页 `409`、改表冲突 `409`、启用后单列替换页 `400`、
    启用前冲突 `409`；S3 预计扣 `page-repl=10` → 补录更正为 `page-repl=12`、
    替换原 10；冲突改表后换页表与计划 id 均不变；合法改表后计划按新展页重排。
  - 原 `scripts/demo.sh` 同机实跑通过：预计扣账、补录替换、超额
    `plan_status=withdrawn` 且指出 `scroll-a`、更正后恢复 active。
- **数据库迁移**：在旧版 7 表结构副本与手工构造的无 `charge_code` 旧表上
  验证 `init_db()` 幂等迁移：新增三表、`record_amounts` 加列并把
  `charge_code` 回填为原展品编码，重复初始化无报错。
- **Docker 静态核对**：`docker-compose.yml` 通过 YAML 解析；Dockerfile
  仅 `COPY app ./app`，新增模块 `app/rotation.py` 会进入镜像；依赖未变化，
  仍是已实测安装通过的 `requirements.txt`；compose 健康检查用镜像自带
  `python` 标准库，不依赖 curl。

## 未完成项 / 说明

- **本开发环境没有 Docker / Compose 可执行文件（也无 root 安装/守护进程），
  因此 `docker compose up --build` 未在本机实际构建运行**；上面的 Docker
  结论仅为配置静态核对 + 等价的本地 uvicorn 实跑。首次在有 Docker 的机器上
  建议仍实跑一次 `docker compose up --build` 验收。
- 场次暂不提供删除/改期接口；如需调整只能另起一天、更正记录，或经换页表调整。
- 额度按“业务日期”（day 参数，缺省服务器当天）隔离；展品编码本身全局登记、
  额度只有一份 `daily_quota`（沿用基线设计，未改成按天额度历史表）。
- 换页粒度是“场序之间”：默认一场解说全程展同一页；若将来一场内可能跨换页
  时刻，需要再引入场内分段用量模型。
- 启用前已亮但未报实际展页的记录，启用时会按当前换页表补 `record_actual_pages`
  快照并把原页编号上的扣款调整到排定展页（响应的 `backfilled_records` 可见）；
  若业务上希望“启用前旧账保持原页扣款不动”，需要再调整这一迁移策略。
- 多用户并发写依赖 SQLite 单文件事务（`BEGIN IMMEDIATE`），适合单馆单机场景；
  未做鉴权。
