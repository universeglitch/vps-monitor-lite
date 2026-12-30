# Stage C 修复交接记录

## 工作区与权限状态

- 工作区：`/workspace/vps-monitor-lite-stage-c`
- 分支：`main`；GitHub：`universeglitch/vps-monitor-lite`。本次回归与提交基线为 `4880b66357f51236d4ff91f9a05aff16b46bbf6f`，由 `34af01e` 快进到远端已有的 `4880b66`（仅 `LICENSE` → `LI`）。
- 之前的 Stage C 修改已按用户要求提交并推送；原远程 main 已备份到 `bak1230`（`6d3d01b`）。清理 Trae 分支后，原工作区 `/workspace/vps-monitor-lite` 停留在 `c1a8c7d`（detached HEAD）。
- 本轮完成阶段 B 全量回归。用户本次授权在回归后将下列三个文件一并提交并推送至 GitHub `main`。下次以 `git log -1 --oneline` 和 `git ls-remote origin refs/heads/main` 核对最新状态。
- `README.md` 是既有的本地修改，保留在工作区，不纳入本次提交。原先 `D LICENSE` 已与远端变更一致，`LI` 来自远端基线。
- 工作节奏：每会话完成一个可独立验证的子任务即停。调用、助手轮数或上下文任一达到上限的 75% 时，先完成当前验证，更新本文件并提醒用户新开会话。

## Stage C 提交范围（相对 `4880b66`）

- `resource_benchmark.py`
- `tests/test_resource_benchmark.py`
- 本交接文件 `HANDOFF.md`

冻结文件检查结果：`resource_probe.py`、`tests/test_resource_probe.py`、安装/更新脚本、systemd service、认证及业务主文件、CI 文件均没有本轮 diff。

## 已完成的代码修复

### 测量与统计

- `compute_increment()` 对 `final_peak < pre_current` 改为拒绝，不再把异常/重置计数器压成零。
- `run_scope_operation()` 保留同一 scope 的 pre-current、内核 `memory.peak`、reset 状态、unit、boundary 和最终 envelope 证据。
- 读取并比较 cgroup `memory.events`，压力/OOM/层级变化时样本无效。
- memory.peak reset 失败不再静默当作成功；仅明确不支持的情况保留 `unsupported` 状态。
- `summarize_operation()` 和外部测量不再用 Tukey 删除真实高峰；原始样本全部进入保守预算，离群信息只作诊断，避免重复过滤和低估预算。
- `MeasurementSession` 对 fixture 构造失败、缺少依赖和坏 scope 证据按 BLOCKED/ERROR 记录，不中断整轮而误造有效样本。
- `available_sampler()` 改为使用真实 `MemAvailable` 与实际 cgroup `memory.max - memory.current` 余量；`RAM_LIMIT` 只作为应用层 cap，不再以 `RAM_LIMIT - current` 重复扣除。

### scope 生命周期

- scope 控制端 ACK 等待改为有超时且识别 EOF，客户端异常退出不会无限遗留后台任务。
- `RealScopeMeter` 在正式结果后通过 `systemctl show` 确认唯一 scope 已停止；失败路径会 stop 并再次确认。
- 保留正式路径固定 `/usr/bin/systemd-run --scope` 的限制、唯一 unit、PID/cgroup membership、environment 和内核 peak 交叉校验。

### 业务绑定与 Fixture

- 缺少 `argon2` 等业务依赖时返回 BLOCKED，而不是把依赖缺失伪装成业务 ERROR/成功。
- capability 检查先于业务模块导入；操作员 capability 仍只能启用固定业务入口，不能注入 argv/命令/JSON。
- AuthFixture 继续由自身登记、关闭 Auth、删除临时 vault，并保留 prepare 与 cleanup 的双重异常信息。

### ProfileWriter / WAL

- journal 和 guard 改为私有临时文件写入、文件 fsync、原子 rename、父目录 fsync、descriptor 级回读验证。
- journal/guard 临时文件本身也会触发恢复阻塞；journal replace、fsync、回读及 guard 不完整状态均 fail-closed。
- journal 持久化后才允许 formal/backup 替换；`--force` 仍不能跳过恢复闸门。
- candidate 冲突检查覆盖正式文件、backup、journal、guard 及其临时文件。
- journal 已存在或部分持久化时返回 `COMMIT_UNCERTAIN`，不允许继续写入。

### 故障注入与跨进程恢复（已完成）

- 修正故障注入目标：原先部分用例实际命中 guard、journal 回读或首次 rename。现在分别覆盖 guard 与 journal 的写入/文件 fsync、journal 临时文件创建及替换、formal 写入/文件 fsync/替换/目录 fsync，并核对文件内容与残留标记。
- 新用例复现了外部变更被覆盖、替换失败误清 WAL 和 recheck 同步期间误解除阻塞。`ProfileWriter` 现在在临时文件完成 fsync 后、每次替换前，以及清除 WAL 前复核日志和该阶段应有的 formal/backup 摘要；不匹配保留阻塞，只有日志持久清除后才报告恢复 `outcome`。
- 在测试临时目录内，独立写入进程使用合成服务环境调用真实 `install()`，以 `os._exit(17)` 在四个时点中断。分别用新解释器执行 CLI `install --force --yes`（均返回 `COMMIT_UNCERTAIN`）及 `recheck`。仅 guard 已替换时维持阻塞；WAL 已持久化、backup 已替换时均判 `ABORTED`；formal 已替换时判 `COMMITTED`。可解除的三种状态均验证重复恢复幂等、文件字节与标记清理。

### 测量证据（已完成）

- `AvailableSamplingTests` 验证逐次读取主机及祖先余量、无限制层级下的应用 cap，以及余量耗尽、读数损坏和限制变化时拒绝采样。完整模拟会话中缺一个 available 边界即为 `incomplete`。
- 复现并修正 reset 短写误当 `unsupported`、只读回退后尝试写入和 reset 失败后仍执行业务。失败时先阻塞并清理 fixture；增量使用同一 descriptor 的 `pread`，另行打开读出的生命周期峰值用于一致性检查。测试将窗口峰值设为 1,004,096、生命周期峰值设为 1,200,000，确认从 1,000,000 的基线得到 4,096 字节增量。
- `RealScopeMeter`、`MeasurementSession` 和本地汇总在精简记录前检查起止 scope、事件、峰值、unit、PID 与边界证据。ACK 前独立核对内核读数；缺结束证据、压力/OOM 变化、重复 unit（含 idle 与业务间复用）等不能计入有效样本。补充重算 profile 指纹后仍拒绝矛盾原始读数的测试。
- 真实管道复现了只到达 `AC` 而写端未关闭时的 ACK 卡死。RESULT/ACK 现按同一条消息的总时限分段读取；模拟 systemd 检查正常释放、状态不明或矛盾、停止超时后的再次确认及异常路径只停止该次 unit。

## 已执行验证

- `python -m py_compile resource_benchmark.py tests/test_resource_benchmark.py`：通过。
- `git diff --check`：通过。
- 缺依赖时的初始目标测试：`178` 项，因当前环境没有 `argon2` 出现业务集成错误；代码随后已改为 BLOCKED fail-closed。
- 在 `/tmp/opencode/stage-c-deps` 安装了测试依赖（不写入仓库）：`argon2-cffi==23.1.0`、`cryptography==44.0.3`、`qrcode==8.0`。
- `PYTHONPATH=/tmp/opencode/stage-c-deps python -m unittest tests.test_resource_benchmark.StatisticsTests tests.test_resource_benchmark.OrchestrationTests tests.test_resource_benchmark.CommitRecoveryTests -v`：33 项通过。
- 最近单独执行的业务异常用例：3 项通过。
- 完整普通模式 `PYTHONPATH=/tmp/opencode/stage-c-deps python -m unittest tests.test_resource_benchmark -v`：194 项通过（15.693 秒）。
- 完整优化模式 `PYTHONPATH=/tmp/opencode/stage-c-deps python -O -m unittest tests.test_resource_benchmark -v`：194 项通过（15.732 秒）。
- 上述 194 项为 `34af01e` 基线。故障注入修复后 `CommitRecoveryTests` 共 34 项，已包含在下列完整模块回归中；子进程随父进程使用相同优化级别：
  - `PYTHONPATH=/tmp/opencode/stage-c-deps python -m unittest tests.test_resource_benchmark`：200 项通过（30.239 秒）。
  - `PYTHONPATH=/tmp/opencode/stage-c-deps python -O -m unittest tests.test_resource_benchmark`：200 项通过（29.642 秒）。
- 测量证据修复后，完整模块回归及检查：
  - `PYTHONPATH=/tmp/opencode/stage-c-deps python -m unittest tests.test_resource_benchmark`：220 项通过（37.704 秒）。
  - `PYTHONPATH=/tmp/opencode/stage-c-deps python -O -m unittest tests.test_resource_benchmark`：220 项通过（35.849 秒）。
  - `python -m py_compile resource_benchmark.py tests/test_resource_benchmark.py`、`git diff --check` 通过；冻结文件相对 HEAD 无差异。
  - 测量验证使用临时 `/proc`、cgroup 文件树、模拟的 reset/内核读数与 systemd 进程返回值，以及真实本地管道。未启动真实 scope、未写宿主机 cgroup。

### 本轮：阶段 B 全量 discover（已完成）

- Python 3.14.11，使用上述临时目录中的依赖。以下两次运行均无失败、错误或跳过：
  - `PYTHONPATH=/tmp/opencode/stage-c-deps python -m unittest discover -s tests -v`：392 项通过（78.332 秒）。
  - `PYTHONPATH=/tmp/opencode/stage-c-deps python -O -m unittest discover -s tests -v`：392 项通过（75.139 秒）。
- 每次覆盖 8 个模块：`resource_benchmark` 220、`resource_probe` 83、`auth_v1` 37、`panels_v1` 24、`web_v1` 10、`control_v1` 7、`xray_v1` 7、`runner_v1` 4。未出现新的状态机回归。
- 实机验收 BLOCKED（不属于上述测试的跳过项）：`/usr/bin/systemd-run` 和 `/usr/bin/systemctl` 均不可执行；`capture_environment(service_path=DEFAULT_SERVICE)` 返回 `valid=False`，服务 cgroup 目录不存在；PATH 中未找到 `xray`。真实 scope、内核峰值及 Xray 自检仍待具备服务环境的主机验证，断电恢复也未验收。

## 下一步清单

1. 下一会话生成最终交付报告。核对冻结文件、`git diff --check`、`git status` 和相对 `4880b66` 的提交统计，区分 Stage C 提交、既有 `README.md` 修改及实机验收限制。

## 注意事项

- 不要修改 `resource_probe.py` 或其他冻结文件。
- 本次授权仅适用于上述 Stage C 提交与推送。后续未另获用户授权不要 commit/push；不要 merge/rebase/reset/stash。
- 当前只验证了临时目录内受控的进程退出与重启恢复。不能据此宣称真实断电、任意并发外部写入、真实 `systemd-run --scope`、真实 `memory.peak` 或真实 Xray 自检已经验收；必须保留 fail-closed 并在最终报告中明确区分。
