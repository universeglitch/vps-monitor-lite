# VPS Monitor Lite · 测试与验收报告

[当前交接](HANDOFF.md) · [开发路线](ROADMAP.md) · [架构与操作映射](ARCHITECTURE.md#操作映射) · [部署与回退](DEPLOYMENT.md) · [变更记录](CHANGELOG.md)

**2027-01-02 结论：模块复查版本本地普通模式和 `-O` 各 415 项通过，浏览器冒烟通过；本机真实 scope 预检阻塞。阶段 C 尚不能签收，产品尚未通过生产验收。** 测试子机已完成[更新前只读复核](#测试子机只读复核)和[新版发布验收](#模块复查版发布验收)。

| 范围 | 结果 | 能证明什么 |
| --- | --- | --- |
| Python 与浏览器 | PASS | 当前工作区隔离回归、模拟桌面和手机交互 |
| 本机真实测量 | BLOCKED | 系统不具备启动受控 scope 的前提；无本机峰值结果 |
| 历史 Debian 13 LXC | 部分实测 | 一次临时参照服务的空闲测量、分批试用校准和测试子机部署检查 |
| 正式 17 项、生产加载、目标负载与断电恢复 | 未验收 | 现有材料不足以判定 C 退出或 D–F 完成 |

## 工作区核对

以下为本次同步到 `main` **之前**的测试现场，`HEAD`、工作区差异及未跟踪状态均指测试当时。模块制品夹具、手动检查脚本和原始 JSON 随本次同步纳入版本管理。当前工作区布局见[开发交接](HANDOFF.md#当前基线)。

- 工作区 `/workspace/vps-monitor-lite-stage-c`，`main`，HEAD `fa4ac578451c26a7c08b6e70213c975f304f03a6`。原工作区 `/workspace/vps-monitor-lite` 为 detached `c1a8c7d`。本地历史包含阶段 B `7d2857f`、原审计 `e862ba8`、复修 `34af01e` 与 `f1cf37a`。
- 运行代码为 **HEAD 加工作区修改**。本次产品任务开始时 `git diff --stat HEAD -- '*.py'` 为 8 个已跟踪文件，+1094 / −329；完成后为 9 个，+1489 / −356。新增差异涉及 `active.py`、`function.py`、`main.py`、`panel.py` 及三个面板、Web 和浏览器测试。此前两个基准相关文件的差异保留。另有未跟踪的 [模块制品夹具](tests/module_store_fixture.py)、[手动 scope 脚本](tests/scope_smoke.py)及[历史实测 JSON](scope-smoke-20261230-lxc.json)。仅检出 HEAD 无法复现这组测试。
- 本地模块复查版 `main.panel_md5()` 为 `5cbd1621cf001b7a765bbb74aeb7f061`，与[最近部署记录](DEPLOYMENT.md#核对版本)一致。应用 MD5 不包含探针、基准、测试及配置。
- **冻结差异分两段看。** `e862ba8..f1cf37a` 的阶段 C 冻结清单无差异；`fa4ac57` 随后更新了业务代码。当前工作区相对 HEAD 的阶段 C 冻结清单中有产品改动：`function.py`（+393/−60）、`main.py`（+375/−74）、`panel.py`（+118/−194）。
- 阶段 B 两文件相对 `7d2857f` 无差异。`auth.py`、安装/更新脚本、服务模板和 CI 相对 HEAD 无差异；三个冻结制品的 Git Blob ID 与[工作流](.github/workflows/v1-tests.yml)一致。`git diff --check HEAD`、`git diff --check --cached` 退出 0。未见 Git 冲突或进行中的合并、变基；未检查远端运行目录的事务状态。

## 本轮本地验证

Alpine Linux 3.24.4，x86_64，Python 3.14.11。工作目录为项目根目录，使用已有临时依赖 `argon2-cffi==23.1.0`、`cryptography==44.0.3`、`qrcode==8.0`。其他开发机按 [README](README.md#本地开发) 创建虚拟环境即可，临时路径不是项目依赖。

```sh
PYTHONPYCACHEPREFIX=/tmp/opencode/vps-doc-check python3 -m py_compile active.py function.py main.py panel.py tests/browser/dual_panel_smoke.py tests/test_panels_v1.py tests/test_web_v1.py
PYTHONPATH=/tmp/opencode/stage-c-deps python3 -B -m unittest discover -s tests
PYTHONPATH=/tmp/opencode/stage-c-deps python3 -B -O -m unittest discover -s tests
```

编译通过，退出 0。两种模式运行同一套用例。前一版 `11105d46…` 普通与 `-O` 各 410 项通过（149.708 s、152.961 s），下表为模块复查版结果。

| 模式 | 总数 | PASS | FAIL | ERROR | SKIP | 退出码 | 耗时 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 普通 | 415 | 415 | 0 | 0 | 0 | 0 | 150.117 s |
| `-O` | 415 | 415 | 0 | 0 | 0 | 0 | 148.445 s |

按 `unittest.defaultTestLoader.discover('tests')` 收集计数。每个模块的结果均包含在上表中。

| 模块 | 每种模式通过 | 主要验证范围 |
| --- | ---: | --- |
| [test_resource_probe.py](tests/test_resource_probe.py) | 83 | 阶段 B 探针、合成 `/proc` 和 cgroup 树、异常输入 |
| [test_resource_benchmark.py](tests/test_resource_benchmark.py) | 220 | 阶段 C 统计、scope 协议、业务、外部记录、Profile、写入与恢复 |
| [test_auth_v1.py](tests/test_auth_v1.py) | 37 | 认证、密钥轮换、加密备份和空库恢复 |
| [test_panels_v1.py](tests/test_panels_v1.py) | 40 | 节点、默认偏好、诊断、制品发布、服务状态、操作条件和确认令牌 |
| [test_web_v1.py](tests/test_web_v1.py) | 13 | 回环 HTTP、会话、双面板、模块只读复查、安装确认、拒绝已移除的访客操作 |
| [test_control_v1.py](tests/test_control_v1.py) | 11 | 内存压力、预算、服务与测活 |
| [test_xray_v1.py](tests/test_xray_v1.py) | 7 | 合成配置下的事务、回退和未归属入站保护 |
| [test_runner_v1.py](tests/test_runner_v1.py) | 4 | 限额任务、超时与清理 |

`test_*v1.py` 仅覆盖其中 112 项。`CapabilityTrustTests` 有调用实际发行元数据和服务端诊断的用例，复跑依赖网络、DNS 和 `getent`。业务调用通过不等于在真实 scope 内完成测量。历史 `f1cf37a` 的普通与 `-O` 各 392 项是当时基线，详见[原始交接记录](docs/archive/HANDOFF-2027-01-02.md#阶段-b-全量-discover已完成)。

### 浏览器冒烟

[dual_panel_smoke.py](tests/browser/dual_panel_smoke.py) 在 Chromium 无头浏览器通过，退出 0。常规命令 `python3 -B tests/browser/dual_panel_smoke.py`；本机使用[归档中的 Alpine 环境变量](docs/archive/HANDOFF-2027-01-02.md#2026-12-31三个视图统一错误弹窗本地完成)指定临时 Playwright、Node、Chromium 与字体路径。

- 375×667 触屏模拟与 1280×800 桌面：临时认证库和真实回环 HTTP，验证登录、主题、显隐、回车、重复提交、错误弹窗、断网与 503 反馈。
- 桌面另覆盖暂存程序取消与确认、双向切换、默认值持久化、按需生成与隐藏二维码、退出后 401。脚本未发现页面 JS 异常。
- 使用模拟服务、测试 gate、合成程序与节点，拦截外站请求并替换服务端诊断。未运行代理、未连接测试子机，不证明当前公网登录后交互或真实手机体验。

### 模块只读复查

2027-01-02 本地通过，见[验收要求](ROADMAP.md#模块状态验收表)。修改前用临时程序和模拟 `systemctl show` 复现：`not-found`、`masked` 和空 `LoadState` 都被显示为「缺少 systemd 服务单元」。

| 场景 | 结果与证据 |
| --- | --- |
| 单元缺失、屏蔽、权限不足、状态过渡与失败 | `InstallerTests` 分别断言未找到、已屏蔽、未知、禁用及日志提示。服务运行不推断入站已配置，未启用后端、配置损坏和文件缺失分别说明。 |
| 预算、制品及操作条件 | 缺共享程序包时三个入口都提示缺项，另一种程序仍可检查。未归属、缺自检预算、已有入站但服务停止、无法验证 Cloudflared 启动均不发起对应切换。 |
| HTTP 只读 | `test_module_recheck_is_read_only_and_recovers_in_same_session`：未授权 403，已登录同一会话连续三次读取；两单元共 6 次 `show`，无写库、安装准备、令牌或启停。 |
| 浏览器 | 移动模拟和桌面验证视图同步。桌面注入断网，旧控件停用，错误弹窗关闭后可复查；恢复时只观察到一次 `/modules`，未重新登录。复查不重复安装共享程序。 |

浏览器脚本初次调整时有缩进错误，修正后运行曾触及 125 秒外层时限；放宽执行器时限后完整脚本通过，保留原断言等待。子机账号查询能力另行实测；真实代理启停和混合操作的部分提交恢复尚未验收。

### 候选文件负例

本轮用临时空目录作为测试根与输出目录，通过子进程逐步执行以下等价命令。`$demo` 代表独立临时目录，不是实际部署目录。

```sh
demo=$(mktemp -d)
python3 -B resource_benchmark.py benchmark --root "$demo" --profile "$demo/resource-profile.json"
python3 -B resource_benchmark.py verify --profile "$demo/resource-profile.candidate.json"
python3 -B resource_benchmark.py install --candidate "$demo/resource-profile.candidate.json" --profile "$demo/resource-profile.json" --yes --force
```

| 操作 | 退出码 | 实际结果 |
| --- | ---: | --- |
| `benchmark` | 2 | `candidate_written=true`，`status=incomplete` |
| `verify` | 0 | 文档格式和指纹有效，仍为 `incomplete` |
| `install --yes --force` | 2 | `ABORTED`，原因 `incomplete is never a valid formal profile or backup`，确认正式路径不存在 |

### 真实 scope 预检

```sh
PYTHONPATH=/tmp/opencode/stage-c-deps python3 -B tests/scope_smoke.py
```

**本机 BLOCKED，退出 2。** `environment.valid=false`，目标 `/system.slice/node-panel.service` 映射目录不存在；无 systemd 系统管理器，`/usr/bin/systemd-run` 和 `/usr/bin/systemctl` 不可执行；`SwapTotal=2147479552`。`measurement=null`、`shutdown_checks=[]`。未启动 scope；本机 `PATH` 也未找到 Xray。这不是 `unittest` 跳过项。

在已获准且条件满足的隔离机，按真实 `ControlGroup` 和 slice 指定 `--service-cgroup`、`--slice`。脚本会执行一次真实 `idle`，不写 Profile。退出码 0 表示本次成功、2 阻塞、1 测量错误。复核 JSON 中的 unit、PID、起止环境、峰值、清理状态及同一 unit 的 `shutdown_checks`。

## 阶段 C 核对表

依据 [plan.md](plan.md) 的审计问题，对照 [resource_benchmark.py](resource_benchmark.py) 与 [test_resource_benchmark.py](tests/test_resource_benchmark.py)。下表测试类均在本轮两种模式中通过；最右列标明尚不能据此推断的结论。

| 原问题与编号 | 当前处理 | 主要测试类 | 验收边界 |
| --- | --- | --- | --- |
| P0-1 / C1 客户端退出不等于 scope 消失 | 唯一 unit、限时 RESULT/ACK、按 unit 停止和复查 | `ScopeTimeoutTests`、`ScopeLifecycleTests` | 模拟 systemd、真实管道；实机超时、中断和残留检查待补 |
| P0-4 / C2 峰值归属与负差值 | 同描述符读取重置窗口；对照生命周期峰值、PID、边界，拒绝倒退和重置失败 | `IncrementTests`、`PeakReadTests`、`MeasurementBoundaryTests` | 有一次历史真实空闲证据；未覆盖正式全量负载 |
| C3 环境等价性 | 比对挂载、祖先、控制器、限制及事件；无法确认不放行 | `EnvelopeTests`、`ControllerChainTests`、`ScopePropertyTests`、`LocalEvidenceTests` | 合成树验证异常；每次实测须重采服务环境 |
| P0-3 / C4 空负载或自报成功 | 固定业务绑定，核对 SVG、发行摘要和服务端诊断；禁止能力输入指定命令 | `FixtureTests`、`CapabilityTrustTests` | 当前诊断已变更；基准元数据查询与受限清单路径不同，完整 Xray 自检仍缺实机证据 |
| P0-2 / C5 准备失败后清理失效 | 临时库登记、关闭、仅删自有目录、保留原异常和清理异常 | `FixtureCleanupTests` | 临时目录与注入异常；临时密钥文件单独删除失败仍需专项核对 |
| P0-5 / C6 样本不足或低估峰值 | 去重与有效性检查后每项至少 5 个；保留真实高峰 | `StatisticsTests`、`FormalSampleCountTests`、`LocalEvidenceTests` | 正式 17 项及空闲数据未齐 |
| P0-6 / C7 重复扣减与预算不可复算 | 每窗口两次余量观测；复算补偿、保留量、下界和并发约束 | `AvailableSamplingTests`、`FeasibilityGateTests`、`OrchestrationTests` | 历史试用算法与正式增量算法不同 |
| C8 外部数据不可追溯 | 核对 schema、操作者、制品、指纹、逐次读数与文档摘要，保留 `document` | `ExternalDocumentTests`、`ExternalLocalEnvelopeTests` | 用合成文档测试；缺三份满足正式来源要求的证据。`_read_document()` 限长读取，不等同于 `ProfileWriter._read_file()` 的文件身份检查 |
| C9 完整性及派生值 | 严格字段集合、环境与 Profile 指纹、原始证据、预算复算、候选路径隔离 | `ProfileValidationTests`、`FingerprintIntegrityTests`、`CandidatePathTests`、`OptimizedModeSafetyTests` | 临时目录负例已复现；缺目标服务正式安装与上线材料 |
| C10 不确定写入与跨进程恢复 | 先写保护标记和预写日志，核对文件对，独立进程执行 `recheck` | `ProfileWriterTests`、`CommitRecoveryTests`、`ProtectedFileSafetyTests` | 见下表；未验证物理断电与恢复中再次中断 |

### 写入与恢复故障矩阵

故障测试在临时目录使用真实文件和受控异常；安装时模拟服务环境。涉及 `os.write`、`fsync`、`os.replace` 等失败情形的是故障注入，不是实际存储设备掉电。

| 注入点 | 已覆盖的判定 |
| --- | --- |
| 保护标记写入、文件同步失败；日志创建、写入、文件同步、替换、父目录同步失败 | 在正式文件变更前停止；残留保护标记阻止再次写入 |
| 正式文件写入、文件同步或替换失败 | 能核对旧文件对并持久清除日志时才中止；替换后目录同步或清除失败保留不确定状态 |
| 日志损坏、不可读、只余保护标记；正式文件或 `.bak` 单独/同时不可信 | 不解除阻塞；不能以 `--force`、无效文件或孤立备份绕过 |
| 替换前文件被外部修改、`recheck` 同步期间备份变化 | 核对命中测试时点的身份和摘要，不误清日志；不是任意并发写入的证明 |
| 进程中断、换进程重试和重复恢复 | `test_interrupted_install_and_recovery_in_independent_processes` 使用独立解释器和 `os._exit(17)`，结果如下 |

写入进程中断后，新进程 `install --force --yes` 在四个时点均返回 `COMMIT_UNCERTAIN`（退出 2），再由独立 CLI 执行 `recheck`：

| 中断时点 | 正式文件 / 备份 | `recheck` 实际判定 |
| --- | --- | --- |
| 仅保护标记已替换 | 旧正式 / 旧备份 | `missing journal`，`released=false`，仍阻塞，退出 2 |
| 日志已持久化 | 旧正式 / 旧备份 | `ABORTED`，退出 0 |
| 备份已替换 | 旧正式 / 旧正式 | `ABORTED`，退出 0 |
| 正式文件已替换 | 新正式 / 旧正式 | `COMMITTED`，退出 0 |

后三种再次 `recheck` 均为 `released=false`、`uncertain=false`，核对文件字节与标记清理。`recheck` 不重新采集实时环境；部署时仍需确认环境，见[预算写入恢复](DEPLOYMENT.md#预算写入恢复)。

## 测试子机只读复核

2027-01-02，使用本次授权的 SSH 身份及原主机指纹核对 NAT 测试子机。以下为更新前基线，未使用面板账号密码登录，未替换文件或重启服务。

- 面板和 Nginx 均在运行。面板 PID 223047，`NRestarts=0`，`MemoryCurrent=25837568` 字节，`memory.events` 各项为 0。磁盘可用约 671 MiB。
- 磁盘应用 MD5 `11105d467627b525432189ed13dee794`，七个代码文件及试用配置 SHA-256 与上次核对值相符。回环 HTTP 8787 和子机实际网卡上的 Nginx HTTPS 8443 均为 `GET /` 200、未登录 `/session` 401，首页摘要与部署记录一致。8443 不监听回环；按 Nginx 配置中的自签证书及主机名核验 TLS 1.3，未测试外部 NAT 链路。
- 两个受管程序均存在（0700）。管理员执行 `systemctl show` 得到 `xray.service` 与 `cloudflared.service` 均为 `not-found / inactive / dead`；以 `node-panel` 账号执行相同查询均退出 1，提示系统总线连接失败，`/run/dbus/system_bus_socket` 不存在。面板只能据自身权限显示「状态未知」。
- 默认 Xray 配置文件不存在；面板未指定其他 Xray 配置路径、`--single-writer`、`--cloud-config` 或隔离任务参数。发布面板新版不会创建代理单元、补配置或恢复系统总线。

## 模块复查版发布验收

2027-01-02 UTC，NAT 测试子机，Debian 13 LXC、Python 3.13.5。用户授权更新及重启管理面板。版本、文件 SHA-256 和回退点见[部署记录](DEPLOYMENT.md#核对版本)。

| 检查 | 结果 |
| --- | --- |
| 暂存预检 | 初次以面板账号渲染时与候选版本不符，流程在正式替换或重启前停止。调整暂存目录可读性并检查五个模块实际导入路径后，版本与首页 SHA-256 均匹配。 |
| 03:42:28 发布 | 四个旧文件备份并回读，四个候选文件逐一原子替换。`systemctl restart node-panel.service` 执行一次，约 0.41 秒后两路健康检查通过。 |
| 03:42:52 独立重连 | 七个应用与测量文件、四个备份、配置摘要和两个程序元数据均匹配；未残留发布暂存目录。面板与 Nginx active，PID 224509，`NRestarts=0`，`MemoryCurrent=25178112` 字节，`memory.events` 各项为 0。 |
| HTTP / HTTPS | 回环 8787 与子机 Nginx 8443（TLS 1.3，证书与主机名校验）均为 `GET /` 200、未登录 `GET /session` 401，无 Basic 挑战。入口 HTML 与本地新版摘要一致，包含复查及两视图同步脚本。 |
| 服务观察 | 以 `node-panel` 账号调用新版 `Active.snapshot()`，Xray、Cloudflared 均为 `unknown`。未调整 D-Bus、代理单元和配置。 |

上述为子机上的部署和入口健康检查，未使用面板登录凭据。仍需从外部入口刷新登录，查看两个视图的「模块管理 → 重新检查」。

## 历史实机测量

### 2026-12-30 · Debian 13 LXC 单次空闲 scope

[原始 JSON](scope-smoke-20261230-lxc.json) SHA-256：`7dc44d231fce83f39cf0e5529d66fd1bb0f87a9a67d9529c073c427e265a668e`。本轮离线复算摘要、`_valid_local_result()`、起止 `compare_environments()` 和增量，均与记录相符。历史执行退出 0，参照对象是临时 `sleep` 服务。

| 项目 | 证据 |
| --- | --- |
| 机器 | 1 vCPU、256 MiB、Swap 0、systemd 257、cgroup v2、Python 3.13.5；参照服务内核 `memory.max=199999488` |
| 身份 | `vps-bench-a682af56e930e9dc9f31f2238c1b74a2.scope`，PID 182753，`idle` |
| 窗口 | `reset=applied`，19,173,376 − 19,165,184 = **8,192 字节**；另开描述符的生命周期峰值为 19,177,472 字节 |
| 起止与退出 | 起止均 `EQUIVALENT`，压力及 OOM 事件为 0，`cleanup_issue=null`；同一 unit 最后为 `not-found / inactive / dead`、空 `ControlGroup` |

### 2026-12-30 至 12-31 · 测试子机试用校准

以下来自[历史交接快照](docs/archive/HANDOFF-2027-01-02.md)。校准原件仅记录在子机 `/root/node-panel-bootstrap/` 下，本轮未读取远端文件。以下数字为历史观测，不能直接抄入正式预算。

| 业务 | 历史样本与结果 | 证据文件及限制 |
| --- | --- | --- |
| 认证 10 项 | 空闲及各项各 5 次，共 55 个 scope、110 次余量观测；增量 `comp_ratio=5.0`，超过上限 1.0 | `auth-measurements.json`。试用预算改按整进程 `final_peak` 计算，不满足正式增量口径 |
| `diagnostics` | 早期 5 次因 TCP 超时失败；修正地址族回退后空闲与诊断各 5 次，10 个等价 scope | `diagnostics-0uot0i6i.json`。当时包含现已移除的访客路径，当前版本需重测 |
| `module-metadata` | 空闲与业务各 5 次，10 个等价 scope、20 次余量观测 | `module-meta-cvxn2qdl.json`。测量两种官方发行查询，不代表暂存清单读取 |
| 两项安装 | `install-xray` 与 `install-cloudflared` 各 5 次，最大增量均为 4,526,080 字节 | `trial-offline-install-xray-ozf0oe1o.json`、`trial-offline-install-cloudflared-j3sp9c37.json`。获准的同机临时离线校准，`trial_only=true`，不是独立外部来源 |

### 部署与交互验收

- 2026-12-30 首次部署曾遇登录压力 503，重试成功。12-31 在当时版本复现安装准备缺预算 503 和诊断内存压力 503；两者原因不同。后续受限安装补齐试用预算，用户反馈两种程序安装成功。不能从单次成功推断长期无压力拒绝。
- 2027-01-02 最近版本的历史回环及子机 Nginx HTTPS 检查：`GET /` 200、未登录 `GET /session` 401、`NRestarts=0`，检查时内存事件全 0。详细摘要、备份和版本见[部署记录](DEPLOYMENT.md#最近一次部署)。本版公网登录后交互待复核。
- 更早的[双面板隔离证据](tests/DUAL_PANEL_EVIDENCE.md)、[V1 Box 记录](tests/V1_BOX_EVIDENCE.md)及[旧版安装验证](README.md#历史验收记录)仅对应各自版本和环境。

## 未决项与验收判定

按 [plan.md](plan.md) 的裁决口径，当前按 **第 3 类：部分修复，仍有 P0 待关闭** 跟踪。现有隔离回归通过，但以下问题不能只凭测试总数关闭：

1. **C4/C5 业务与清理：** 核实受限安装、不同恢复入口与基准的负载差异，补临时密钥清理故障证据；按当前诊断路径重测。
2. **C8–C10 正式证据与恢复：** 复核外部文档文件身份与来源、补齐正式安装测量；明确恢复时实时环境变化的处理，验证恢复中再次中断和重启持久性。
3. **真实运行：** 在授权隔离机和目标 VPS 分别记录真实 scope、Xray 自检与回滚、Cloudflared 共存、登录并发、压力/OOM、安装更新开销、断电恢复及持续运行结果。当前没有可供签收的完整 17 项 Profile。
4. **后续阶段：** C 通过独立复核后按 [D–F 计划](ROADMAP.md#resource-profile-v1)完成生产加载、端到端与 CI。此次本地结果不代表远端 CI 或正式发布。

后续追加记录时注明日期、代码基线和工作区差异、机器与限制、操作名、命令、输入摘要、真实或模拟依赖、原始输出位置、退出码、通过/失败/跳过/阻塞、恢复结果及下一步。保留脱敏证据，不在报告中粘贴认证数据或节点链接。
