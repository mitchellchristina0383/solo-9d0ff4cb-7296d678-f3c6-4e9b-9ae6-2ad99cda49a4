# 四交换机环网拔插 / 广播倒换演练

一个无外部依赖数据库的 Flask 演练页：四台交换机组成环网，可把任意一条链路指定为备用链路，并分别配置每条链路的**开通延时**和**阻塞延时**。页面可从任一台交换机发起广播探测，并按探测时刻真正处于 `forwarding` 的链路计算可达交换机和转发路径。

## 快速开始

### Docker Compose

```bash
docker compose up --build -d
```

打开：

- <http://127.0.0.1:5000>
- 或 <http://127.0.0.1:8000>（Compose 同时映射了 5000 和 8000 到容器 5000）

停止：

```bash
docker compose down
```

容器使用 `waitress-serve` 单进程、多线程运行，内存中保存演练状态和命令队列。

### 本地直接运行

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python wsgi.py
```

打开 <http://127.0.0.1:5000>。

开发自测依赖：

```bash
pip install -r requirements-dev.txt
pytest -q
python scripts/smoke_live.py  # 需先启动服务
```

## 拓扑与默认状态

```text
        L12
 交换机1 ─────────────── 交换机2
   │                       │
L41│                       │L23
   │                       │
 交换机4 ─────────────── 交换机3
        L34
```

四条链路为：

| 链路 | 连接 | 默认角色/状态 |
|---|---|---|
| `L12` | 交换机1 ↔ 交换机2 | 常用，转发 |
| `L23` | 交换机2 ↔ 交换机3 | 常用，转发 |
| `L34` | 交换机3 ↔ 交换机4 | 常用，转发 |
| `L41` | 交换机4 ↔ 交换机1 | 默认备用，阻塞 |

三条常用链路形成无环路径，备用链路阻塞。可以在页面右上角“指定备用链路”下拉框，或在任意链路卡片中选择“设为备用”。

## 实际实现的状态与倒换规则

每条链路有三个实际状态：

- `down`：物理拔出。拔线事件发生的同一请求内立即停止转发；
- `blocked`：已插回或作为备用，物理连接正常但不转发；
- `forwarding`：当前实际转发广播。

每条链路保存两个延时（页面单位为秒，API 也接受毫秒字段）：

- `open_delay_ms`：新下发的“开通”命令从下发到原定生效时刻的延时；
- `block_delay_ms`：新下发的“阻塞”命令从下发到原定生效时刻的延时。

核心规则：

1. **拔线立即生效**：链路马上变 `down`，并从实际转发图删除。
2. **插回先阻塞**：插回只把物理状态恢复，实际状态置为 `blocked`，不会立刻转发。
3. **常用链路断开**：若指定备用链路可用，控制器下发备用链路的开通命令；命令在 `开通延时` 后的原定时刻执行。
4. **修复后切回原线路**：原链路插回后仍阻塞。控制器遵循“先阻塞旧/备用路径，再开通原线路”的顺序：
   - 先按备用链路的 `阻塞延时` 下发并等待阻塞；
   - 备用真正阻塞后，再按原链路的 `开通延时` 下发开通；
   - 最终恢复为常用链路转发、指定备用阻塞。
5. **倒换中可继续拔插**：所有命令都有固定的 `issued_at_clock_ms` 和 `execute_at_clock_ms`。后续拔插、修改延时或再次倒换都不会取消、重排或重算已下发命令。命令到期仍会尝试执行；若链路仍拔出则保持 Down，若开通它会形成环，则被环路保护拒绝并保持阻塞，随后控制器继续收敛。
6. **无环保证**：引擎用并查集检查当前 `forwarding` 图；任何开通命令只有在加入该边不会连接两个已经连通的节点时才会变成 `forwarding`。目标态也遵循“四环链路全部在位时只阻塞指定备用边；至少一条环边缺失时，环已断开，其余在位链路均可转发”。
7. **健康链路不做额外切换**：协调器只处理与目标态不一致且需要倒换的边，不会阻塞本来就在正常转发、且不是新备用角色的健康链路。
8. **广播探测**：从所选交换机开始，只沿当时 `forwarding` 链路做 BFS，返回抵达顺序、未抵达交换机、逐交换机路径和经过链路。BFS 的 visited 集合也是额外防死循环保护。

页面每 750 ms 拉取一次状态，每 250 ms 本地刷新倒计时；后台调度线程每 50 ms 处理一次到期命令。

## HTTP API 摘要

| 方法与路径 | 说明 |
|---|---|
| `GET /api/state` | 完整快照：交换机、链路、命令、事件、最近探测、拓扑无环检查 |
| `POST /api/reset` | 重置为默认无环状态 |
| `POST /api/links/<id>/unplug` | 立即拔线并停止转发 |
| `POST /api/links/<id>/plug` | 插回，先进入 `blocked` |
| `POST /api/links/<id>/toggle` | 切换插拔，也可传 `{"plugged": true/false}` |
| `PATCH /api/links/<id>/delays` | 设置延时 |
| `PATCH /api/links/<id>` | 同上 |
| `POST /api/backup` | body：`{"link_id":"l23"}` |
| `POST /api/links/<id>/backup` | 把该链路设为备用 |
| `POST/GET /api/broadcast` | 从 `source` / `switch_id` 指定的交换机探测 |
| `POST/GET /api/probe` | `/api/broadcast` 的别名 |
| `GET /healthz` | 容器健康检查 |

延时字段示例：

```bash
curl -X PATCH http://127.0.0.1:5000/api/links/l41/delays \
  -H 'Content-Type: application/json' \
  -d '{"open_delay_seconds":1.2,"block_delay_seconds":0.8}'
```

也支持 `open_delay_ms`、`block_delay_ms`，以及 `open_delay` / `block_delay`（按秒处理）。

广播示例：

```bash
curl -X POST http://127.0.0.1:5000/api/broadcast \
  -H 'Content-Type: application/json' \
  -d '{"source":"s1"}'
```

## 补跑调度修复与交付核对（本次修复）

### 复现的问题

连续改选备用链路时调度器迟到（测试中用一次性拨快假时钟模拟；真实环境对应 50 ms 调度线程被阻塞/卡顿后恢复），网页轮询 `/api/state` 触发补跑，旧实现有两处偏差：

1. 到期命令执行后，`_reconcile_locked()` 新下发的后续命令用“当前补跑时刻 + 延时”定时，而不是“前一条原定生效时刻 + 延时”，把本已到期的后续倒换整体推后；
2. `process_due_commands()` 把当前所有到期命令一次性全部执行完才统一 reconcile 一次，新下发的后续命令无法按到期时刻插入到尚未执行的旧命令之前。

实测 A/B 复现（5 次连续改选 `L23→L34→L41→L12→L23`，所有延时 800 ms，调度停到演练时刻 4000 ms 后由页面轮询补跑）：

- 修复前（HEAD 存档版）：四条链路全部 blocked，`L12/L34/L41` 三条 open 命令被错误改期到 4800 ms 仍 pending，从 S1 广播只到达 S1——正是“本该恢复的链路还在等待开通、广播到不了本应接通的交换机”；
- 修复后：补跑严格按 `800 block L23 → 920 block L34 → 1160 block L12 → 1600 open L41 → 1720 open L34 → 1960 open L12` 的原定时刻顺序执行完毕，轮询响应里 `pending=0`、`loop_free=true`，广播到达全部四台。

### 修改内容（仅 `app/network.py`，前端无需改动）

- `_issue_command_locked(..., anchor_clock_ms=None)`：新增锚点时刻。到期命令触发的后续命令，其 `issued_at_clock_ms` 取前一条命令的**原定生效时刻**，`execute_at_clock_ms = anchor + 配置延时`，因此“后续延时从前一条原定生效时刻算起”，且 `execute_at - issued_at == delay_ms` 仍成立。操作员新拔插/改配置触发的命令没有锚点，仍以请求当时为下发时刻。
- `process_due_commands()` 改为确定性的单事件补跑循环：每轮只取到期时刻最早的一条 pending 命令执行，随后立即以该命令原定时刻为锚点 reconcile，让新下发的命令与“已有命令”一起重新按 `(execute_at_clock_ms, id)` 排序，严格按到期先后补跑；零延时链可在同一次调用内全部收敛。保留 10000 级保护上限防止意外死循环。
- 补跑中的命令 `executed_at_clock_ms`、链路 `last_changed_clock_ms` 以及命令/事件日志时间戳统一记为其逻辑生效时刻（原定到期时刻），从而同一组操作在相同演练时刻发生时，网页“下发时刻/原定生效”两列、事件时刻、处理结果与广播可达范围和准点调度完全一致；真实 50 ms 轮询的抖动也不再污染后续命令的定时。
- 拔插、`PATCH` 延时、改选备用的方法本来就先调用 `process_due_commands()`，现在该调用会把“当时已到期、含级联产生且锚点时刻仍 ≤ 当前时刻”的命令全部补完，之后才应用新的拔插/配置变更；已下发命令的到期时刻照旧不重排。
- 防环不变量不变：任何 open 生效前仍做并查集环检查，规划期仍保守排除与 pending open 冲突的开通；补跑任意中间态与终态都无环。

### 本次实测结果

- `python -m pytest -q tests`：**17 passed**（原 12 条全部保持通过，新增 5 条回归：迟到锚点、连续改选准点/补跑逐项等价、变更前先补完到期级联、新旧命令按到期时刻穿插排序、零延时连续改选收敛无环）。
- 差分性质测试（临时脚本，未入库）：随机生成拔插/改延时/改备用脚本与观测时刻，逐字段比较“1 ms 精步准点调度”和“只靠请求/页面轮询补跑”两个引擎的命令全字段、事件、链路状态、拓扑与四源广播结果——
  - 1000 个随机种子、约 22.8 万个观测点：**完全一致**；
  - 最终代码再跑 400 个种子、约 9.15 万个观测点：**完全一致**，且无任何时刻出现转发环。
- `scripts/smoke_live.py` 对 `waitress-serve wsgi:app`（即 Dockerfile 的启动命令）实跑：**LIVE SMOKE PASS**。
- 另写 HTTP 连续改选实测：0.01 s 内连发 8 次备用改选 + 拔插混合扰动，轮询至无 pending，`loop_free=true`，从 s1/s2/s3/s4 广播均达四台：**LIVE ROTATION PASS / LIVE MIXED CHURN PASS**。
- 用 Flask test client + 假时钟验证“迟到 4 s 后第一次 `GET /api/state`”返回的网页 JSON：命令均已按锚点时刻 executed、`pending_command_count=0`、广播达四台：**HTTP LATE CATCH-UP PASS**。
- `node --check app/static/app.js`、Python 编译检查通过；`docker-compose.yml` YAML 解析通过，并用真实 Docker Compose v2.32.4 插件执行 `docker compose config` 校验（见下）。

### Docker Compose 启动情况

本沙箱以非特权 uid 1001 运行（无 `/var/run/docker.sock`、无 dockerd/podman/nerdctl、无 root/sudo、CapEff 为空、`unshare -U` 被运行时 seccomp 拒绝），因此**无法在这里真正运行 `docker compose up --build`**；已安装静态 Docker CLI 27.5.1 与 Compose v2.32.4 插件做配置校验并如实尝试 `up`（守护进程连接失败，详见交付说明/记录）。作为等价验证，已用 Dockerfile 的完全相同启动命令在本机启动演练页：

```bash
/tmp/drill-venv/bin/waitress-serve --host=0.0.0.0 --port=5000 --threads=8 wsgi:app
# 另在 8000 端口起了同样实例，对应 compose 的 8000:5000 映射
```

<http://127.0.0.1:5000> 与 <http://127.0.0.1:8000> 的 `/healthz`、首页、静态资源与全部 smoke/轮询实测均通过。在装有 Docker 的机器上仍按下面标准方式启动：

```bash
docker compose up --build -d
```

## 自测结果（基线记录）

已在交付前执行：

- `python3 -m pytest -q /workspace/tests`：**12 passed**。
  - 初始态备用阻塞、广播可达全部；
  - 拔线立即分区、备用按原定时限开通；
  - 修复后先阻塞备用、再开通原线并切回；
  - 在首次开通延时内插回，已下发备用开通命令仍按原时刻生效，随后切回；
  - 在切回阻塞延时内再次拔线/插回，原阻塞命令时刻不变并按时执行，之后重新收敛；
  - 修改延时不重排旧命令；
  - 500 步随机拔插、改延时、改备用和探测的性质测试，始终满足转发图无环且广播 BFS 可达集合等于实际连通分量；
  - Flask test client 页面、API、零延时同步倒换和参数校验。
- `python scripts/smoke_live.py`：对真实运行的 HTTP 服务通过，覆盖“倒换等待中插回 → 备用按时开通 → 切回阻塞等待中再次拔插 → 原阻塞命令按时执行 → 修复后切回 L23、L41 阻塞、广播达四台”。
- 用 `waitress` 模块在临时端口启动 WSGI 入口并再次运行同一 smoke 脚本：**LIVE SMOKE PASS**。
- 用 jsdom 加载真实页面并模拟点击：四张链路卡、四个 SVG 交换机、拔线后立即 Down、备用待生效提示、选择 S2 探测并显示 S3/S4 不可达、无环徽标均通过。
- `node --check app/static/app.js` 和 Python 编译检查通过。
- `docker-compose.yml` 已用 YAML 解析检查。

基线交付时沙箱没有 Docker CLI/daemon，也没有 podman/buildah；本次复核已补装静态 Docker CLI 27.5.1 + Compose v2.32.4 插件，`docker compose config` 通过，并如实执行 `docker compose up --build -d` 得到 `Cannot connect to the Docker daemon at unix:///var/run/docker.sock`（本容器非特权、无用户命名空间，无法起 dockerd）。Dockerfile 按标准 `python:3.12-slim + pip install requirements + waitress wsgi:app` 编写；本次已用其完全相同的 `waitress-serve` 启动命令在 5000/8000 端口实测通过。

## 本次未完成项 / 受限说明

- **未能在本沙箱真正跑起 `docker compose up --build`**：环境无 Docker daemon/socket、无 root/sudo、CapEff 为空且 `unshare -U` 被 seccomp 拒绝，rootless dockerd 也无法启动。已完成 `docker compose config` 实校验、Dockerfile/Compose 复核，并用镜像同款 waitress 命令在宿主机 5000（及 8000）端口启动演练页，HTTP/smoke/jsdom 均通过；在任意装有 Docker 的机器上 `docker compose up --build -d` 即为完整交付形态。
- 前端 `app.js`/模板本次**未改动**：网页“等待开通”的假象来自 `/api/state` 补跑结果错误，后端修复后 750 ms 轮询自然渲染为已恢复；未做真实浏览器（Chromium）视觉回归，改用 jsdom 加载真实页面验证点击、探测与补跑后渲染。
- 千级种子差分、A/B、线程压力等脚本位于临时目录（沙箱外的 `/tmp/repro`），未放入仓库；沉淀进仓库的是 `tests/test_network.py` 中 5 条确定性回归测试。
- 未执行 `git commit`/推送（按约定需你明确指示后再提交）；当前工作区仅 `app/network.py`、`tests/test_network.py`、`README.md` 三个文件相对初始存档有内容修改。

## 余项 / 可继续增强

- 状态仅保存在单进程内存中，容器重建会恢复初始演练；未接数据库，这对单次演练足够。
- 没有模拟真实数据中心的 MAC 学习、逐包泛洪或 STP 协议报文；这里做的是满足演练语义的确定性三层可达/BFS 模型和环保护状态机。
- 只有一条指定备用链路，符合本次需求；多次断链时广播只到达当前实际连通段，不保证所有交换机可达。
- 若一条过期 `open` 命令在到期时已不再安全，会按时处理但被防环检查压制，并在命令结果和事件日志中标记 `safety_blocked`，随后继续收敛；这是“绝不成环”优先于陈旧命令预期效果的显式策略。
