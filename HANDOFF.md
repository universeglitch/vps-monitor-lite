# Stage C 修复交接记录

## 工作区与权限状态

- 工作区：`/workspace/vps-monitor-lite-stage-c`
- 分支：`fix/resource-profile-stage-c`
- HEAD：`e862ba87ddd016b52e0665c57a662cc11362d0ab`
- HEAD 以审计基线为祖先。
- 原工作区 `/workspace/vps-monitor-lite` 仍在独立分支，未被本次修改触碰。
- 未执行 commit、push、merge、rebase、reset、stash 或删除工作区。
- 当前目标修改仍全部保留为未提交 diff。

## 已修改文件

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

## 已执行验证

- `python -m py_compile resource_benchmark.py tests/test_resource_benchmark.py`：通过。
- `git diff --check`：通过。
- 缺依赖时的初始目标测试：`178` 项，因当前环境没有 `argon2` 出现业务集成错误；代码随后已改为 BLOCKED fail-closed。
- 在 `/tmp/opencode/stage-c-deps` 安装了测试依赖（不写入仓库）：`argon2-cffi==23.1.0`、`cryptography==44.0.3`、`qrcode==8.0`。
- `PYTHONPATH=/tmp/opencode/stage-c-deps python -m unittest tests.test_resource_benchmark.StatisticsTests tests.test_resource_benchmark.OrchestrationTests tests.test_resource_benchmark.CommitRecoveryTests -v`：33 项通过。
- 最近单独执行的业务异常用例：3 项通过。
- 完整普通模式 `PYTHONPATH=/tmp/opencode/stage-c-deps python -m unittest tests.test_resource_benchmark -v`：194 项通过（15.693 秒）。
- 完整优化模式 `PYTHONPATH=/tmp/opencode/stage-c-deps python -O -m unittest tests.test_resource_benchmark -v`：194 项通过（15.732 秒）。
- 本轮回归未暴露新的代码或测试问题，因此没有新增源码修改。
- 尚未完成全量阶段 B discover、真实 systemd scope 验证和跨进程独立恢复验证。

## 下一步清单

1. 补齐/验证用户要求的故障注入测试：journal replace、formal write/replace/fsync、journal 缺失/损坏、formal/backup 损坏、外部修改、重复恢复、`--force` 绕过保护、真正跨进程恢复。
2. 补充 available 采样、reset 失败、scope 生命周期和有效样本证据测试。
3. 检查并修正完整测试中可能暴露的 `ProfileWriter` 状态机问题。
4. 运行 `PYTHONPATH=/tmp/opencode/stage-c-deps python -m unittest discover -s tests -v` 与 `-O` discover，记录阶段 B 回归结果及缺少 systemd/真实服务依赖的 BLOCKED 项。
5. 最后检查冻结文件、`git diff --check`、`git status`、diff 统计，并生成最终交付报告。

## 注意事项

- 不要修改 `resource_probe.py` 或其他冻结文件。
- 不要 commit/push/merge/rebase/reset/stash。
- 当前环境不能宣称真实 `systemd-run --scope`、真实 `memory.peak`、真实 Xray 自检、断电/进程中断恢复已经验收；必须保留 fail-closed 并在最终报告中明确区分。
