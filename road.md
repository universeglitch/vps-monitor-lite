# Resource Profile V1 --- Roadmap（阶段 C--F）

> 项目仓库：<https://github.com/universeglitch/vps-monitor-lite>
> 目标：完成 Resource Profile V1 的 Benchmark、生产 ResourceGate
> 集成、端到端验收和发布准备。最终以 `main` 分支作为正式下载来源。
> 执行顺序：**C → D → E → F → 发布候选复核**。

## 1. 项目目标与原则

将 Resource Profile V1 从独立测量工具完善为可验证、可安全加载并用于生产
Panel 资源准入控制的机制。

-   先核实当前仓库、分支、HEAD、工作区和未提交改动；保护已有改动。
-   最小补丁，优先复用现有函数，不做无关重构。
-   不把模拟测试、静态推断或其他机器结果冒充真实 systemd/cgroup 验证。
-   环境证据不足或状态不确定时 fail-closed。
-   不删除测试、不降低断言或安全标准来换取通过。

## 2. 冻结项与全局约束

### 冻结文件

未经单独授权不得修改：

-   阶段 B：`resource_probe.py`、`tests/test_resource_probe.py`
-   阶段 C：`install.sh`、`update.sh`、`node-panel.service`

CI 文件只允许在阶段 F 修改。

### 资源与操作定义

-   `RAM_LIMIT=200_000_000` 是应用层限制，不是 systemd
    `MemoryMax`；不得重复扣除。
-   固定 17 个操作，不增加 `normal`：

``` text
initialize
login
change-password
recovery
api-change
export
restore
key-rotation
backup
key-cleanup
xray-test
qr
diagnostics
module-metadata
install-panel
install-xray
install-cloudflared
```

-   不改变既有 Argon2id 参数，不自动迁移、覆盖或重置认证数据。
-   Benchmark 不得在生产环境安装、停止或重启 Xray、Cloudflared 或
    Panel。
-   不得以轮询 RSS 峰值替代 `systemd-run --scope` 与 `memory.peak`。
-   每种操作至少 5 个有效样本；过滤后仍须满足最小样本数。
-   incomplete 只能生成 candidate，不得成为正式 Profile。
-   `--force` 不得绕过安全校验。
-   Fixture 清理失败、环境证据缺失或测量边界不可信的样本必须作废。

### Git 授权边界

未经用户另行明确授权，禁止：

``` text
git commit
git push
git merge
git rebase
git reset
git stash
```

允许在独立工作分支中检查、修改和测试。每阶段报告分支、HEAD、工作区状态、修改文件、测试结果和
diff 摘要。最终只提交合并准备报告，等待用户授权。

## 3. 阶段 C --- Benchmark 与 Profile 生成

**目标：** 测量真实、边界可信、样本有效、Profile
可复核，并确保写入和恢复事务安全。

### C0. 现场核查

1.  核实实际工作区、仓库根目录、分支、HEAD、远端和工作区状态。
2.  核实历史阶段 C 修复分支及现有改动是否仍存在。
3.  检查 `resource_benchmark.py`、`tests/test_resource_benchmark.py`
    当前实现和 diff。
4.  不假设历史报告中的修复仍然存在或正确。
5.  先形成基线报告，再实施最小修复。

### C1. systemd scope 生命周期

-   使用真实 `systemd-run --scope`，验证 unit 类型、测量进程 cgroup
    归属和 scope 身份。
-   明确启动、ACK、执行、退出、清理状态。
-   处理启动失败、超时、异常退出、读取失败和清理失败。
-   异常路径不得遗留工作负载或把不完整执行记为成功。

### C2. `memory.peak` 测量边界

-   `pre_current` 与 `final_peak` 必须来自同一测量对象和同一
    scope/cgroup。
-   验证 peak
    reset；读数缺失、格式错误、身份变化或读取失败必须报错，不得静默置零。
-   增量公式：

``` text
increment = max(final_peak - pre_current, 0)
```

### C3. cgroup v2 环境等价性

核对并记录 mount point/root、进程 cgroup 路径及祖先、memory controller
与 `subtree_control`、`memory.max`、`memory.high`、`memory.swap.max`
等限制，以及服务与 Benchmark
的静态环境指纹。每个有效样本都必须有独立环境证据；环境不等价或无法确认时样本无效。

### C4. 真实业务工作负载

-   `diagnostics` 必须执行生产诊断业务，不得因固定空请求头提前返回。
-   `module-metadata` 必须测量真实模块元数据业务。
-   `xray-test`
    必须明确实际可执行条件；不可执行时如实标记，不得伪造成功样本。
-   AuthFixture 必须产生有代表性的工作负载。
-   不得用占位函数、伪造 JSON 或空操作冒充业务测量。
-   外部安装类操作只能通过受信任的外部测量记录导入，不在生产机执行安装。

### C5. Fixture 与清理

-   明确记录创建、prepare、执行和 cleanup 状态。
-   prepare 失败后仍清理已创建资源。
-   cleanup 异常必须保留并暴露，不能吞掉；cleanup 失败样本作废。

### C6. 样本数量与离群值

-   每种操作至少 5 个有效样本。
-   过滤前后均统计数量；过滤后少于 5 个必须失败。
-   避免重复过滤；不得通过离群过滤删除真实高峰并低估预算。
-   保存原始样本、过滤决策和最终纳入计算的样本。

### C7. 预算计算

保留既有数学框架，除非证明实现错误：

``` text
budget = ceil(increment * (1 + COMP_RATIO)) + COMP_MARGIN
reserve = COMP_RESERVE_MARGIN
```

reserve 只使用
`COMP_RESERVE_MARGIN`。每个派生值必须能从原始证据和固定常量复算，不得重复扣除
`RAM_LIMIT`。

### C8. 外部安装测量记录

`install-panel`、`install-xray`、`install-cloudflared`
通过外部管理员测量记录导入。记录至少包含 JSON
schema/版本、benchmark/probe
版本、环境指纹和限制、原始测量及有效样本、操作名称、来源、操作者、时间、完整性验证、环境等价性证据和预算复算依据。

SHA256
只能证明内容完整性，不能单独证明来源真实。导入后保留外部证据，不得只保留最终预算。

### C9. Profile 完整性

Profile 至少包含：

-   `schema_version`
-   `benchmark_version`
-   `probe_version`
-   `fingerprint`
-   `environment`
-   `reserve`
-   `profiles`
-   原始测量证据及预算复算依据

正式 Profile
必须重新验证环境、指纹、操作集合、样本数量、预算、reserve、`available_floor`
和数学阈值。complete Profile 不得缺少 environment 或 fingerprint。

### C10. COMMIT_UNCERTAIN 与恢复事务

审查并验证 journal
事务身份/状态/完整性、写入/flush/fsync/原子替换顺序、formal Profile 与
`.bak` 版本关系、跨进程及重启恢复。journal 缺失、损坏或状态不确定时
fail-closed；candidate/incomplete 不得作为有效备份；`--force`
不得绕过事务安全检查。

通过故障注入验证写入中断、fsync 失败、replace 失败、journal/backup
损坏、恢复中断及恢复再次中断。

### C11. 阶段 C 测试与退出条件

执行 Benchmark 单测、scope/cgroup 测试、Fixture
故障注入、样本/过滤/预算测试、Profile
schema/指纹/外部记录负面测试、事务故障注入、`python -O`、import/调用边界检查、`git diff --check`
和冻结文件 diff 检查。

真实 systemd/cgroup v2 验证必须单独记录；模拟不能代替实测。

**退出条件：** 所有 P0 关闭；可信测量链路成立；17
项操作有明确可执行/外部导入/受限状态；有效样本数达标；Profile
可复核；事务恢复故障注入通过。否则不得进入阶段 D 正式验收。

## 4. 阶段 D --- 生产 ResourceGate 集成

**目标：** 将可信 Profile 接入生产 Panel
资源准入路径，不改变认证和业务语义。

### D1. 真实调用链

追踪
`resource_probe.py`、`function.py`、`auth.py`、`panel.py`、`main.py`
的实际调用关系，明确每个操作从入口到 ResourceGate
的路径，不得根据文件名推断。

### D2. 正式 Profile 加载

检查文件权限、owner、符号链接和目录安全；schema/版本兼容性；完整性、环境指纹和限制；操作集合与预算字段；派生值复算；状态和过期情况。

服务启动不得自动运行
Benchmark。candidate、incomplete、invalid、stale、recovery-required
不得作为正式预算使用。

### D3. 17 项操作接入

-   每个操作使用对应预算，不新增 `normal` key。
-   正确处理 reserve、`available_floor`、正常 lane 和登录预留。
-   不重复扣减 `RAM_LIMIT`。
-   未知操作、缺少预算或资源状态无法确认时安全拒绝。

### D4. 状态机与失败处理

明确实现以下状态：

``` text
candidate
incomplete
complete
installed
invalid
stale
recovery-required
```

Profile
缺失、损坏、篡改、环境变化、未知操作、预算缺失、资源探测失败和恢复未完成时
fail-closed。

### D5. D 阶段测试

覆盖正常准入、资源不足、预算边界、并发、Profile
异常、环境指纹不匹配、未知操作、资源探测失败、认证/非认证操作、登录预留和
reserve 规则。

**阶段 D 交付：** 生产调用链说明、Profile 加载规则、17
项映射表、测试报告、风险与未解决问题清单。

## 5. 阶段 E --- 端到端兼容性与运行验收

**目标：** 在隔离环境验证完整链路，并如实记录目标 VPS 的能力边界。

### E1. 隔离环境

使用隔离的 Debian/systemd/cgroup v2
环境进行端到端和破坏性故障注入。不得在生产机器上进行会停止服务、修改认证数据或破坏
Profile 的实验。

### E2. 完整链路

验证：

``` text
Benchmark
  → 测量与原始证据
  → Candidate Profile
  → Candidate 校验
  → 正式 Profile 安装
  → Panel 加载
  → ResourceGate 准入
  → 备份
  → 恢复
```

每个环节保留输入、输出、状态和验证证据。

### E3. 故障注入

覆盖 Benchmark 中断、scope 异常、Profile 写入/fsync/replace
异常、journal/backup
损坏、恢复中断及再次中断、服务重启、环境变化、内存不足和资源探测失败。验证系统不会误用不完整
Profile，也不会破坏认证数据或静默丢失正式 Profile。

### E4. 兼容性

确认不破坏现有认证流程与 Argon2id 参数、认证数据、Xray/Cloudflared/Panel
启动逻辑、install/update 行为及现有 API/控制面板业务。

### E5. 目标 VPS 实测

在用户提供的目标 VPS 上记录 CPU、RAM、Swap、systemd/PID 1、cgroup 版本与
memory controller、service cgroup、scope 和 `memory.peak`
可用性、可测/不可测操作、权限及容器限制。

未实测项目标记为未验证或不支持，不得用其他机器结果代替。

**阶段 E 交付：** 端到端记录、环境信息、故障恢复结果、兼容性结果、目标
VPS 实测表、未解决问题和发布建议。

## 6. 阶段 F --- CI、文档与发布准备

**目标：** 将已验收实现纳入 CI，补齐操作文档，形成发布候选。

### F1. CI 最小改动

只在阶段 F 修改
CI，保留原有检查及冻结文件哈希机制。按需增加语法检查、测试、`python -O`、Probe、Benchmark、Profile
schema/验证、ResourceGate 和安全负面测试。CI 不依赖生产
VPS，模拟测试不得描述为真实环境验证。

### F2. 文档

更新 README 和相关文档，说明 Benchmark 运行条件/权限、Profile
生成/校验/安装/更新、candidate 与 complete/installed
区别、外部测量记录、备份恢复、排障、systemd/cgroup v2 限制，以及
`RAM_LIMIT`、systemd 限制、Benchmark 预算和 ResourceGate
的区别。明确当前环境无法测量的操作及限制。

### F3. 安装与更新兼容性

-   以当前仓库实测结构为准，不沿用历史文件名假设。
-   核实 `panel_dual.py` 是否已改为 `panel.py`，并核实所有引用。
-   核实 README、`install.sh`、`update.sh` 的下载地址、文件名和目录。
-   正式下载来源保持 `main`。
-   不得借阶段 F 绕过冻结文件授权要求。

### F4. 发布候选检查

检查所有测试/CI、P0/P1 状态、冻结文件
diff、`git diff --check`、文档一致性、安装/更新地址、版本/schema
兼容性、认证和既有功能兼容性，以及目标 VPS 未验证项目是否明确披露。

**阶段 F 交付：** CI
报告、文档变更摘要、安装/更新兼容性报告、发布候选检查表。

## 7. 最终交付与合并准备

最终报告必须包含：

1.  C、D、E、F 各阶段完成报告；
2.  分支、HEAD、工作区状态；
3.  修改文件及原因；
4.  测试命令、结果和环境；
5.  Benchmark 原始证据与 Profile 复核材料；
6.  COMMIT_UNCERTAIN 故障注入结果；
7.  ResourceGate 调用链和 17 项操作映射；
8.  端到端及目标 VPS 验收结果；
9.  CI、文档、安装和更新兼容性报告；
10. 未解决问题、风险等级和明确限制；
11. 合并到 `main` 前的 diff 审查报告。

### 发布判定

-   不存在未关闭的 P0。
-   P1 有明确风险说明和处理决定。
-   C 的测量与事务安全通过独立复核。
-   D 的生产调用链和测试通过。
-   E 的端到端结果真实且可追溯。
-   F 的 CI、文档和安装/更新检查通过。
-   未实测项目均明确标注。

完成后只输出合并准备报告并等待用户授权。未经明确授权，不得 commit、push
或 merge。

## 8. Astra / Agent 执行指令

请从当前真实现场继续，不要重新假设历史基线。先只读核查并保护已有改动，再按
C → D → E → F 顺序完成工作。

不要只做审计，也不要无条件重写已有实现。逐项检查现有修复，正确的保留，需要修复的做最小补丁。每阶段结束报告实际基线、完成事项、修改文件及原因、测试命令与真实结果、未通过项和风险、冻结文件检查、diff
摘要及是否满足进入下一阶段的条件。

无需为普通函数修改反复请求批准；但不得跨阶段、修改冻结项、执行破坏性操作或进行
Git 历史/远端操作。无法实测的能力必须明确记录，不得伪造验证结果。
