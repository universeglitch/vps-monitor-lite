# VPS Monitor Lite · 架构与代码入口

[当前交接](HANDOFF.md) · [开发路线](ROADMAP.md) · [部署说明](DEPLOYMENT.md) · [测试报告](TEST_REPORT.md)

本文描述 2027-01-02 工作区的实际实现。页面仍内嵌在 Python 文件中；模板拆分、通用前端状态管理和新版安装工具属于规划。

## 设计原则

- **一个管理进程、一个回环监听器、一份会话。** 页面切换只改变视图。外部任务按需启动，HTTP 队列、资源队列和任务执行时间都有上限。
- **观察和变更分开。** 程序、单元、配置、运行状态分别取证。查询失败保留「未知」；修改绑定用户确认与当前状态，不能因刷新而重放。
- **只管理有明确归属的数据。** 认证、面板偏好、Xray 配置事务和资源预算各有存储与恢复流程。安装程序文件不隐含创建单元或接管用户入站。
- **失败时保留证据。** 预算缺失、压力或事务不确定时停止相应操作；不停止代理来腾出内存。测量工具和在线准入承担不同职责。

## 一次请求经过哪里

```text
浏览器 /   主面板 + 按需挂载的详细面板
    │ HTTPS，保留外部 Host 和 Origin
    ▼
反向代理 → 回环 HTTP → main.Server / Handler
                         ├─ auth.Auth / Store：会话、密码、密钥、认证备份
                         ├─ function.PanelBackend：偏好、模块、节点、诊断、配置预览
                         ├─ function.ModuleInstaller：安装准备、取消、发布程序
                         └─ function.Coordinator：共享依赖、API 管理等
                               ├─ active.Active：systemd 状态、启停、测活
                               ├─ Discovery / XrayTransaction：发现、变更、回滚
                               └─ Memory / ResourceGate：运行时资源检查
```

`main.cli()` 装配依赖。`Handler` 有些路径直接调用 `Auth` 或 `Active`，有些经 `PanelBackend` 和 `Coordinator`。查调用链时从路由开始。`resource_benchmark.py` 是独立测量工具，不在每次 HTTP 请求中运行。

| 文件 | 主要入口与职责 |
| --- | --- |
| [main.py](main.py) | `cli()`、`Server`、`Handler`、`PAGE`。单个监听器，两个 HTTP 工作线程，等待队列上限为 2。包含登录页、主面板、共享弹窗和视图切换。 |
| [panel.py](panel.py) | `render_components()` 返回详细视图的样式、内容、脚本。`get_server_diagnostics()` 执行 VPS 检测，`port_active()` 核对本地监听。直接运行此文件会退出。 |
| [function.py](function.py) | `PanelBackend` 组合实际状态，`ModuleInstaller` 发布制品，`XrayTransaction` 管理配置事务，`BoundedCommand` 限制外部任务。 |
| [active.py](active.py) | `Active.inspect()`、`snapshot()`、`set_service()`、`apply_xray()`、`tick()`；固定管理 `xray.service` 和 `cloudflared.service`。 |
| [auth.py](auth.py) | `Auth` 与 `Store` 实现认证数据、会话代次、密码、API Key、密钥轮换及加密备份。资源密集操作通过 `Auth.cost()` 申请预算。 |
| [resource_probe.py](resource_probe.py) | 阶段 B 只读探针：读取 `/proc`、cgroup 层级、内存事件及环境特征。 |
| [resource_benchmark.py](resource_benchmark.py) | 阶段 C：测量窗口、外部证据、预算计算、正式文件提交与恢复。 |

### 数据归属与恢复边界

| 存储位置 | 读写者与约束 |
| --- | --- |
| `--data` 下的 `auth.json`、`sessions.json`、密钥、API 对象和备份 | `auth.Store` 要求运行用户持有，私有目录 0700、文件 0600。最外层事务持有跨进程 `flock`，嵌套调用共享锁。`Auth` 使用固定 Argon2id v19（8192 KiB、3 次、并行度 1、32 字节输出、16 字节盐），不自动导入旧库。 |
| `panel-preferences.json` 与 `/etc/node-panel/panel-config.json` | `PanelBackend` 通过 Store 保存视图、显示名称和已确认的节点元数据；读取部署提供的元数据，叠加本地偏好。节点清单不直接暴露分享凭据。 |
| `--xray-config` 与 `--data` 中的 `xray-transaction.json`、`xray-owned.json`、`disabled-inbounds.json` | 分别是受管配置、事务记录、归属与停用定义。仅处理明确拥有的标签；`--cloud-config` 由管理员维护。 |
| `--resource-profile` 与模块暂存目录 | 启动时读取预算；可选 `module_store` 指向管理员暂存的程序及面板用户持有的 `bin/`。正式预算另由 `ProfileWriter` 管理，详见[部署边界](DEPLOYMENT.md#试用预算与服务前提)。 |
| 进程内状态 | `Active` 的期望状态和测活开关、确认令牌、CSRF 密钥、诊断缓存和准入队列均随进程重新建立。重启后不能沿用旧确认。 |

## 双面板和会话

1. `GET /` 返回 `main.PAGE`，包含封装为 `mountDetailed(root, bridge)` 的详细视图脚本。`panel_md5()` 在生成页面时计算应用代码标识。
2. `GET /session` 读取当前会话的 CSRF 令牌。首次未登录的 401 显示登录表单。`POST /login` 成功后设置 `__Host-vps_session`，有效期 24 小时，使用 `HttpOnly`、`Secure` 和 `SameSite=Strict`。
3. POST 校验外部 `Host`、`Origin` 和 JSON 请求。除登录及恢复入口外，还校验会话与 `X-CSRF-Token`。首次初始化、向空库恢复仅通过本机 CLI。
4. `openDefault()` 刷新主面板并读取 `/preferences`。首次进入详细面板时，`switchPanel()` 通过 `POST /view` 获取样式与标记，在 `#detailHost` 的 Shadow DOM 中挂载页面。后续切换复用已挂载视图，地址始终是 `/`。
5. `bindDefault()` / `renderDefault()` 使用服务端返回的 `default_panel` 同步按钮。切换视图不会改写偏好、注销会话或重启服务。偏好以外的业务数据仍有各自的刷新时机。

| 功能 | 当前接口或存储 | 边界 |
| --- | --- | --- |
| 默认视图、节点名称 | `/preferences`、`/node/name` → `panel-preferences.json` | 独立元数据，改名不改写入站配置 |
| 节点与分享 | `/nodes`、`/node/share`、`/node/qr` | 列表不预取分享链接和二维码，显示后可隐藏二维码 |
| 状态与检测 | `/detail` 的 `status`、`serverdiag` | 状态中的内存来自 `/proc/meminfo`，不是资源准入余量。服务端诊断缓存 60 秒 |
| 浏览器检测 | `runBrowserChecks()` | 浏览器直接请求固定网站，`no-cors` 完成不代表 HTTP 状态码成功 |
| 模块与测活 | `/modules`、`/heartbeat` | 测活意图保存在进程内，关闭测活不停止运行中的服务 |

访客卡片、`visitor` 操作、请求头解析及访客查询缓存已删除。`serverdiag` 仍执行 DNS、TCP、HTTPS 和 **VPS 自身**的出口查询。首次挂载会读取状态并执行诊断；手动刷新网络诊断仅发一个后端 `serverdiag` 请求。

## 模块安装和运行状态

### 状态的来源

- `Discovery.program()` 先查受管 `bin/`，再查 `PATH`。`Active.inspect()` 保留 `load_state`，仅 `loaded` 和 `not-found` 分别对应 `installed=true/false`；被屏蔽或未确认时为 `null`。`Active.snapshot()` 对查询错误单独标记，`_unit_active()` 不把缺失或过渡状态判为停止。
- `PanelBackend.modules()` 用一次 Xray 配置读取和节点元数据判定各入站。`installed` 还可能来自运行中的服务，不能替代 `program_installed`。`checks` 描述程序、单元、服务和配置，`next` 给出下一步。`services` 是服务级运行状态，区别于单个入站的 `active`。
- `visible` 决定列表是否展示，`controllable` 决定当前能否切换。`_control_blocker()` 核对单元、配置、入站归属及自检条件。`prepare_service()` 重新读取状态，只接收可操作且确需切换的项。正式执行仍需授权和运行时资源检查。
- WS、XHTTP、REALITY 是一个 Xray 程序下的不同入站。`panel` 是详细视图，两个页面及 `prepare_service()` 都会把它排除在受控服务之外。
- **需要特别核对的差异：** `main.cli()` 用 `shutil.which('xray')` 和 `--single-writer` 决定是否创建 Xray 后端。`Discovery` 能在受管目录看到程序，不代表 `PATH`、配置、服务单元或自检条件已经满足。

### 只读复查

主面板与详细视图共用 `moduleWindow()`。`readModules()` 合并同时进行的请求，用同一次 `POST /modules` 的结果刷新弹窗、`renderServices()` 和已挂载的 `serviceBlock()`。复查不请求网络诊断、安装准备或服务确认。请求失败时两边撤下旧控件，原弹窗可重试。

HTTP 层将当前 `ModuleInstaller` 传给 `modules()`。缺少程序时，每种程序只调用一次 `installation_issue()`，读取预算、目标、暂存包元数据和权限，不下载、不执行程序、不签发令牌。`install_blocked` 仅用于展示先决条件；实际安装仍需重新校验。

### 安装只负责发布程序

`POST /module/install` 接受三类请求：只给 `service` 进入 `preflight()` 和 `prepare()`；带 `cancel` 消费确认令牌；带 `confirmation` 进入 `execute()`。令牌与当前会话、代次、入口和准备结果绑定，单次有效，期限 120 秒。

面板 HTTP 安装 Xray 或 Cloudflared 需要管理员预置 `module_store`。准备阶段检查预算与目标；确认后复核制品并发布，拒绝覆盖已有程序。不会创建 systemd 单元、生成配置或启动代理。详细面板文件走独立的固定版本分支。参见[暂存清单和权限](README.md#模块管理的受限安装)。

### 服务与配置事务

1. `/service/prepare` 与 `/service/apply` 分离预览和确认。Xray 只修改项目拥有的入站，归属和停用定义分别保存在 `xray-owned.json`、`disabled-inbounds.json`。
2. `/xray/preview` 和 `/port/preview` 共用候选检查。`preview_mapping()` 核对归属、端口、单写者及配置指纹，运行候选自检。`/xray/apply` 消费确认，再由 `XrayTransaction.configure()` 检查并应用。
3. 事务记录从 `PREPARED` 到 `CONFIG_APPLIED`、`SERVICE_VERIFIED`、`COMMITTED`。应用失败进入 `ROLLBACK_REQUIRED`，回退成功为 `ROLLED_BACK`；外部改写或已尝试回退时停止自动覆盖。`XrayTransaction.recover()` 在需要重启时要求明确确认，当前没有对应的 HTTP 恢复路由。
4. Cloudflared 使用独立的 `Active.set_service()`。`main.cli()` 装配的 `readiness()` 尚不能验证 Cloudflared 程序与配置，因此拒绝启动。混合请求可能在 Xray 提交后遇到 Cloudflared 失败，不能视作整体已回退。
5. `start_monitor()` 启动测活线程，每 60 秒检查一次。只处理已开启测活且本进程记录为期望运行的服务。尊重 systemd 的重启策略，恢复尝试有限次和退避。

**启停边界：** 当受管入站已存在但 Xray 服务停止时，旧逻辑会跳过该标签，可能返回空 `results`。现在该项只读且无法进入确认。直接启动共享服务仍待[配置与启停计划](ROADMAP.md#2-配置启停与恢复)落实。

## 资源边界

### 运行时准入

`function.Memory.sample()` 直接读取 `/proc` 和 `/sys/fs/cgroup`，取 `MemAvailable`、可见各有限额层的 `memory.max - memory.current` 和 `RAM_LIMIT - 顶层 current` 的最小值，负余量按 0 计。层级或 `high/max/oom/oom_kill` 计数变化触发压力拒绝；用量增长本身已反映在余量中。`RAM_LIMIT = 200_000_000` 是应用记账上限，不能等同于服务 `MemoryMax` 或隔离任务上限。

`ResourceGate.__call__()` 分登录和普通两条通道，每条最多一个执行、一个等待，默认等待 2 秒。普通操作须满足 `available ≥ reserve + 本项预算 + login`；登录须满足 `available ≥ reserve + login + 已准入的普通预算`。排队结束及执行业务前再次检查。`normal` 是内部通道名，不能作为第 18 项预算。

`main.cli()` 从 JSON 提取 `profiles` 和 `reserve`，检查基本类型、数值范围及可选清单权限；`ResourceGate` 按传入的键查询。当前启动链没有调用 `resource_probe.py`、`validate_profile()` 或 `ProfileWriter.recheck()`，没有强制完整操作集合、时效、环境和恢复状态，也没有读取 `available_floor`。[阶段 D](ROADMAP.md#d生产-resourcegate-接入)负责补齐正式加载与拒绝规则。

### 操作映射

下表按 `resource_benchmark.ALL_OPS` 列出代码路径。前 10 项经 `Auth.cost(kind)` 进入运行时 gate，本机基准用 `AuthFixture` 和独立临时认证库；随后 4 项由 `CapabilityRunner` 执行。基准用 `_NullGate` 隔离准入开销，不替代生产 `ResourceGate` 测试。后三项只能导入外部测量。

| 预算键 | CLI 或 POST 入口 → 准入调用点 | 测量范围与差异 |
| --- | --- | --- |
| `initialize` | `--initialize` → `Auth.initialize` | 空库初始化并核对恢复记录 |
| `login` | `/login` → `Auth.login` | 预建会话，再登录并验证新会话 |
| `change-password` | `/password` → `Auth.change_password` | 已登录用户修改密码，核对修订号 |
| `recovery` | `/recover` → `Auth.recover` | 恢复密钥重置密码，核对修订号 |
| `api-change` | `/api/create`、`/api/delete` → `Coordinator.api` → `Auth.create_api/delete_api` | 基准执行创建及删除；列表和读取不走此预算 |
| `export` | `/backup/export` → `Auth.export_backup` | 使用独立密码导出并核对结果非空 |
| `restore` | `/backup/restore`、`/backup/local-restore`、`--restore-fresh` → `Auth.restore_backup/restore_local/import_fresh` | 基准只调 `restore_backup`，另两条路径需核实代表性 |
| `key-rotation` | `/keys/rotate` → `Auth.rotate_keys` | 密钥轮换和修订号核对 |
| `backup` | `/backup/local` → `Auth.local_backup` | 校验本地备份修订号 |
| `key-cleanup` | `/keys/cleanup` → `Auth.collect_objects` | 准备已退役对象，验证有实际回收 |
| `xray-test` | 配置、端口及入站预览/应用 → `preview_mapping`、`XrayTransaction.configure`；另有启动 `readiness` 和事务 `recover` | 基准在当前 scope 内执行 `XraySelfTest`；在线自检由独立限额任务执行，事务还涉及配置与服务处理 |
| `qr` | `/node/qr` → `PanelBackend.qr` | 选可分享 URI 最长的节点，校验 SVG |
| `diagnostics` | `/detail` 的 `serverdiag` → `PanelBackend.detail` | 检查 DNS、TCP、HTTPS、出口地址；不含 `status`、浏览器检测或已移除的 `visitor` |
| `module-metadata` | `/module/install` 准备 → `ModuleInstaller.prepare` | 基准联网查两种官方发行信息；受限 HTTP 安装读取单项暂存清单，负载需重新对照 |
| `install-panel` | `/module/install` 确认 → `ModuleInstaller.execute` | 详细视图文件的固定版本分支，不是整套面板部署 |
| `install-xray` | 同上，WS、XHTTP、REALITY 映射为 `xray` | 受管目录发布 Xray 程序 |
| `install-cloudflared` | 同上，`cloudflared` | 受管目录发布 Cloudflared 程序 |

### 测量证据

1. `capture_environment()` 复用阶段 B 探针，读取目标服务的静态指纹和各级限制。`compare_environments()` 允许 scope 与服务的叶子名称不同，核对挂载、祖先、控制器与 `memory.max`、`memory.high`、`memory.swap.max`。缺少可读证据时不能判等价。
2. `RealScopeMeter` 通过固定 `/usr/bin/systemd-run --scope` 创建唯一单元。`_scope-control` 在 scope 内准备对象，重置 `memory.peak`，读取 `pre_current`，执行业务，通过同一描述符读取 `final_peak`，检查起止状态并清理。明确不支持重置时记录 `unsupported`，新 scope 的生命周期峰值可能包含准备成本；重置失败则作废。
3. 控制端收到 `RESULT` 后，结合 `/proc/<pid>/cgroup`、成员、内核峰值和环境核对成功样本，再发 `ACK` 并等待退出。异常时按本次 unit 取消并复查。`MeasurementSession` 排除重复 unit，`summarize_operation()` 保留真实高峰，Tukey 标记只作诊断。
4. 本机原始结果有 PID 与起止环境；Profile 的 `readings` 只保留 `op/unit/status/reset/pre_current/final_peak/increment/boundary/cleanup_issue`。正式验收需另存完整现场及停止证据。外部操作在 `operations[op].document` 保留导入原文；SHA-256 只能校验完整性。

### 预算复算

所有容量均以字节计。`idle` 是独立空闲基线，不进入 17 个预算键。`available_sampler()` 在空闲和 14 项本机操作每次测量前后分别观测一次，取主机余量、有限额的服务及祖先余量、`RAM_LIMIT` 的最小值。此处应用上限只作封顶，不能再减当前用量。恰好每项 5 次时共有 75 个本机窗口、150 个余量读数，另有 15 个外部安装样本。

```text
increment           = final_peak - pre_current      # 负差值拒绝，不能按零计
comp_ratio          = 各操作 (max - min) / median 的最大值
comp_margin         = 空闲增量的最大值 - 最小值
drawdown            = available 序列相邻两次的最大下降量，至少为 0
reserve             = comp_reserve_margin = drawdown + comp_margin
budget[op]          = max(1, ceil(max(该项有效增量) × (1 + comp_ratio)) + comp_margin)
safety_discount     = (median(available) - min(available)) / median(available)
available_floor     = floor(min(available) × (1 - safety_discount))
可行条件            = reserve + budget[login] + max(其他 16 项预算) ≤ available_floor
```

`road.md` 的 C2 写作 `max(final_peak - pre_current, 0)`。当前 `compute_increment()` 采用 `plan.md` P0-4 的严格要求：先拒绝峰值倒退，再对有效读数相减。只有两个读数相等时，增量才是 0。

`comp_ratio()` 对全零序列返回 0；中位数为 0 且有波动时返回超限值。`comp_ratio > 1.0`、`safety_discount > 0.5`、有效样本不足、等价性不明或最坏组合不可行，都不能生成可安装的完整预算。`reserve` 与每项预算必须大于 0 且小于应用上限。

### 文件和事务

`compose_profile()` 合并本机与外部证据。`validate_profile()` 限定 schema v1、`resource-benchmark-v1`、`resource-probe-v1` 和精确的顶层字段集合；完整文档通过 `_verify_measurements()` 检查环境、指纹、读数、统计常量与预算复算。`complete` 是内容状态；候选文件即使完整，也需安装才能成为正式文件。

`ProfileWriter` 锁定父目录，先写 `.pending`（日志摘要）和 `.uncertain`（预写日志），各自文件同步并原子改名，父目录同步后回读；再按需替换 `.bak`，最后替换正式文件。两次替换分别原子执行。每步核对事务与文件摘要对，正式文件回读及清除标记持久化后才报告 `COMMITTED`。不能确认时进入 `COMMIT_UNCERTAIN`。详见[恢复判读](DEPLOYMENT.md#预算写入恢复)。
