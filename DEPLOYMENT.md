# VPS Monitor Lite · 部署与回退

[当前交接](HANDOFF.md) · [变更记录](CHANGELOG.md) · [验收证据](TEST_REPORT.md) · [首次运行说明](README.md#启动双面板)

本页记录 NAT 测试子机及现有的人工发布流程。最后一次部署记录为 **2027-01-02**，操作前重新确认目标、实际版本和授权。仓库旧 `install.sh`、`update.sh` 和 `node-panel.service` 面向旧版，不能直接部署当前双面板。

新环境先看[首次部署与版本兼容](#首次部署与版本兼容)；已有环境按[发布与回退](#发布与回退)核对。仅更换预算时看[正式资源预算](#正式资源预算)，遇到 `COMMIT_UNCERTAIN` 直接看[预算写入恢复](#预算写入恢复)。

## 首次部署与版本兼容

当前支持在**已准备好服务环境和预算**的机器上人工装配双面板。空白 VPS 的服务预置、首次测量引导和新版安装器仍在[发布规划](ROADMAP.md#第三阶段独立安装与正式发布)中。

| 入口 | 代码核对 | 使用范围 |
| --- | --- | --- |
| [main.py](main.py) | 只绑定回环地址，必须提供数据目录、资源配置、端口及精确 HTTPS 来源 | 当前双面板启动入口 |
| [panel.py](panel.py) | 由主进程导入，直接运行会退出 | 详细视图组件；模块管理中的 `install-panel` 只安装组件 |
| [install.sh](install.sh) | `PANEL_URL` 指向 `main/panel.py`，仍生成直接执行单文件的服务 | 旧版；部分提示仍写 `panel_dual.py` |
| [update.sh](update.sh) | 仍请求 `main/panel_dual.py`，当前树无此文件 | 不能用于更新双面板 |
| [node-panel.service](node-panel.service) | `ExecStart` 运行 `/opt/node-panel/panel.py` | 旧模板，与测试子机专用单元不同 |

1. **准备运行目录。** 用同一核准版本的 `active.py`、`auth.py`、`function.py`、`main.py`、`panel.py`，以及配套的 `resource_probe.py`、`resource_benchmark.py`。核对文件摘要。在独立 Python 环境中按 [requirements-v1.txt](requirements-v1.txt) 安装依赖，参见[本地开发](README.md#本地开发)。不要用单个 `panel.py` 覆盖旧服务。
2. **明确权限。** 使用专用非特权账号。`--data` 指向该账号独占的 0700 目录，运行用户须能读取预算文件；确认目标 cgroup、内存限制、反向代理和证书。管理员必须先准备可用于测量的服务环境，不能拿终端所在 cgroup 代替。
3. **选择预算。** 正式流程须完成下方测量和提交。测试子机的 `trial-auth.json` 仅适用于该次试用。启动前独立核验预算，当前 `main.cli()` 尚未实现[阶段 D 的正式加载规则](ROADMAP.md#d生产-resourcegate-接入)。
4. **初始化或恢复。** 按 [README 的 Bash 参数示例](README.md#启动双面板)设置 `--data`、`--resource-profile`、`--bind`、`--port`、`--origin`。仅空库在本机可信终端以运行账号选择 `--initialize` 或 `--restore-fresh`。两者完成后退出；后续服务启动不带这两个选项。已有库直接使用原目录。
5. **启动和检查。** 专用服务使用对应虚拟环境解释器运行 `main.py`。代理向回环端口转发，保留外部 Host 和 Origin；`--origin` 含实际非默认端口、无路径和末尾斜杠。按[发布与回退](#发布与回退)复查健康状态，再按需核对[可选服务参数](README.md#可选服务与权限)。

## 最近一次部署

| 项目 | 记录 |
| --- | --- |
| 主机与入口 | Debian 13 LXC；NAT 映射至子机 Nginx HTTPS 8443，再转发回环 HTTP `127.0.0.1:8787`。外部 `Host`、`Origin` 与 `--origin` 须匹配。 |
| 运行环境 | `/opt/node-panel/venv/bin/python`，Python 3.13.5；依赖见 [requirements-v1.txt](requirements-v1.txt) |
| 服务 | 子机专用 `/etc/systemd/system/node-panel.service` 运行 `main.py`，账号 `node-panel`，`NoNewPrivileges=yes`，`MemoryMax=134217728`、`MemorySwapMax=0` |
| 数据与预算 | `/var/lib/node-panel/`（0700）；`/etc/node-panel/trial-auth.json`（root:node-panel 0640），14 项试用预算 |
| 制品 | `/var/lib/node-panel-modules/` 中只读制品由 root 持有；`bin/` 为面板用户独占，已存在 Xray、Cloudflared 两种程序 |
| 版本 | 2027-01-02 03:42 UTC，`11105d467627b525432189ed13dee794` → **`5cbd1621cf001b7a765bbb74aeb7f061`**，来自 `fa4ac57` 加未提交的工作区改动 |
| 回退点 | `/root/node-panel-pre-module-recheck-1tyehxpj/`（root 0700），四个旧文件均已独立回读并核对 SHA-256 |
| 验收 | 仅重启 `node-panel.service` 一次，约 0.41 秒后回环和 TLS 1.3 均通过。PID 223047 → 224509，独立复查时 `NRestarts=0`、内存事件均为 0；面板和 Nginx 均 active。 |

首页 `GET /` 为 200，未登录 `GET /session` 为 401，无 Basic 挑战。Nginx 8443 绑定子机实际网卡，使用配置中的自签证书及主机名校验 TLS。两条路径均返回含「重新检查」的新版入口。面板账号读取两种代理服务仍为 `unknown`。详见[子机发布验收](TEST_REPORT.md#模块复查版发布验收)。未验证公网登录后的交互。

### 核对版本

`main.panel_md5()` 按 `active.py`、`auth.py`、`function.py`、`main.py`、`panel.py` 的顺序计算，未安装 `panel.py` 时跳过它。页面标识随服务启动更新。测量工具、配置和登录数据不在组合 MD5 内。

最近一次四个部署文件的 SHA-256（`/opt/node-panel/` 下，root:root 0644）。更新前后分别验证七个代码文件及试用预算，已安装程序的文件身份、权限、大小及时间戳保持一致。未执行回退。

| 文件 | 更新后 | 回退点 |
| --- | --- | --- |
| `active.py` | `83efa99efe3591c83f581e191bf92f34c3feb52b324342787b0b0064babd3bce` | `be46218ebd8231c50cb5c0d6353a94979dad7ad01b701e2cfa188ab671850d41` |
| `function.py` | `602b36aaa5728ea7c039d0a6907fe3415b6961dd659c1e80c4093fdc599b3179` | `75514bff1d28f3d956cac735bd68cd5b879a4e0ac6eded0ea77849696a84e3d6` |
| `main.py` | `f9c63a6019601501cc6fa976d7aad40c08f93261d3cbf6f8f2c0f9e964554eb3` | `ed4c917b0cc8e5e6557f73e2a9fe8abb54a77c4a0cfa9f9e203099127389bf5b` |
| `panel.py` | `ea2edd3b15bf52257c1e2396e8a924bfa99375487e4532008789377ac934d824` | `89380da6c3a7451bcacecbacbbabdef429925674d9841ee8106adf62b0daf01d` |

- 入口 HTML SHA-256：`36535ad023e05d9bd7142210dedec636c8cde67cf9a79354658b5f53145324b1`。
- 试用配置 SHA-256：`1c48ced953c475a4d60e50fab40d83855433405c7e38d42358107268021dde09`。
- 在已装依赖的应用目录执行 `python3 -B -c 'import main; print(main.panel_md5())'` 核对磁盘代码，另核对实际响应的版本。两者不同可能是服务仍运行旧代码。

### 上一版：移除访客信息

2027-01-02，`e2a1d6d4bfefe62b5d781906386a942f` → `11105d467627b525432189ed13dee794`。回退点 `/root/node-panel-pre-visitor-removal-7go447_h/`，重启一次约 0.42 秒通过回环和 TLS 检查，PID 223047。以下摘要只对应这一批次。

| 文件 | 更新后 | 回退点 |
| --- | --- | --- |
| `function.py` | `75514bff1d28f3d956cac735bd68cd5b879a4e0ac6eded0ea77849696a84e3d6` | `21c4c1a18a4907c14e1019dbf1c4b5c2471b19ce291cc1daf76582ddafcb0f18` |
| `main.py` | `ed4c917b0cc8e5e6557f73e2a9fe8abb54a77c4a0cfa9f9e203099127389bf5b` | `399b03513abd11fe774c686b6113fbb7716fb5fce09b76abb37d4c562fd647df` |
| `panel.py` | `89380da6c3a7451bcacecbacbbabdef429925674d9841ee8106adf62b0daf01d` | `6c9b305c26ed74ab4390c2c7ed8825295bed11bcd4d4c07aafca7c3498204e05` |
| `resource_benchmark.py` | `cf282ec180d4d0fdebd4560c316cdf2e05051eb7f84998e5132bf9d23cf07b78` | `141067e88d10e2d04fa2ee4e92f824c9a0d037aafac0221e7addb10c9b1fbfba` |

- 入口 HTML SHA-256：`62fd853dad683e2664facbb26112961ac91557fe0d83971e6bf67a99ca3ca6c4`。

## 发布与回退

1. **确认基线。** 核对授权目标与主机指纹、运行用户、服务参数、cgroup、可用内存、磁盘和最近一次健康状态。对照七个代码文件（五个应用文件及两个资源工具）、预算文件与已安装程序的实际状态。遇到未解释的版本差异先查明原因。
2. **准备备份。** 列明本次变更文件，在受限目录中备份并回读校验旧文件、属主和权限。将备份路径、版本和摘要记录在本页。保留已有认证库、配置、正式 `bin/` 和正在运行的其他服务。
3. **发布。** 核对候选文件 SHA-256、语法和依赖，先在目标文件系统暂存；替换前再次核对原件。逐文件原子替换并同步目录。接口签名联动的文件属于同一版本，须成组交付。
4. **恢复服务。** 完成整组文件核对后重启 `node-panel.service`。验证新 PID、服务状态、重启计数和 `memory.events`。同时检查 Nginx 状态和现有程序元数据。
5. **验收。** 使用真实配置的 Host 检查回环和 HTTPS 两条路径，核验证书、首页、版本、未登录会话及变更项。重新连接独立复核文件、备份和暂存清理。登录后的 UI 验收单列，不凭首页 200 判断。
6. **失败处理。** 确认备份摘要、已替换范围及当前文件身份。若有第三方写入或身份不明，先保留现场。确认一致后恢复该次已替换的全部文件，重启面板并按旧版基线复查。记录失败原因及回退结果。

**本版回退示例：** 从 `/root/node-panel-pre-module-recheck-1tyehxpj/` 核验并成组还原[本批四个文件](#核对版本)，确认旧版应用 MD5 为 `11105d467627b525432189ed13dee794`，复查 14 项试用配置和两个已发布程序。若跨越多个版本，按每次变更清单逆序核对，不能将单次文件备份当作完整旧版。

每次发布或回退追加：日期、环境、Git 基线及未提交改动、版本前后摘要、变更文件、备份位置与权限、重启结果、健康检查、异常与实际回退结果。只记脱敏证据。认证恢复、Xray 配置回滚、预算事务和旧版 `install.sh --recover` 各有独立流程，详见[数据归属](ARCHITECTURE.md#数据归属与恢复边界)与[旧版维护](README.md#旧版部署维护)。

## 试用预算与服务前提

试用配置由 10 项认证操作、`diagnostics`、`module-metadata`、`install-xray` 和 `install-cloudflared` 组成。缺少 `xray-test`、`qr`、`install-panel`。试用算法和正式增量测量不同；旧样本对应采集时的代码。详细依据见[实机测量记录](TEST_REPORT.md#历史实机测量)。

**两个“14 项”不能混用。** 正式测量的 14 项本机操作包含 `xray-test` 和 `qr`，不含任何安装。现行试用文件还带顶层 `module_store`；`main.cli()` 支持这个字段，而 `resource_benchmark._validate_profile()` 会拒绝额外顶层字段。直接向正式 Profile 添加清单会使校验失败；直接切换为纯 Profile 又会失去受限安装清单。切换前需解决[阶段 D](ROADMAP.md#d生产-resourcegate-接入)的兼容问题，不能用手改预算的方式补齐。

上次只读检查中，普通账号查询服务失败；管理员当时查到两个代理单元均不存在。未确认 Xray 默认配置，未指定 `--cloud-config`、`--single-writer` 或隔离任务参数。上线检查应保留这两类观察结果的区别。程序文件存在不能据此判为可启动，也不能当作空目录重新安装。

## 正式资源预算

下列是阶段 C 工具流程，尚未在目标 VPS 完成整套验收。使用已授权的等价隔离环境，测量期间不在生产机安装、停止或重启服务。以下示例在仓库根目录运行，`python3` 指向已安装依赖的解释器，默认路径按现场替换。

### 1. 检查实际服务与测量条件

```sh
systemctl show node-panel.service --property=ControlGroup --value
python3 -B resource_benchmark.py env
```

`env` 只描述当前进程。另查 PID 1、无 Swap、cgroup v2 memory controller、可读的 `memory.peak`、`/usr/bin/systemd-run` 和 `/usr/bin/systemctl`，以及创建、查询、清理 scope 的权限。记录服务真实 cgroup 与 slice，确认 `/etc/node-panel` 存在、路径无符号链接且只有可信所有者能写。若需先核对单个空闲窗口，运行[手动预检](TEST_REPORT.md#真实-scope-预检)。

### 2. 准备输入并生成候选

- 本机 10 项认证使用临时库；另外 4 项由 [capabilities.json](README.md#准备测量输入) 启用，只接受内置操作映射到 `true` 或 `{}`。核实联网、Xray 可执行文件、真实配置及可分享节点。缺少依赖如实保留 `blocked`。
- `install-panel`、`install-xray`、`install-cloudflared` 分别提供来自可信等价环境的外部文档。核对 `resource-external-measurement-v1`、版本、操作、操作者及时间、制品、环境指纹、方法、`n`、`samples`、`readings` 与 `integrity`。用 `external --document` 逐份验证，须提供 `--service-cgroup`。`verified=true` 只表示通过代码校验，来源及业务执行证据另行核实。
- 按[生成候选文件](README.md#生成候选文件)运行 `benchmark`，传入四项能力及三份 `--external 操作名=路径`，按实际值指定 `--service-cgroup` 和 `--slice`。至少 5 个有效样本/项，另有空闲基线。保留 stdout、stderr、退出码和原始证据。`--root` 只用于测试。

只在 `candidate_written=true` 且 `status=complete` 时继续。`incomplete` 看 `operations`、`issues`、`cgroup_equivalence` 和 `rejection_reasons`，补条件后重测。正式文件、`.bak` 和事务标记不能作为候选路径。

### 3. 校验、提交与更新

```sh
python3 -B resource_benchmark.py verify --profile /etc/node-panel/resource-profile.candidate.json
```

核对退出码 0、`status=complete`、原始证据和[预算复算](ARCHITECTURE.md#预算复算)。`verify` 只验文档，不比对当前服务。授权提交时使用与测量一致的服务路径：

```sh
python3 -B resource_benchmark.py install \
  --candidate /etc/node-panel/resource-profile.candidate.json \
  --profile /etc/node-panel/resource-profile.json \
  --service-cgroup /system.slice/node-panel.service --yes
```

`install` 只写预算，重新采集服务环境核对指纹。替换已有有效正式文件才追加 `--force`，旧正式文件写入 `.bak`。`COMMITTED` 表示文件提交成功；`ABORTED` 按 `reasons` 处理；`COMMIT_UNCERTAIN` 进入下节。提交与切换运行配置是两个步骤：核对运行用户可读、服务参数及模块清单兼容性后，按发布窗口重启面板并复验。环境限制、依赖或业务路径变化后重新测量。

### 预算写入恢复

暂停写入，保留正式文件及同路径后缀 `.bak`、`.pending`、`.uncertain`、`.pending.tmp`、`.uncertain.tmp` 等现场。先记录文件身份、属主、权限、摘要与错误，再针对**正式文件路径**执行：

```sh
python3 -B resource_benchmark.py recheck --profile /etc/node-panel/resource-profile.json
```

`recheck` 可以在核对成功后清除标记，不能当作只读检查。命令输出可能包含完整 Profile，按受限材料保管。

| 输出 | 处理 |
| --- | --- |
| `uncertain=true` 或标记/文件无法确认 | 继续阻止写入，核查 `marker`、`formal_issues`、`backup_issues`，保留现场人工复核，不手动删除标记或强制替换 |
| `released=true, outcome=COMMITTED` | 确认新文件已提交，不重复安装 |
| `released=true, outcome=ABORTED` | 本次未提交，检查 `formal_valid`；首次安装中断可能没有正式文件 |
| `uncertain=false, released=false` | 本次没有解除标记，重复检查时可能正常；结合 `formal_valid` 和退出码判断 |

当前 `recheck` 核对的是磁盘事务和文档，不会从 `.bak` 自动恢复内容，也不会重新采集实时服务环境。重新启用预算前还要独立确认环境、版本及负载仍然匹配。详见[故障测试记录](TEST_REPORT.md#写入与恢复故障矩阵)。

## 历史回退点

每行备份仅覆盖该次变更。先核实目录是否仍存在及其内容；以下是历史记录，不是可任意互换的整机快照。

| 日期与变更 | 当时的备份目录 | 内容 |
| --- | --- | --- |
| 2027-01-02 模块只读复查 | `/root/node-panel-pre-module-recheck-1tyehxpj/` | `active.py`、`function.py`、`main.py`、`panel.py`，回到 `11105d46…` |
| 2027-01-02 移除访客信息 | `/root/node-panel-pre-visitor-removal-7go447_h/` | `function.py`、`main.py`、`panel.py`、`resource_benchmark.py`，回到 `e2a1d6d4…` |
| 2027-01-02 默认面板修复 | `/root/node-panel-pre-default-wljv0trr/` | `main.py`、`panel.py`，回到 `e0d3bb5f…` |
| 2027-01-02 磨砂 UI | `/root/node-panel-pre-glass-1ahrns6c/` | `function.py`、`main.py`、`panel.py`，回到 `9361d5c9…` |
| 2026-12-31 受限安装 | `/root/node-panel-pre-modules-_octk6f4/` | `function.py`、`main.py`、`trial-auth.json`，此前为 11 项试用预算 |
| 2026-12-31 诊断 | `/root/node-panel-pre-diag-rajznwqc/` | `panel.py`、`trial-auth.json`，此前为 10 项认证预算 |
| 2026-12-31 登录与错误弹窗 | `/root/node-panel-f1cf37a-u6_ly6k2/` | `main.py`、`panel.py`，此前为 `f1cf37a` |

2026-12-30 首次部署时曾开启外层 Basic 认证，后续已关闭。初始部署、备份核对和校准窗口的原始记录见[交接快照](docs/archive/HANDOFF-2027-01-02.md)。
