Resource Profile V1 — 阶段 C 修复与最终交付任务书

执行对象： GPT-6.3 Astra
项目： vps-monitor-lite
仓库： https://github.com/universeglitch/vps-monitor-lite
工作目标： 完成阶段 C 独立审计发现问题的修复，进行完整回归验证，形成可供最终验收的交付成果。

---

一、项目背景及当前状态

本项目正在实施 Resource Profile V1。

阶段 B 已经归档，阶段 C 已经完成主要实现，并经过独立技术审计。

阶段 C 独立审计发现多个严重问题，结论为：

暂不具备阶段 C 最终验收条件。

项目负责人随后明确授权：

«请你对阶段 C 进行修复。»

因此，本任务不是重新设计或重新开发 Resource Profile，而是基于现有实现，修复已经确认的问题，保留现有架构和有效成果。

1.1 阶段 C 原始审计基线

仓库：

"https://github.com/universeglitch/vps-monitor-lite"

审计分支：

"trae/agent-Udgw7a"

审计 HEAD：

"e862ba87ddd016b52e0665c57a662cc11362d0ab"

两个阶段 C 提交：

- "808d609b98ce2240ac4b2d35f690b4416f337098"
- "e862ba87ddd016b52e0665c57a662cc11362d0ab"

"plus-alpha" 基线：

"cd243ca5ec97122c8de910c7b286f50aa11a5e28"

阶段 C 原始提交比 "plus-alpha" 领先两个提交。

阶段 B 归档提交：

"7d2857f836212c8c631fa28a9333831be2434116"

已独立确认该提交存在，不能再沿用历史报告中关于该提交丢失的错误判断。

1.2 当前修复工作区

此前已经建立独立修复工作区：

"/workspace/vps-monitor-lite-stage-c"

修复分支：

"fix/resource-profile-stage-c"

修复基线：

"e862ba87ddd016b52e0665c57a662cc11362d0ab"

原工作区：

"/workspace/vps-monitor-lite"

原工作区的分支与文件不得因为本次修复而受到影响。

注意：上述工作区和分支是上次执行记录，不代表本次恢复时已经验证其仍然存在。必须首先重新检查实际状态。

1.3 上次修复已经进行的工作

已经开始修改：

- "resource_benchmark.py"
- "tests/test_resource_benchmark.py"

此前已涉及以下修复：

1. systemd scope 启动及生命周期管理。
2. scope 进程身份与 cgroup 峰值归属。
3. cgroup 环境验证。
4. available 采样。
5. AuthFixture 生命周期及清理。
6. 真实业务操作绑定。
7. 有效样本判断。
8. 离群高峰处理。
9. 外部安装测量数据。
10. Profile 环境证据和预算复算。
11. ProfileWriter 文件安全与备份恢复。

上次工作中已经修改了大量代码，但最后一轮测试文件补充尚未完成。

禁止直接将上次修改视为已经验收。必须先检查实际 diff、代码完整性和工作区状态。

---

二、最高优先级：先恢复现场

开始修改之前，执行只读检查。

2.1 检查目录和 Git

确认：

- 原工作区是否存在。
- 独立修复工作区是否存在。
- 修复分支是否存在。
- 当前 HEAD 是否仍然以审计基线为祖先。
- 当前工作区是否存在未提交修改。
- 是否存在未完成的 Git 操作。
- 两个目标文件是否已经修改。
- 是否存在未完成的补丁或冲突。

重点：

cd /workspace/vps-monitor-lite-stage-c

git status --short --branch
git branch --show-current
git rev-parse HEAD
git diff --stat
git diff --check
git diff -- resource_benchmark.py
git diff -- tests/test_resource_benchmark.py

检查原工作区：

cd /workspace/vps-monitor-lite

git status --short --branch
git rev-parse HEAD

不得覆盖原工作区。

如果修复工作区不存在，必须根据实际 Git 状态安全恢复，不得猜测或重建一个与原修改无关的工作区。

2.2 核对冻结文件

以下文件不得修改：

- "resource_probe.py"
- "tests/test_resource_probe.py"
- "install.sh"
- "update.sh"
- "node-panel.service"
- "auth.py"
- "function.py"
- "main.py"
- "panel.py"
- ".github/workflows/" 下的 CI 文件

其中 CI 修改属于阶段 F。

如发现上次修复意外修改了冻结文件，先报告具体 diff，不得直接覆盖或丢弃。

---

三、不可改变的技术约束

以下约束在整个任务中必须保持。

1. "resource_probe.py" 是阶段 B 归档成果，不得重构或修改。
2. 不改变 Argon2id 固定参数。
3. 不自动迁移或覆盖旧认证数据。
4. 不修改安装脚本、更新脚本及 systemd 服务文件。
5. 不修改 CI。
6. 不在生产环境安装、停止或重启 Xray、Cloudflared、Panel 来进行 benchmark。
7. 不允许以轮询方式代替正式 "systemd-run --scope" 和 "memory.peak" 测量。
8. 每种操作至少需要 5 个真正有效的样本。
9. "RAM_LIMIT=200_000_000" 是应用层限制，不是 systemd "MemoryMax"。
10. 不得重复扣除 "RAM_LIMIT"。
11. incomplete Profile 只能生成候选文件，不得成为正式 Profile。
12. "--force" 不得绕过任何安全验证。
13. 不得为了通过测试而删除失败检查、降低验证要求或放宽 fail-closed 行为。
14. 不得用 mock 测试结果冒充真实系统验收。
15. 保留现有模块边界，采用最小必要修改。

---

四、P0 修复任务

P0-1：systemd scope 生命周期及峰值归属

独立审计发现：

原实现没有正确保证正式测量通过 systemd scope 运行。

上次修复已经开始：

- 固定使用系统 "systemd-run"。
- 拒绝任意自定义 scope launcher。
- 使用唯一 scope unit 名称。
- 增加 scope 身份验证。
- 检查 PID 与 "/proc/PID/cgroup" 的对应关系。
- 检查 scope 的实际 cgroup 环境。
- 核对内核 "memory.peak" 与测量结果。

必须继续检查并确认：

1. 正式测量必须使用 "systemd-run --scope"。
2. 不得把普通子进程启动误认为 scope 测量。
3. 每次测量使用唯一 unit。
4. 被测进程必须真实属于对应 scope。
5. 不能仅依赖子进程自行报告的 JSON。
6. 必须独立核对内核 cgroup 信息。
7. 必须核对 "memory.peak"。
8. scope 必须完成正确清理。
9. 客户端退出不能被误认为后台 scope 已经终止。
10. 超时、异常和中断时必须能够确认被测任务是否仍然存活。

特别关注：

终止 systemd-run 客户端不代表独立 scope 中的任务已经终止。

需要建立唯一 unit 的取消、等待及最终状态核验机制。

不能遗留后台 benchmark 任务。

P0-2：AuthFixture 清理异常

独立审计发现，准备失败与清理失败同时发生时，可能存在异常处理不完整的问题。

上次修复已经开始建立 "_VaultFixture"。

继续核查：

- 临时目录必须由 Fixture 明确拥有。
- 目录创建后立即登记所有权。
- 初始化失败时必须清理。
- Auth 对象必须正确 close。
- 临时密钥文件必须正确处理。
- 目录删除失败必须保留错误。
- 不得删除不属于当前 Fixture 的目录。
- 清理失败不得计入有效样本。
- prepare 和 cleanup 同时失败时必须保留两个异常。
- 不得吞掉异常。

需要新增测试：

1. 正常准备和清理。
2. Auth 初始化失败。
3. close 失败。
4. 临时文件清理失败。
5. 目录删除失败。
6. prepare 与 cleanup 同时失败。
7. 清理失败后样本必须作废。

P0-3：真实业务操作绑定

原审计发现，部分操作没有真实调用生产业务。

上次修复已经开始调整：

- 使用实际模块发行信息查询。
- 使用真实访客诊断和服务端诊断。
- 使用同一测量 scope 内的 Xray 配置自检。
- 不再允许外部 argv 任意替换业务操作。

继续确认：

1. 17 种操作必须与实际生产 ResourceGate 对应。
2. 业务入口必须由代码固定。
3. 操作员不能通过 capability JSON 注入 argv。
4. 不得通过伪造 JSON 冒充成功。
5. 被测业务对象必须在测量 scope 内创建和执行。
6. 必须检查真实业务返回值。
7. 失败操作不能计入有效样本。
8. 测量峰值必须覆盖完整业务操作。
9. Fixture 准备和清理不能被误计入或遗漏关键工作量。
10. 不能用空请求、空配置或提前返回冒充完整诊断。

重点核查：

- "module-metadata"
- "diagnostics"
- "xray-test"
- "qr"

不得将真实业务无法执行的操作静默标记为成功。

如果某项业务在当前环境缺少依赖，应当 BLOCKED，并在报告中说明原因。

---

五、测量及统计修复

P0-4：memory.peak 增量计算

必须确保：

increment = final_peak - pre_current

并且：

- pre_current 来自正式 scope。
- final_peak 来自同一个 scope。
- scope 身份不变。
- 采样边界一致。
- 不得混用不同 cgroup 的数据。
- 不得使用外部 JSON 自行声明的数值替代内核证据。
- 负数和不合法读数必须拒绝。
- 发生 OOM、reset 失败、pressure 或环境变化时必须拒绝样本。

不得使用简单轮询 RSS 代替 "memory.peak"。

P0-5：有效样本数量

常量：

N_MIN = 5

必须保证每种操作具有至少 5 个有效样本。

有效样本必须同时满足：

- 真实业务执行成功。
- scope 身份验证通过。
- cgroup 环境验证通过。
- memory.peak 读数有效。
- reset 状态有效。
- cleanup 成功。
- 没有未解决的错误。
- 读数与业务操作匹配。

不得只在过滤前检查数量。

不得出现：

原始样本 5
过滤后样本 4
仍然认定完整

统计处理不得把真实业务高峰简单当作错误离群值删除。

上次修复已经开始调整 "summarize_operation()" 和 "op_budget()"：

- 无效样本应作废。
- 真实峰值不能因 Tukey 过滤而被低估。
- 预算使用应具有保守性。
- 不得重复过滤。

需要核查统计定义及其与原始设计约束的一致性。

P0-6：available 采样与预算

必须核对：

- idle 采样的真实来源。
- available 的计算边界。
- RAM_LIMIT 不得重复扣除。
- 补偿常量必须使用完整有效数据。
- 不得因异常样本被过滤而低估预算。
- 不允许非有限值进入正式 JSON。
- 不允许 NaN、Infinity 或负预算。
- 不允许不完整数据生成正式 Profile。

---

六、外部安装测量 JSON

三种安装操作：

install-panel
install-xray
install-cloudflared

生产环境不允许直接执行安装 benchmark，因此必须使用外部测量导入机制。

检查：

1. Schema 和版本。
2. operation 白名单。
3. 样本数量。
4. 样本数值。
5. 测量环境。
6. cgroup fingerprint。
7. 测量边界。
8. 完整性摘要。
9. 外部测量证据。
10. operator 信息。
11. 文件读取安全。
12. 与本地正式环境的等价性。

必须区分：

- SHA256 完整性验证。
- 测量来源可信度。
- 环境等价性。
- 实际业务执行证据。

SHA256 不能单独证明外部操作真实发生。

Profile 必须保留足够的外部测量信息，以便以后独立审计。

不得将三个外部操作的测量记录仅保留为不可追溯的数字数组。

---

七、正式 Profile 校验

必须修复并验证：

1. complete Profile 必须具有完整 environment。
2. environment fingerprint 必须存在。
3. fingerprint 必须与真实环境匹配。
4. cgroup 等价性必须为 EQUIVALENT。
5. 17 种操作必须全部存在。
6. 每种操作至少 5 个有效样本。
7. 样本必须保留可复核的原始读数。
8. Profile 必须重新计算预算。
9. 安装时必须重新验证环境。
10. 安装时不能只信任 JSON 内的预算数字。
11. incomplete Profile 只能作为候选。
12. 未验证的 Profile 不得覆盖正式文件。

需要保留：

- 原始读数。
- scope 身份。
- 采样边界。
- reset 状态。
- cleanup 结果。
- 环境 fingerprint。
- 外部来源信息。
- 统计处理结果。

不能只保留最终预算和样本数量。

---

八、COMMIT_UNCERTAIN 和恢复机制

这是本次修复的重点之一。

原审计发现，虽然已经加入预写 journal，但恢复协议仍然不够完整。

上次修复已经调整：

- journal 持久化。
- 文件 fsync。
- 目录 fsync。
- 原子替换。
- 文件回读。
- 恢复闸门。

必须继续完成完整状态机验证。

8.1 写入顺序

必须保证：

1. 写入 journal。
2. journal 文件 fsync。
3. journal 原子替换。
4. 父目录 fsync。
5. 读取并验证 journal。
6. 然后才能进行正式文件替换。

不能在 journal 尚未可靠持久化时修改正式文件。

8.2 COMMIT_UNCERTAIN

必须覆盖：

- os.replace 成功。
- 文件 fsync 失败。
- 目录 fsync 失败。
- journal 持久化失败。
- 进程在任意步骤退出。
- 系统重启。
- journal 损坏。
- journal 缺失。
- formal 与 .bak 不一致。

任何不确定状态都必须 fail-closed。

不得把不确定状态直接当作提交成功。

8.3 恢复闸门

必须检查：

- formal 文件身份。
- .bak 文件身份。
- SHA256。
- 文件权限。
- 文件属主。
- journal 身份。
- 事务状态。
- 恢复目标。
- 当前环境。

不得因为 "--force" 而跳过安全检查。

不得将无效 formal 当作有效备份。

不得在恢复前覆盖外部已经修改的文件。

8.4 必须新增故障测试

至少覆盖：

1. journal 写入失败。
2. journal 文件 fsync 失败。
3. journal replace 失败。
4. journal 父目录 fsync 失败。
5. formal 写入失败。
6. formal replace 失败。
7. formal 父目录 fsync 失败。
8. 进程在提交中途终止。
9. journal 损坏。
10. journal 缺失。
11. formal 损坏。
12. .bak 损坏。
13. formal 和 .bak 均不可信。
14. 外部修改文件。
15. 跨进程恢复。
16. 恢复重复执行。
17. "--force" 无法绕过保护。

跨进程恢复必须真正重新启动独立进程测试，不能仅在同一个对象中调用两次方法来代替。

---

九、测试与验收

9.1 测试顺序

按照以下顺序执行：

1. Python 语法检查。
2. 模块导入检查。
3. 统计与 Profile 单元测试。
4. Fixture 测试。
5. scope 测量协议测试。
6. 外部 JSON 测试。
7. ProfileWriter 故障注入。
8. 跨进程恢复测试。
9. 全部 "test_resource_benchmark.py"。
10. 全部阶段 B 测试。
11. Python "-O" 模式回归测试。
12. Git diff 与冻结文件检查。

建议使用：

python -m py_compile resource_benchmark.py
python -m unittest tests.test_resource_benchmark -v
python -O -m unittest tests.test_resource_benchmark -v

具体命令应根据项目现有测试布局调整，不得擅自删除原有测试。

同时运行：

python -m unittest discover -s tests -v
python -O -m unittest discover -s tests -v

9.2 真实 systemd 环境

上次连接的 Alpine 容器没有 "systemd-run"。

因此，不能在该环境宣称真实 scope 测量已经通过。

必须记录：

- 哪些测试使用 mock。
- 哪些测试使用真实系统能力。
- 哪些测试因环境限制 BLOCKED。
- 是否验证真实 "memory.peak"。
- 是否验证 scope 生命周期。
- 是否验证真实 Xray 自检。
- 是否验证断电或进程中断恢复。

不得通过替换成轮询模式让测试通过。

9.3 低内存机器

目标资源边界：

RAM_LIMIT = 200_000_000 bytes

必须明确：

这是应用层预算上限，不是 systemd MemoryMax。

正式验收仍需考虑：

- 内存峰值。
- OOM。
- 并发操作。
- 代理负载。
- 进程异常退出。
- 断电恢复。
- 安装和更新的内存开销。

不能将 mock 或普通容器结果描述为 200MB 目标 VPS 实测结果。

---

十、代码范围和 Git 管理

本轮修复允许修改：

resource_benchmark.py
tests/test_resource_benchmark.py

原则上只修改上述两个文件。

如确实需要修改其他非冻结文件，必须先说明原因、影响范围和必要性。

禁止：

- 修改冻结文件。
- 修改阶段 B 文件。
- 修改 CI。
- 删除现有测试。
- 删除历史 diff 文件。
- 修改认证参数。
- 进入阶段 D。
- 直接合并 main。

Git 操作权限

本轮：

- 允许在独立修复分支内修改代码。
- 允许运行测试。
- 允许检查 diff。
- 允许形成修复报告。

未经项目负责人明确授权：

- 禁止 commit。
- 禁止 push。
- 禁止 merge。
- 禁止 rebase。
- 禁止 reset。
- 禁止 stash。
- 禁止删除原工作区。
- 禁止覆盖其他分支。

最终交付必须保留全部未提交修改，以便负责人检查。

---

十一、最终交付报告

修复完成后，必须提供完整报告。

11.1 Git 基线

- 仓库目录。
- 当前分支。
- HEAD。
- 修复基线。
- 工作区状态。
- 修改文件。
- diff 统计。

11.2 问题修复对照

逐项说明：

审计问题| 原始问题| 修复内容| 对应测试| 结果
scope 生命周期| | | |
峰值归属| | | |
Fixture 清理| | | |
真实业务绑定| | | |
有效样本| | | |
外部测量| | | |
环境验证| | | |
预算复算| | | |
COMMIT_UNCERTAIN| | | |
跨进程恢复| | | |

11.3 测试证据

必须给出：

- 实际执行命令。
- 测试总数。
- PASS。
- FAIL。
- SKIP。
- 退出码。
- Python 正常模式结果。
- Python "-O" 结果。
- 阶段 B 回归结果。
- 无法执行的真实环境测试。

不得只写“全部测试通过”。

11.4 安全检查

报告：

- 冻结文件是否未变化。
- 是否存在不完整事务。
- 是否存在未处理的恢复风险。
- 是否有测试依赖 mock。
- 是否有未验证的生产调用路径。

11.5 最终裁决

必须从以下结果中选择：

1. 修复完成，具备进入最终验收的条件。
2. 修复完成，但存在明确的真实环境验收阻塞。
3. 部分修复，仍存在 P0。
4. 修复失败，需要进一步处理。

不得将第二种情况描述为正式阶段 C 全面验收通过。

---

十二、执行方式

请直接继续上次已经开始的修复工作。

不要重新进行整个项目的独立审计。

不要重复已经完成的实现。

先检查工作区和现有 diff，识别上次中断的位置，再继续补充代码和测试。

修复顺序：

1. 恢复现场。
2. 检查现有改动。
3. 完成 P0 修复。
4. 补齐回归测试。
5. 运行正常模式测试。
6. 运行 Python "-O" 测试。
7. 检查阶段 B 回归。
8. 检查冻结文件。
9. 检查 Git diff。
10. 输出最终交付报告。

不要在每个小步骤完成后等待负责人批准。 在本任务授权范围内可以连续实施。

但不得超出本任务的文件修改范围及 Git 权限。

如果遇到真实环境无法验证的项目，保留安全拒绝行为并如实报告，不得自行降低要求。

---

最终目标：

把 Resource Profile V1 阶段 C 从“独立审计不通过”修复到“代码和隔离测试达到最终验收条件”，并明确区分仍需真实 VPS 验收的部分。

完成报告后停止，等待项目负责人审查和授权。
