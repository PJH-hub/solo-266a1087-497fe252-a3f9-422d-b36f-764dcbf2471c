# 虚机镜像块缓存演示（aiohttp）

用 aiohttp 实现的「虚机镜像按块缓存」演示工程。运维可在网页上选择块执行**预热**或**启动读**，
对本地样例源的指定块注入**慢回源 / 瞬时失败 / 持续失败**，并查看读出内容、命中情况、
跳过原因、淘汰记录和回源次数。

在此之上增加了**停机交接**：宿主机 A 维护前，可在 B 的网页勾选启动块并整批迁到 B；
交接只取 A 当时驻留的内容、全程不回源，且 B 只往空位写、不淘汰已有块。

## 架构

```
浏览器 (8080) ──► 缓存 B cache_app.py (aiohttp, :8080)  ← 保留在线
                      │  ├─ 按块回源 GET http://origin:8081/blocks/{i}
                      │  └─ 交接: GET http://cache-a:8082/api/handover/{self,data}
                      ▼              （只读 A 的本地缓存，不回源）
                 缓存 A cache_app.py (:8082)  ← 即将停机
                      │  按块回源
                      ▼
                 样例源站 origin_app.py (:8081)
```

两套缓存（A、B）是同一份代码，各自有独立容量和内容，共用同一个样例源。
核心逻辑都在 `app/cache_core.py`，与 Web 层分离，不依赖网络即可理解全部缓存语义。

## 用 Docker Compose 启动演示

```bash
cd block-cache-demo
docker compose up --build
```

- **缓存 B（网页）**：<http://localhost:8080/>（顶部显示 `交接源 http://cache-a:8082`）
- **缓存 A**：<http://localhost:8082/>（独立的一套缓存，交接的数据来源）
- 源站直接访问：<http://localhost:8081/>
- 缓存容量由环境变量 `CACHE_CAPACITY` 控制（compose 默认各 8 块；镜像共 16 块）。

环境变量（两套缓存共用，按服务区分）：

| 变量 | 作用 | compose 默认 |
| --- | --- | --- |
| `HOST_NAME` | 在页面上显示的机器名 | `cache-a` / `cache-b` |
| `PORT` | 监听端口 | `8082` / `8080` |
| `ORIGIN_URL` | 样例源地址 | `http://origin:8081` |
| `CACHE_CAPACITY` | 缓存容量（块） | `8` |
| `PEER_URL` | 另一台缓存的地址（B 指向 A；A 留空则无交接按钮） | B=`http://cache-a:8082` |
| `HANDOVER_DELAY` | 网页交接延迟的默认值（秒/块） | `0.5` |

停止：`docker compose down`

## 无 Docker 时的本地运行方式（与容器内是同一份代码）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python app/origin_app.py &                                   # 样例源 :8081
HOST_NAME=cache-a PORT=8082 ORIGIN_URL=http://localhost:8081 CACHE_CAPACITY=8 \
    python app/cache_app.py &                                # 缓存 A :8082
HOST_NAME=cache-b PORT=8080 ORIGIN_URL=http://localhost:8081 CACHE_CAPACITY=8 \
    PEER_URL=http://localhost:8082 python app/cache_app.py   # 缓存 B + 网页 :8080
```

## 网页上能做什么

1. **选择块并操作**：勾选块后批量预热，或按勾选顺序执行启动读；块卡片实时显示
   空位 / 预热块（未用、已读）/ 启动用块 / 交接块 / 回源中，以及每块命中、回源、失败计数。
2. **停机交接（A → B）**：勾选要交接的启动块，设置交接延迟（秒/块），点「交接选中块到本机」。
   块卡片上的「A 驻留」虚线标记显示源机当前持有的块；面板下方显示交接结果
   （整批提交 / 缺块 / 空间不足 / 源机不可用）与本次写入的块。
3. **缓存内容**：容量占用条、块类型、是否用过、字节数、最近读时间，可单块启动读或淘汰；
   交接进行中会显示「已收到 / 预留槽位 / 尚未提交」的进度。
4. **源站故障注入**：按块设置回源延迟（秒）、瞬时失败次数（令牌，每次失败消耗一个）、
   持续失败开关；实时显示该块到达源站的回源次数。
5. **启动读内容查看**：展示命中/未命中/失败、是否共用回源、是否由预热转换而来、
   回源是否发生、是否因无槽位而未入缓存，以及完整内容（预览 + Base64）。
6. **事件流**：`fetch-start / fetch-ok / fetch-failed / prewarm-skip / startup-hit /
   startup-join-inflight / store / store-no-slot / evict / fetch-fail-kept-old /
   handover-start / handover-staged / handover-commit / handover-ok /
   handover-rejected / handover-abort` 等，带原因与参数。

## 已实现的缓存规则

| 需求 | 实现方式 |
| --- | --- |
| 按块数设上限 | `CacheCore(capacity=N)`，占用 = 已缓存条目 + 在途回源预留 + 交接预留，慢预热/慢交接也占槽位 |
| 预热只填空位 | 已缓存→`skip-already-cached-*`；回源中→`skip-inflight-prewarm`；交接目标→`skip-handover-target`；满→`skip-cache-full`，均不回源 |
| 启动读命中预热块即转换 | 命中时 `prewarm → startup`、标记 used，零回源 |
| 缺块优先淘汰未用过的预热块 | 淘汰顺序：未用过的预热块（最早创建）→ 其余按最近读时间 LRU |
| 慢预热不挡其他块的启动读 | 每个回源是独立 asyncio 任务；其他块的启动读立即发起自己的回源 |
| 同块回源共用 | 启动读遇到同块在途任务则加入等待（`startup-join-inflight`），源站只收到 1 次请求；取回后按启动读入缓存（startup 优先于 prewarm） |
| 回源失败不淘汰原块 | 失败仅释放预留、记录 `fetch-fail-kept-old`；旧条目原样保留；缺块失败则不写入任何内容 |
| 重试可再次回源 | 下次读/预热/refresh 重新发起；源站瞬时失败令牌耗尽后自动恢复 |

## 停机交接规则（A → B）

| 需求 | 实现方式 |
| --- | --- |
| 只交接 A 当时驻留的块 | B 调 A 的 `GET /api/handover/data?blocks=…`，A **只读本地缓存**，不驻留的块以 `missing` 返回，绝不回源 |
| B 已缓存的块可计入这批 | 选中块里 B 已缓存的不重取、不再写；结果中列入 `already_resident` |
| 只用空位接收 | 开始交接时按 `capacity - reserved` 计算空位；所需块数超过空位立即拒绝（`handover-insufficient-space`），交接自身从不淘汰 |
| 所选块一次备齐才提交 | 先把所有缺块收进「预留槽位」，全部到齐后在锁内一次性写入；任一步失败都不写入（`handover-missing-blocks` / `handover-source-unavailable` / `handover-incomplete-batch`） |
| 缺块或空间不足报明原因 | 拒绝结果带 `reason`、`missing_blocks`、`needed_blocks`、`free_slots`，网页直接展示 |
| 不留半批、不淘汰 B 的块 | 提交是单个临界区；被选中的块在交接期间被「钉住」，淘汰算法跳过它们 |
| 慢交接时普通启动读照常 | 交接每块之间 `await asyncio.sleep(delay)`，不持锁；期间启动读正常回源 |
| 取到内容却无槽位仍返回字节 | 启动读在无可用槽位时记录 `store-no-slot` 并返回回源字节（响应带 `store_no_slot: true`），不写入、不淘汰 |
| 一次只跑一个交接 | 已有交接在跑时新请求返回 `handover-busy`；`/api/reset` 会中止在途交接并回滚预留 |

## 主要 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/meta` | 块数、容量、源站地址 |
| GET | `/api/state` | 缓存快照、在途任务、事件流、源站配置与回源计数 |
| POST | `/api/prewarm` | body `{"blocks":[0,2]}`，并发预热，逐块返回成功/跳过原因 |
| POST | `/api/blocks/{i}/prewarm` | 单块预热 |
| GET | `/api/blocks/{i}` | 启动读（命中转换 / 未命中回源 / 失败报错） |
| POST | `/api/blocks/{i}/refresh` | 强制再回源，失败保留旧块 |
| POST | `/api/blocks/{i}/evict` | 手动淘汰 |
| POST | `/api/origin/blocks/{i}/config` | 故障注入：`delay_seconds / fail_times / failing` |
| POST | `/api/reset` | 清缓存、清故障注入、清源站回源计数，并中止在途交接 |
| GET | `/api/handover/self` | 本机驻留块列表（供对端交接） |
| GET | `/api/handover/data?blocks=0,1` | 本机驻留块的字节（Base64）；不驻留的返回 `missing`，不回源 |
| GET | `/api/handover/source` | B 代理查询 A 的驻留块列表（网页用） |
| POST | `/api/handover` | B 执行交接：`{"blocks":[0,1],"delay_seconds":0.5}` |

## 自动化验证

```bash
python tests/test_e2e.py --base http://localhost:8080           # 原有 37 项
python tests/test_handover.py                                    # 交接 50 项
```

两个脚本仅依赖标准库，对运行中的服务发起真实 HTTP 调用。
`test_e2e.py` 覆盖 6 组共 37 项断言（容量与跳过原因、预热转启动、淘汰优先级、慢预热不阻塞+同块共用、
失败保留+重试恢复、并发预热跳过）。`test_handover.py` 覆盖 7 组共 50 项：
混合批次（B 已有计入、A 驻留取走、交接零回源）、缺块整批拒绝且无半批、空间不足预先拒绝且不淘汰、
慢交接时普通读照常并验证无槽位仍返回字节、交接后读零回源、并发交接拒绝、A 侧数据端点不回源。

Compose 启动后两个脚本都可直接跑。跨主机停机验收需手动执行（见下）。

### 停机交接手动验收（A 停机后 B 仍可读）

```bash
# 1) 在 A 上准备驻留块，B 上准备一个已有块
curl -XPOST localhost:8082/api/prewarm -d '{"blocks":[2,3,4]}' -H 'Content-Type: application/json'
curl -XPOST localhost:8080/api/prewarm -d '{"blocks":[9]}' -H 'Content-Type: application/json'
# 2) 在 B 上交接
curl -XPOST localhost:8080/api/handover \
  -H 'Content-Type: application/json' -d '{"blocks":[2,3,4,9],"delay_seconds":0.3}'
# 3) 停掉 A，并让源站对 2/3/4 持续失败，排除“其实偷偷回源了”
docker compose stop cache-a
for i in 2 3 4; do curl -XPOST localhost:8081/config/blocks/$i \
  -H 'Content-Type: application/json' -d '{"failing":true}'; done
# 4) 从 B 读这些块：应全部 result=hit、origin_fetch=false、字节正确
for i in 2 3 4 9; do curl -s localhost:8080/api/blocks/$i; echo; done
```

## 目录结构

```
block-cache-demo/
├── Dockerfile
├── docker-compose.yml     # origin + cache-a + cache-b 三服务
├── requirements.txt
├── app/
│   ├── common.py          # 镜像参数与块内容
│   ├── origin_app.py      # 样例源：块服务 + 故障注入
│   ├── cache_core.py      # 缓存核心（容量/预热/启动读/淘汰/共用/失败处理/交接）
│   ├── cache_app.py       # 缓存服务 HTTP 层（一套代码，A/B 用环境变量区分）
│   └── static/            # 网页（原生 JS，无构建）
└── tests/
    ├── test_e2e.py        # 原有缓存语义端到端验证
    └── test_handover.py   # 停机交接端到端验证
```
