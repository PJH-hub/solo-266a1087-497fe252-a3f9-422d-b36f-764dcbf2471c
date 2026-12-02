# 虚机镜像块缓存演示（aiohttp）

用 aiohttp 实现的「虚机镜像按块缓存」演示工程。运维可在网页上选择块执行**预热**或**启动读**，
对本地样例源的指定块注入**慢回源 / 瞬时失败 / 持续失败**，并查看读出内容、命中情况、
跳过原因、淘汰记录和回源次数。

## 架构

```
浏览器 (8080) ──► 缓存服务 cache_app.py (aiohttp, 端口 8080)
                      │  按块回源 GET http://origin:8081/blocks/{i}
                      ▼
                 样例源站 origin_app.py (aiohttp, 端口 8081)
                 16 块 × 4KiB 伪镜像 + 每块延迟/失败注入
```

核心逻辑都在 `app/cache_core.py`，与 Web 层分离，不依赖网络即可理解全部缓存语义。

## 用 Docker Compose 启动演示

```bash
cd block-cache-demo
docker compose up --build
```

- 操作界面：<http://localhost:8080/>
- 源站直接访问：<http://localhost:8081/>
- 缓存容量由环境变量 `CACHE_CAPACITY` 控制（compose 默认 8 块；镜像共 16 块）。

停止：`docker compose down`

## 无 Docker 时的本地运行方式（与容器内是同一份代码）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python app/origin_app.py &            # 样例源 :8081
ORIGIN_URL=http://localhost:8081 python app/cache_app.py   # 缓存 + 网页 :8080
```

## 网页上能做什么

1. **选择块并操作**：勾选块后批量预热，或按勾选顺序执行启动读；块卡片实时显示
   空位 / 预热块（未用、已读）/ 启动用块 / 回源中，以及每块命中、回源、失败计数。
2. **缓存内容**：容量占用条、块类型、是否用过、字节数、最近读时间，可单块启动读或淘汰。
3. **源站故障注入**：按块设置回源延迟（秒）、瞬时失败次数（令牌，每次失败消耗一个）、
   持续失败开关；实时显示该块到达源站的回源次数。
4. **启动读内容查看**：展示命中/未命中/失败、是否共用回源、是否由预热转换而来、
   回源是否发生，以及完整内容（预览 + Base64）。
5. **事件流**：`fetch-start / fetch-ok / fetch-failed / prewarm-skip / startup-hit /
   startup-join-inflight / store / evict / fetch-fail-kept-old` 等，带原因与参数。

## 已实现的缓存规则

| 需求 | 实现方式 |
| --- | --- |
| 按块数设上限 | `CacheCore(capacity=N)`，占用 = 已缓存条目 + 在途回源预留，慢预热也占槽位 |
| 预热只填空位 | 已缓存→`skip-already-cached-*`；回源中→`skip-inflight-prewarm`；满→`skip-cache-full`，均不回源 |
| 启动读命中预热块即转换 | 命中时 `prewarm → startup`、标记 used，零回源 |
| 缺块优先淘汰未用过的预热块 | 淘汰顺序：未用过的预热块（最早创建）→ 其余按最近读时间 LRU |
| 慢预热不挡其他块的启动读 | 每个回源是独立 asyncio 任务；其他块的启动读立即发起自己的回源 |
| 同块回源共用 | 启动读遇到同块在途任务则加入等待（`startup-join-inflight`），源站只收到 1 次请求；取回后按启动读入缓存（startup 优先于 prewarm） |
| 回源失败不淘汰原块 | 失败仅释放预留、记录 `fetch-fail-kept-old`；旧条目原样保留；缺块失败则不写入任何内容 |
| 重试可再次回源 | 下次读/预热/refresh 重新发起；源站瞬时失败令牌耗尽后自动恢复 |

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
| POST | `/api/reset` | 清缓存、清故障注入、清源站回源计数 |

## 自动化验证

```bash
python tests/test_e2e.py --base http://localhost:8080
```

仅依赖标准库，对运行中的服务发起真实 HTTP 调用，覆盖 6 组共 37 项断言
（容量与跳过原因、预热转启动、淘汰优先级、慢预热不阻塞+同块共用、失败保留+重试恢复、
并发预热跳过）。Compose 启动后同样可以直接跑这个脚本。

## 目录结构

```
block-cache-demo/
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── app/
│   ├── common.py          # 镜像参数与块内容
│   ├── origin_app.py      # 样例源：块服务 + 故障注入
│   ├── cache_core.py      # 缓存核心（容量/预热/启动读/淘汰/共用/失败处理）
│   ├── cache_app.py       # 缓存服务 HTTP 层
│   └── static/            # 网页（原生 JS，无构建）
└── tests/test_e2e.py      # 端到端验证
```
