# 告警值班控制台（FastAPI + SQLite + Docker Compose）

值班工程师维护服务时暂停新故障通知，同时保证通知端不会留下"已恢复但没通知"的故障。
系统由两个容器组成：

| 服务 | 端口 | 职责 |
| --- | --- | --- |
| `alert-app` | 8000 | 告警控制台：事件接入、静默管理、告警/通知状态查询、发件箱 worker |
| `notifier` | 8001 | 本地通知端：接收通知、模拟丢回执、按通知号去重、展示最终状态 |

## 快速启动

```bash
docker compose up --build
# 控制台:   http://localhost:8000/
# 通知端:   http://localhost:8001/
```

`LOSE_FIRST_N=1` 表示每个**新通知号**的首次投递返回 HTTP 500（回执丢失，消息已落库），
应用随后用**同一个通知号**重试，通知端去重后返回成功。设为 0 可关闭模拟。

无 Docker/PyPI 的环境可用标准库 runner 启动（业务逻辑与 FastAPI 版本完全共用 `common/`）：

```bash
ALERT_PORT=8000 NOTIFIER_PORT=8001 \
NOTIFIER_URL=http://127.0.0.1:8001 \
ALERT_DB_PATH=./data/alerts.db NOTIFIER_DB_PATH=./data/notifier.db \
python3 -I runner/__main__.py
```

## 事件接入 API

`POST /api/events`

```json
{ "fingerprint": "hostA/disk", "seq": 1, "kind": "firing", "summary": "disk 92%" }
```

- `kind`：`firing`（触发）或 `recovery`（恢复）
- `(fingerprint, seq)` 唯一；`seq` 在同指纹内严格递增

### 幂等与顺序规则

| 场景 | 行为 |
| --- | --- |
| 同指纹同序同文重试 | 返回 `duplicate_replayed`，沿用原结果，不产生新通知 |
| 同指纹同序异文 | HTTP 409 `conflicting_event`，拒绝 |
| 旧序号（`seq <= current_seq`） | HTTP 409 `stale_event`，当前状态不被改写 |
| 无告警时的恢复 | HTTP 409 `stale_event` |
| 恢复后再次触发 | 轮次（round）+1，视为新一轮，重新走触发/恢复通知 |

## 静默规则

- `POST /api/silence`，body：`{"duration_seconds": 60, "reason": "维护"}`
  （也支持绝对时间 `until_ts`）；`DELETE /api/silence` 立即解除；`GET /api/silence` 查询。
- 静默期内的新触发**只更新告警**（序号/摘要），不产生通知。
- **此前已通知故障的恢复不受静默影响**，恢复通知照常入发件箱。
- 静默到期（或手动解除）后，worker 只补发**仍在触发且本轮从未通知**的故障；
  静默期内已经恢复的轮次保持静默，不会补发。

## 通知投递与去重

- 通知号格式：`{fingerprint}#r{round}:{kind}`，同一轮的 firing/recovery 各一个稳定号码，
  重试永远复用该号码。
- 发件箱表（`notifications`）状态机：`pending → in_transit → delivered`，
  失败按 `attempts` 退避重试（1s 起，上限 30s）。
- **同指纹严格按状态顺序送达**：前一条未 delivered，后一条不会发出。
- 通知端以通知号为主键去重：首次见到的号码落库；同号重试返回 `duplicate: true`，
  只累加 `attempts_seen`；同号异文返回 409。
- 两个 SQLite 库都挂载在 Docker volume，重启后发件箱继续投递、通知端记录保留，
  不漏发、不重复；迟到的旧序号事件无法覆盖恢复后的状态。

## 依赖影响追踪

值班工程师需要一眼看清一个故障会牵连哪些下游服务。控制台维护一张以**告警指纹**为节点的
有向依赖图，并依据触发/恢复事件持续推导每个下游服务受到的上游故障轮次影响。

### 依赖管理

| 方法/路径 | 说明 |
| --- | --- |
| `GET /api/dependencies` | 全部依赖边（`upstream → downstream`，含建立时间） |
| `POST /api/dependencies` | 新增依赖边，body：`{"upstream": "svc/db", "downstream": "svc/order"}` |
| `DELETE /api/dependencies` | 删除依赖边（body 同上）；不存在返回 `not_found` |
| `GET /api/impacts` | 影响记录（影响中在前，历史记录按结束时间倒序） |

- 依赖边表示「下游依赖上游」：上游某轮故障处于 firing 期间，沿边**多级可达**的每个下游
  都会产生一条影响记录。
- **拒绝成环**：自依赖直接拒绝；若新增 `upstream → downstream` 后 downstream 已可沿现有边
  到达 upstream，返回 HTTP 409 `cyclic_dependency`，边不会落库。
- 重复新增同一条边是幂等的（`duplicate_replayed`），不改变任何状态。

### 影响语义

影响表 `impacts` 以 `(下游 target, 上游 source, 故障轮次 round)` 为粒度，记录
`first_affected_at`、`ended_at`、`end_reason`，并用部分唯一索引保证同一三元组至多一条
「影响中」记录。

- **同一份已提交状态**：事件接入与依赖边的增删都在**同一个写事务**内调用影响重算
  （`reconcile_impacts`），影响结果与触发该变化的状态原子提交，交错请求不会读到半成品。
- **多路径不误判**：只要还有任意一条依赖路径从故障轮次到达下游，影响就保持；删掉一条边
  而另一条路径仍在时，首次受影响时间不变。最后一条路径消失才以 `dependency_removed` 结束。
- **按轮次独立**：同一服务被两轮故障影响时各有独立记录。一轮恢复只结束该轮的影响
  （`recovered`），另一轮的首次时间保持不变；恢复后再触发是新一轮，写入全新记录。
- **历史可查**：结束的记录不会被改写或删除；依赖移除后又重新可达时，会再插入一条新记录，
  旧记录（含其首次时间与结束原因）仍可通过 `GET /api/impacts` 查询。
- **与通知解耦**：依赖关系的任何变化都不触碰发件箱与通知端，原有通知不受影响。
- 记录保存在告警库的 Docker volume 中，重启后依赖图、影响中记录与历史记录均保留。

## 其他 API

| 方法/路径 | 说明 |
| --- | --- |
| `GET /api/alerts` | 告警列表（含当前轮 firing/recovery 通知状态）+ 当前静默状态 |
| `GET /api/alerts/{fingerprint}/events` | 单指纹事件历史 |
| `GET /api/notifications` | 发件箱明细（状态、尝试次数、错误、入队/送达时间） |
| `GET /api/notifications`（通知端 8001） | 通知端收到的最终状态 |
| `GET /api/dependencies` / `POST` / `DELETE` | 服务依赖图管理（见上） |
| `GET /api/impacts` | 下游影响记录（影响中 + 历史） |
| `GET /health` | 健康检查 |

## 目录结构

```
common/        # 框架无关的核心逻辑（事件、静默、发件箱、通知端去重、依赖影响追踪）+ SQLite schema
app/           # FastAPI 告警控制台（后台 worker 线程）
notifier/      # FastAPI 本地通知端（丢回执模拟）
runner/        # 纯标准库 HTTP runner，复用 common，供无 PyPI 环境运行与自测
web/           # 两个网页（原生 HTML/CSS/JS，2s 自动刷新）
tests/e2e.py   # 端到端关键链路自测（真实 HTTP + SQLite，无第三方依赖）
Dockerfile / Dockerfile.notifier / docker-compose.yml
```

## 自测

```bash
python3 -I tests/e2e.py
```

覆盖：健康检查与页面/静态资源、幂等/冲突/旧序拒绝、触发恢复全链路、丢回执同号重试、
静默期抑制触发但恢复照发、静默到期仅补发仍触发告警、恢复后再触发新一轮、
同指纹顺序投递、进程重启持久化不重不漏、非法载荷校验；以及依赖影响追踪专项：
依赖增删/幂等/自环与多级成环拒绝、多级传递与恢复结束、两轮故障交错下一轮恢复只结束本轮、
删除单条边而替代路径仍在时影响保持与首次时间不变、最后路径移除按 `dependency_removed`
结束且历史可查、依赖改动不影响通知、重启后依赖与影响记录保留、事件与依赖并发交错后的
最终状态与已提交图完全一致。
