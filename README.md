# vps-monitor-lite

面向低内存 Linux VPS 的节点监控与管理面板。通过一个 HTTPS 地址登录，在主面板和详细面板之间切换。两个视图共用一个监听端口和登录会话，切换视图不会重启服务。

**V1.0 plus 正在开发，尚未通过生产验收。** 当前入口是 [`main.py`](main.py)，[`panel.py`](panel.py) 提供详细视图。仓库暂未提供从空白 VPS 到双面板的一键部署流程。旧版 `install.sh`、`update.sh` 和 `node-panel.service` 不能直接用于部署或升级到此版本。

- **主面板**：查看服务状态，管理密码、API Key 和加密备份，预览并确认 Xray 配置变更。
- **详细面板**：检测浏览器网络和 VPS 出站连接，查看可识别的 VLESS 节点，复制分享链接或按需生成 SVG 二维码。节点名称和默认面板偏好单独保存，重命名不会改写 Xray 入站配置。

主面板“plus 开发版”后的 MD5 用于区分代码版本。服务启动时依次拼接 `active.py`、`auth.py`、`function.py`、`main.py`、`panel.py`（如已安装）的文件内容计算 MD5。更新代码后重启服务并刷新页面即可核对；修改配置或登录数据不会改变这个值。

| 你想做什么 | 从这里开始 |
| --- | --- |
| 没有 systemd 或真实节点，想先运行测试 | [本地开发](#本地开发) · [试读测量报告](#试读测量报告) |
| 已有目标服务环境，要测量或更新内存预算 | [资源预算](#资源预算) |
| 写入中断，或遇到 `COMMIT_UNCERTAIN` | [恢复预算写入](#恢复预算写入) |
| 已有实测预算，准备初始化、恢复或启动面板 | [启动双面板](#启动双面板) |
| 登录异常、没有节点卡片或自检不可用 | [常见问题](#常见问题) |
| 排查旧版服务异常或恢复中断的安装 | [旧版部署维护](#旧版部署维护) · [历史验收记录](#历史验收记录) |

## 本地开发

在 Linux 上进入仓库根目录。建议使用 Python 3.11 或更高版本（[CI](.github/workflows/v1-tests.yml) 使用 3.11）。服务启动时不会自动安装依赖。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-v1.txt
python main.py --help
python resource_benchmark.py --help
```

运行 Python 测试（包括资源探测与基准测试），无需先初始化面板或安装真实服务：

```bash
python -m unittest discover -s tests -v
python -O -m unittest discover -s tests -v
```

要在开发机上检查登录后的视图切换、默认面板和二维码交互，可选运行[双面板浏览器测试](tests/browser/dual_panel_smoke.py)。它使用临时认证目录和模拟服务，Playwright 和 Chromium 不在[运行依赖](requirements-v1.txt)中。

```bash
python -m pip install playwright
python -m playwright install chromium
python tests/browser/dual_panel_smoke.py
```

### 试读测量报告

下面的示例把空目录作为测试用的文件系统根，不启动真实 scope，也不写入 `/etc`。在同一个终端逐条运行：

```bash
demo=$(mktemp -d)
python resource_benchmark.py benchmark --root "$demo" --profile "$demo/resource-profile.json"
python resource_benchmark.py verify --profile "$demo/resource-profile.candidate.json"
```

预期 `benchmark` 退出码为 `2`，报告显示 `candidate_written: true`、`status: incomplete`。`verify` 可以返回 `0`，因为候选文件本身有效，但它没有足够的测量证据。**不要把这个文件传给 `main.py`。** 正式测量时去掉 `--root`。

## 资源预算

[`ResourceGate`](function.py) 将登录和普通操作分开排队，执行备份、生成二维码或进行 Xray 自检时要为登录留出内存。缺少相应预算或内存压力过高时，面板会拒绝操作，不会为了腾出内存自动停止代理。仓库不提供通用预算值。

### 确认测量环境

[`resource_probe.py`](resource_probe.py) 只读采集 Linux 内存与 cgroup 信息。[`resource_benchmark.py`](resource_benchmark.py) 负责测量、校验和写入预算文件。先查看**当前进程**的环境和测量参数：

```bash
python resource_benchmark.py env
python resource_benchmark.py benchmark --help
```

`env` 不验证目标服务。正式测量需要无 Swap 的 Linux 环境、可读的 cgroup v2 `memory.peak`、可执行的 `/usr/bin/systemd-run` 和 `/usr/bin/systemctl`，以及创建、检查、停止独立 scope 的权限。先在目标机查服务实际使用的 cgroup：

```bash
systemctl show node-panel.service --property=ControlGroup --value
```

默认 `--service-cgroup` 为 `/system.slice/node-panel.service`。若实际值不同，请在下列命令中统一替换；服务不在 `system.slice` 时还需为 `benchmark` 指定相应的 `--slice`。**如果服务 cgroup 不存在，请先由管理员准备目标服务环境。** 测量工具不会创建目标服务，当前终端的 cgroup 也不能替代目标服务。

### 准备测量输入

完整预算需要 **14 项本机操作和 3 项外部安装操作**，每项至少 5 个有效样本，另有空闲基线。10 项认证操作使用临时认证库；另外 4 项需要在 `./measurements/capabilities.json` 中显式启用：

```json
{
  "xray-test": true,
  "qr": true,
  "diagnostics": true,
  "module-metadata": true
}
```

文件只接受内置操作名映射到 `true` 或 `{}`。启用后工具会执行实际操作：`xray-test` 使用 `/usr/local/bin/xray` 和 `/usr/local/etc/xray/config.json`；`qr` 还需能结合 `/etc/node-panel/panel-config.json` 识别出可分享的节点；`diagnostics` 和 `module-metadata` 需要联网。

`install-panel`、`install-xray`、`install-cloudflared` 各需一份在等价环境中采集的外部测量文档。`external` 只校验已有文档，不执行安装或生成样本。单独校验时必须显式提供服务 cgroup 才能验证等价性，例如：

```bash
python resource_benchmark.py external --document ./measurements/install-panel.json \
  --service-cgroup /system.slice/node-panel.service
```

检查输出中的 `verified` 和 `issues`。文档需包含操作名、测量环境、操作者、制品版本与摘要、逐次原始读数和完整性摘要，具体字段见 [`_validate_external()`](resource_benchmark.py)。

### 生成候选文件

将 `./measurements/` 替换为实际输入目录。默认输出目录 `/etc/node-panel` 必须已存在、允许运行用户写入，且路径不含符号链接。建议目录由运行用户或 root 持有，仅所有者可写。

```bash
python resource_benchmark.py benchmark \
  --service-cgroup /system.slice/node-panel.service \
  --capabilities ./measurements/capabilities.json \
  --external install-panel=./measurements/install-panel.json \
  --external install-xray=./measurements/install-xray.json \
  --external install-cloudflared=./measurements/install-cloudflared.json
```

每次本机测量使用独立的 scope，增量为同一窗口内的 `memory.peak - 操作前的 memory.current`。内核明确不支持重置时，使用该新 scope 的历史峰值，可能包含准备开销。重置失败、压力或 OOM 事件变化、无法确认 scope 已停止时，样本不计入有效预算。真实高峰即使被标为离群值也会保留。

先看 `benchmark` 的 JSON 报告，再决定下一步：

| 输出 | 下一步 |
| --- | --- |
| `candidate_written: false` | 查看 `issues` 中的路径、权限或写入错误。即使目标路径有文件，也不能认定它是本轮结果。 |
| `status: incomplete` | 查看 `operations` 中各项的 `status` 和 `reasons`，再核对 `cgroup_equivalence`、`rejection_reasons` 和 `issues`。补齐测量条件后重测。 |
| `candidate_written: true` 且 `status: complete` | 对输出的 `candidate_path` 执行 `verify`。下例使用默认路径。 |

完整预算还要求测量环境与服务等价，且 `reserve + 登录预算 + 最大普通操作预算 ≤ available_floor`。可用内存取主机 `MemAvailable` 和各有限额 cgroup 剩余空间的最小值，再受 200,000,000 字节应用上限约束。`available_floor` 还计入了实测波动。

### 校验与提交

```bash
python resource_benchmark.py verify --profile /etc/node-panel/resource-profile.candidate.json
```

**只有 `verify` 返回 `0` 且 `status` 为 `complete` 才继续。** 确认目标服务和路径后，首次写入正式预算可执行：

```bash
python resource_benchmark.py install --candidate /etc/node-panel/resource-profile.candidate.json \
  --profile /etc/node-panel/resource-profile.json --yes
```

这里的 `install` 只提交预算文件，会复核目标服务的环境指纹。若测量时使用了非默认的 `--service-cgroup`，提交时也要指定同一路径。替换已有的有效预算还需 `--force`，旧预算保存在同目录的 `resource-profile.json.bak` 中。`state: COMMITTED` 表示写入成功；`ABORTED` 时按 `reasons` 排查。

### 恢复预算写入

若返回 `COMMIT_UNCERTAIN`，暂停写入，保留正式文件、备份、`.pending`、`.uncertain` 及其临时文件，针对**正式路径**执行：

```bash
python resource_benchmark.py recheck --profile /etc/node-panel/resource-profile.json
```

`recheck` 核对日志和正式文件、备份文件的摘要。只有能确认事务结果并清除恢复标记时，才会返回 `released: true` 和 `outcome`。

- `COMMITTED`：新预算已提交，无需重复安装。
- `ABORTED`：本次未提交。尤其是首次安装中断后，要看 `formal_valid`，不能只凭 `recheck` 退出码判断已有预算可用。
- `uncertain: true`：仍无法确认。保留现场，检查 `marker`、`formal_issues` 和 `backup_issues`。`--force` 不能绕过恢复检查。
- `uncertain: false` 且 `released: false`：本次没有解除事务阻塞，正常重复检查也可能得到这一结果。用 `formal_valid` 确认正式预算文件是否有效。

## 启动双面板

准备好以下三项后，再在可信的本机终端执行示例：

1. **正式预算**：`--resource-profile` 指向已提交且运行用户可读的 JSON。`main.py` 在启动时读取 `profiles` 和 `reserve`，不会替你执行上述完整校验或事务恢复。更新预算后需重新启动面板进程才能加载新值。
2. **独立数据目录**：`--data` 用于保存认证和备份数据，由运行用户持有，权限 `0700`。首次运行可自动创建末级目录。不要复用旧面板的认证目录。
3. **可信 HTTPS 入口**：将外部请求转发到回环 HTTP 端口，保留外部 `Host` 和浏览器的 `Origin`。`--origin` 填实际 HTTPS 来源，不带路径或末尾斜杠。示例中的域名和端口需按部署替换。

在同一个 Bash 会话中设置公共参数：

```bash
panel_args=(
  --data "$HOME/.vps-monitor-lite"
  --resource-profile /etc/node-panel/resource-profile.json
  --bind 127.0.0.1 --port 8787
  --origin https://panel.example.com
)
```

首次使用时选择一种方式准备认证数据。已有数据的日常启动跳过这一步。

| 场景 | 命令 | 注意事项 |
| --- | --- | --- |
| 新建管理员 | `python main.py "${panel_args[@]}" --initialize` | 密码为 16 至 1024 个字符，最多 4096 字节。恢复密钥只显示一次，请单独保管。 |
| 从外部加密备份恢复 | `python main.py "${panel_args[@]}" --restore-fresh /path/to/backup` | 仅适用于空认证库，需输入独立备份密码，旧会话失效。 |

初始化或恢复成功后程序会退出。启动服务并通过配置的 HTTPS 地址访问 `/`：

```bash
python main.py "${panel_args[@]}"
```

登录后点击“切换到详细面板”，可在任一视图中设置默认面板。两个视图都在 `/`，无需另开端口或配置 `/panel` 路由。

### 可选服务与权限

上面的启动示例仅提供管理入口的基本参数。按实际部署决定是否启用以下功能：

| 功能 | 启用条件与限制 |
| --- | --- |
| Xray 节点与配置 | `xray` 需在面板进程的 `PATH` 中。仅当本进程确实是 Xray 配置的唯一写入者时，才加 `--single-writer` 启用后端。`--xray-config` 默认指向 `/usr/local/etc/xray/config.json`。 |
| 候选配置自检 | 还需 `systemd-run`、`systemctl`、管理员预建的 `--task-slice` 和实测的 `--task-memory-max`（字节）。该参数是隔离任务的内存上限，不能直接套用操作的增量预算。 |
| Cloudflared | `--cloud-config` 指向已有配置。Tunnel 和 DNS 由管理员维护；当前版本缺少可靠的启动验证，面板会拒绝开启 Cloudflared。 |
| 模块安装 | Xray 和 Cloudflared 使用管理员暂存的固定版本。点击“安装”查看版本及缺项，确认后才发布程序文件。WS、XHTTP、REALITY 共用一个 Xray。 |

#### 模块管理的受限安装

管理员先核对官方制品摘要，在隔离环境中核对程序版本，再将对应清单放入 `--resource-profile` 指定的运行配置顶层 `module_store`。该文件与暂存目录须归 root，组和其他用户不可写。清单包含：

- `directory`：独立的绝对路径。目录下放置 root 持有的只读普通文件 `xray.pkg` 和 `cloudflared.pkg`（0444，均为程序本体，Xray 需先从官方压缩包中提取）。子目录 `bin/` 由面板用户独占（0700），至少预留 150 MiB。不要用符号链接。
- `releases`：以 `xray`、`cloudflared` 为键。各项包含 `version`、当前架构的官方文件名 `asset`、官方制品的 `sha256`、暂存程序的字节数 `size` 和 `binary_sha256`。两项摘要均为 64 位小写十六进制，Cloudflared 的两项摘要相同。

除登录和保留量外，还需实测 `module-metadata` 及相应的 `install-xray` 或 `install-cloudflared` 预算。清单缺项不会回退到下载最新版。确认令牌限当前会话使用一次，120 秒有效；取消即作废。面板重新校验并发布到 `bin/`，不覆盖已有程序，不创建 systemd 单元、不改配置、不自动启动。程序已安装时，服务单元和配置仍可能缺失。

## 常见问题

| 现象 | 优先检查 |
| --- | --- |
| 通过反向代理打开失败，或登录请求被拒绝 | 浏览器是否使用 `--origin` 指定的 HTTPS 地址？代理转发的 `Host` 是否保留了外部主机名和非默认端口？POST 的 `Origin` 是否与配置完全一致？ |
| 详细面板没有节点卡片 | 先确认 Xray 后端已启用，再检查 VLESS 入站及公网地址、端口等元数据是否完整。能识别 WS、REALITY 或 XHTTP 入站不代表已验证端到端连通性。 |
| 测量时 `xray-test` 通过，面板里仍不能自检 | 基准工具在测量 scope 内直接运行 Xray，面板则需要独立的 systemd 任务。核对[可选服务与权限](#可选服务与权限)中的后端、任务参数和运行用户权限。 |
| 想修改面板管理端口 | 管理监听端口不能在线修改。调整启动参数 `--port` 和反向代理的上游端口后，重新启动面板。 |
| 操作被拒绝或提示繁忙 | 检查正式预算中是否包含 `login` 和当前操作，核对内存压力、可用余量和排队情况。预算通过校验后，运行时仍会实时检查内存。 |
| 旧版服务更新后无法启动 | 先看 systemd 的 `ExecStart`。运行 `panel.py` 的旧单元无法启动当前双面板，参阅[旧版部署维护](#旧版部署维护)。 |

## 验证范围

[Stage C 提交 `f1cf37a`](https://github.com/universeglitch/vps-monitor-lite/commit/f1cf37a6aa15bef18d385d59d59c0dcfc91d3a4f) 的 Python 全量回归在 Python 3.14.11 下普通模式和 `-O` 模式各执行 392 项，均通过，无跳过。测试覆盖资源采样、模拟 scope 生命周期、预算文件写入故障和临时目录中的跨进程恢复。浏览器测试和真实主机验收不计入该数字。

**200,000,000 字节内存、1 vCPU、无 Swap、1 GB 磁盘是目标环境。** 真实 VPS 上的 `memory.peak`、并发负载与 OOM、systemd scope 生命周期、Xray 自检与回滚、Cloudflared 共存及断电恢复仍待验收。双面板尚未完成与 V1 原始截图的视觉比对。

参阅 [V1 开发记录](V1_DEVELOPMENT.md)（双面板以文末整合更新为准）、[双面板隔离测试记录](tests/DUAL_PANEL_EVIDENCE.md) 和 [Stage C 交接记录](HANDOFF.md)。

## 旧版部署维护

本节适用于已使用旧版脚本部署的主机。先确认安装版本和服务入口：

| 文件 | 与当前双面板的兼容性 |
| --- | --- |
| [`install.sh`](install.sh) | 从 `main` 下载单个 `panel.py`，生成的服务仍直接运行该文件。 |
| [`update.sh`](update.sh) | 仍请求 `main/panel_dual.py`，当前仓库没有这个文件。 |
| [`node-panel.service`](node-panel.service) | 直接运行 `/opt/node-panel/panel.py`，缺少统一入口及必需参数。 |

不要用当前 `panel.py` 覆盖旧版独立服务。旧版安装中断时，先用匹配该部署的脚本执行 `bash install.sh --check`。仅当发现未完成或回滚失败的安装事务时，才在有 systemd 的主机上以 root 执行 `bash install.sh --recover`。这与[资源预算](#资源预算)的 `recheck` 处理的是不同事务。

<details>
<summary>旧版服务：重启、状态、日志、自动恢复与开机启动</summary>

### 1. 服务异常时如何手动恢复

如果发现某个服务停止或异常，可以单独重启对应服务，不需要重新运行安装脚本。

重启 Xray：

```bash
systemctl restart xray.service
```

重启 Python 面板：

```bash
systemctl restart node-panel.service
```

重启 Cloudflared（服务名称以实际安装为准）：

```bash
systemctl restart cloudflared.service
```

如果提示找不到 Cloudflared 服务，先检查：

```bash
systemctl list-units --all | grep -i cloudflared
```

### 2. 查看服务运行状态

分别检查：

```bash
systemctl status xray.service --no-pager -l
systemctl status node-panel.service --no-pager -l
systemctl status cloudflared.service --no-pager -l
```

也可以快速查看三个服务是否正在运行：

```bash
for s in xray node-panel cloudflared; do
  printf "%-16s " "$s"
  systemctl is-active "$s" 2>/dev/null || true
done
```

正常运行时应显示 xray active / node-panel active。Cloudflared 由用户自行管理。

### 3. 查看服务错误日志

查看最近 50 条日志：

```bash
journalctl -u xray -u node-panel -u cloudflared -n 50 --no-pager
```

实时跟踪某个服务：

```bash
journalctl -u xray -f
journalctl -u node-panel -f
journalctl -u cloudflared -f
```

如果服务启动失败，应先检查日志、确认原因后再处理，不要直接删除配置文件或重新安装。

### 4. 服务异常自动恢复（自愈）

Python 面板的 systemd 服务由安装脚本写入并已配置：

```ini
Restart=always
RestartSec=3
```

即面板进程异常退出后，systemd 会在 3 秒后自动重启。

Xray 的自动恢复通过 systemd drop-in 设置，不改写官方安装器生成的 xray.service：

```ini
# /etc/systemd/system/xray.service.d/90-restart-on-failure.conf
[Service]
Restart=on-failure
RestartSec=5s
```

查看各服务实际的 Restart 配置：

```bash
systemctl show xray -p Restart -p RestartUSec
systemctl show node-panel -p Restart -p RestartUSec
systemctl show cloudflared -p Restart -p RestartUSec
```

注意：安装脚本不会安装、修改或覆盖 Cloudflared 的任何配置，也不会为了设置 Restart 而覆盖用户已有的 systemd 自定义配置。不要对正在主动维护的服务随意执行 stop 或 disable。

### 5. 设置开机自动启动

检查服务是否已经启用：

```bash
systemctl is-enabled xray.service
systemctl is-enabled node-panel.service
systemctl is-enabled cloudflared.service
```

如需启用：

```bash
systemctl enable xray.service
systemctl enable node-panel.service
systemctl enable cloudflared.service
```

Cloudflared 如果不是通过 systemd 安装的，需要按照实际运行方式配置开机启动。

</details>

<details>
<summary>旧版安装：状态检查、事务备份、回滚与中断恢复</summary>

### 6. 安装状态检查：`bash install.sh --check`

`--check` 为只读模式，只做检查，不会生成密钥、创建目录、修改权限、重启服务或删除任何文件。

它会检查：

- 系统版本与 CPU 架构
- 是否检测到 systemd
- Xray 程序、Xray 配置（JSON 是否有效）、xray.service 单元及其运行/启用状态
- Python 面板程序、面板配置、node-panel.service 单元及其运行/启用状态
- auth.json 与 secret.key 是否存在及权限是否为 600
- Cloudflared 单元（仅查看，不属于本脚本管理范围）
- /var/backups/node-panel-install-* 下是否存在未完成或回滚失败的事务
- 是否残留临时文件（如 /run/node-panel-password.*、*.new 等）

运行：

```bash
bash install.sh --check
```

输出结论为以下之一：

- 未安装，可进行全新安装
- 已安装（完整），禁止重复安装
- 已安装，但服务当前异常
- 安装中断，存在未完成事务
- 自动回滚失败，需要人工处理
- 检测到不完整或不一致的部署状态

### 7. 安装事务备份目录内容

每次安装都会创建独立的事务目录：

```text
/var/backups/node-panel-install-<时间戳>.<随机值>/
```

目录权限为 700，内部包含：

```text
state.txt      事务状态文件（权限 600），字段包括：
               transaction_id, created_at, updated_at, status,
               current_stage, xray_was_active, xray_was_enabled,
               node_panel_was_active, node_panel_was_enabled,
               manifest_complete, hashes_complete
manifest.tsv   事务清单：每个被管理文件的“真实路径、备份相对路径、安装前是否存在、安装前指纹”
hashes.tsv     每个被管理文件的“安装后指纹”（用于判断目标是否被外部修改）
restore-journal.tsv  逐文件恢复日志（权限 600）：恢复动作与状态，使 --recover 可断点续跑
dirs.txt       本次安装新建的目录列表
meta.txt       记录 Xray 用户/用户组安装前是否存在
files/         被备份的文件副本
```

文件指纹覆盖文件类型、内容、权限、属主/属组与纳秒级修改时间（mtime）：

```text
FILE:<sha256>|perm=<p>|owner=<u>:<g>|mtime=<m>    普通文件
LINK:<目标>|perm=<p>|owner=<u>:<g>|mtime=<m>      符号链接（只校验链接自身，不跟随链接）
DIR:<内容摘要>|perm=<p>|owner=<u>:<g>|mtime=<m>   目录
SPECIAL:<类型>|perm=<p>|owner=<u>:<g>|mtime=<m>   FIFO/socket/设备等特殊类型（恢复时明确拒绝自动替换）
MISSING                                          路径不存在
```

为兼容不含 mtime 的历史事务，比较指纹时若任一方缺少 mtime 字段，则忽略 mtime、仅比较其余属性。

其中 manifest_complete 与 hashes_complete 是两个独立标记，含义不同，不能混用：

```text
manifest_complete=1   备份清单（含安装前指纹）已完整写入，可据以恢复
hashes_complete=1     所有受管文件的“安装后指纹”都已记录
```

安装中途被 SIGKILL / 断电时，通常 manifest_complete=1 而 hashes_complete=0：此时对“已改动但无安装后指纹”的文件，恢复会保守拒绝，绝不猜测其归属。

逐文件恢复日志 restore-journal.tsv 的每条记录包含：日志版本、源路径、恢复动作（RESTORE/REMOVE）、当前状态、安装前指纹、安装后指纹。状态取值：

```text
PENDING    尚未开始
INTENT     已持久化恢复意图，尚未确认完成
RESTORED   已成功恢复到安装前状态
REMOVED    原本不存在的文件已安全移除
```

恢复日志通过临时文件、原子替换、回读校验和目录同步写入。中断后仍需校验磁盘上的实际状态，真实断电恢复尚待验收。

status 取值：

```text
IN_PROGRESS            安装进行中，或安装中断后尚未记录后续状态
ROLLBACK_IN_PROGRESS   正在回滚
ROLLBACK_FAILED        回滚失败，需要人工处理（备份保留）
ROLLED_BACK            已成功回滚
COMMITTED              安装成功提交（之后不再自动回滚）
NOT_STARTED            保留状态
```

查看最新事务目录：

```bash
ls -ltd /var/backups/node-panel-install-* 2>/dev/null | head
```

### 8. 安装脚本中途退出后的处理

install.sh 具有安装事务备份和失败回滚机制，行为取决于退出方式：

- 情况 A：安装事务中某一步失败，脚本以错误码退出 → EXIT trap 尝试自动回滚，成功后写入 ROLLED_BACK。
- 情况 B：收到 Ctrl+C（SIGINT）或 SIGTERM → 尽力自动回滚（这两个信号可被捕获）。
- 情况 C：SIGKILL、断电或系统崩溃 → Shell 无法捕获，事务可能停在 IN_PROGRESS 或 ROLLBACK_IN_PROGRESS 等状态。

无论哪种情况，都必须先人工检查，不要假设脚本已经完成回滚，也不要直接删除文件。

检查步骤：

```bash
bash install.sh --check

ls -l /usr/local/etc/xray/config.json
ls -l /usr/local/bin/xray
ls -l /opt/node-panel/panel.py
ls -l /etc/node-panel/
systemctl status xray node-panel --no-pager
```

如果 `--check` 提示“安装中断，存在未完成事务”或“自动回滚失败，需要人工处理”，请使用下一节的 `--recover` 进行恢复，恢复完成前不要重新安装。

### 9. 中断事务恢复：`bash install.sh --recover`

`--recover` 可以在新 Shell 中独立运行，依据磁盘上的事务状态、备份、清单、指纹和逐文件恢复日志判断进度。

运行：

```bash
bash install.sh --check     # 先检查，确认存在未完成事务
bash install.sh --recover   # 再恢复
```

`--recover` 会：

- 扫描 /var/backups/node-panel-install-*，列出状态为 IN_PROGRESS / ROLLBACK_IN_PROGRESS / ROLLBACK_FAILED 的事务，并显示创建时间、失败阶段、备份目录
- 校验备份完整性：逐项核对每个备份的类型、内容、权限、属主/属组与清单记录的安装前指纹是否一致（不只是判断“文件是否存在”）；任何一项损坏都会拒绝恢复，并明确报告是哪一个备份损坏
- 恢复前先校验清单与恢复日志：核对 manifest.tsv 与 hashes.tsv 的字段数量、路径去重、路径合法性与指纹格式，并逐条校验 restore-journal.tsv（必须恰好六列、版本合法、路径不重复、动作只能是 RESTORE/REMOVE、状态合法、RESTORE/REMOVE 与清单中安装前是否存在一致、pre 指纹与清单一致、post 指纹与 hashes.tsv 一致）；只要发现日志被损坏、截断或字段不完整，一律拒绝恢复，绝不猜测文件状态
- 列出安装前服务状态，供你确认
- 需要你选择事务编号并显式输入 yes 确认后才执行
- 按该事务的清单恢复文件；只恢复清单中记录的文件，只删除清单中记录为“安装前不存在”的文件，并保留权限、属主、时间戳、符号链接属性
- 每个文件先写入并持久化恢复意图（INTENT），再以“同文件系统临时文件 + 原子替换”的方式还原，绝不把备份直接复制到正式路径（避免中断留下半截文件）；符号链接按链接本身还原，不跟随链接覆盖
- 恢复服务的启用/运行状态（依据 state.txt 记录），只涉及本事务管理的 Xray 与 node-panel，不触碰 Cloudflared
- 在覆盖某个服务的配置文件之前，先停止对应服务：若 systemctl stop 失败、停止后服务仍处于 active 状态、或安装前未启用而 disable 失败，都会立即中止文件恢复，绝不在服务运行时覆盖其配置
- 校验恢复结果，成功后写入 ROLLED_BACK，失败则写入 ROLLBACK_FAILED 并保留全部备份；最终状态（ROLLED_BACK / ROLLBACK_FAILED）写入或回读校验失败时，不会报告“回滚成功”，而是以非零退出并明确提示状态持久化失败

恢复支持断点续跑：`--recover` 执行到一半再次被 SIGKILL / 断电时，下一次执行会依据持久化的 restore-journal.tsv 判断每个文件的进度，而不是只看 hashes.tsv：

- 已标记 RESTORED 的文件，只要当前确实等于安装前指纹，就跳过（不会因为“不再是安装后状态”而被误判为外部修改）
- 已标记 REMOVED 的文件，只要目标确实不存在，就跳过
- 处于 INTENT 的文件：若当前已等于安装前指纹，说明上次原子替换其实已完成，仅补记 RESTORED；若当前仍等于安装后指纹，则可安全重试
- 与安装前、安装后指纹都不一致，或缺安装后指纹又与安装前不一致，一律保守拒绝，绝不覆盖

关键持久化（写入状态文件、恢复日志、指纹记录、fsync）一旦失败会立即中止后续危险操作，不会静默忽略，也不会误报恢复成功。

恢复原则：

- 不会影响 Cloudflared
- 不会删除任何备份目录
- 不是通过 rm -rf 实现
- 如果备份不完整、备份内容与安装前指纹不一致、状态文件损坏或清单与目标不匹配，会停止并提示人工处理，不会猜测或强制恢复

### 10. 为什么第二次运行安装脚本会提示已有文件？

这是安装脚本的覆盖保护机制。脚本会检查以下项目：

```text
/usr/local/bin/xray
/usr/local/etc/xray/config.json
/opt/node-panel/panel.py
/etc/node-panel/（auth.json、secret.key、panel-config.json）
/etc/systemd/system/xray.service 与 xray.service.d
/etc/systemd/system/node-panel.service
Xray 用户和用户组
正在运行的 Xray 进程
```

只要检测到其中任意安装痕迹，就会停止安装，以免覆盖已有节点、密钥、账号或配置。脚本会把结果分类为：

- A. 完整安装 —— 已存在完整的部署，禁止重复安装
- B. 部分安装 —— 存在部分安装文件，可能上次中断，请先用 --check / --recover
- C. 残留文件 —— 只有孤立的程序/服务/用户等痕迹且缺少配置，脚本不会自动删除
- D. 未知部署 —— 无法明确归类，为保守起见停止安装，请人工确认

注意：Cloudflared 属于用户外部服务，其缺失或存在都不会被判定为 Xray 安装失败。“文件存在”不等于“可以删除”，也不等于“可以覆盖”。

### 11. 安全恢复和重新安装原则

- 情况 A：自动回滚成功（state.txt 为 ROLLED_BACK）→ 核对服务和文件是否已恢复到安装前状态，重新安装前确认脚本与面板版本匹配。
- 情况 B：自动回滚失败（state.txt 为 ROLLBACK_FAILED）→ 先保留备份目录，用 --recover 查看，必要时人工核对，确认恢复后再重新运行。
- 情况 C：强制终止或断电（state.txt 停留在 IN_PROGRESS）→ 先执行 --check，再执行 --recover，不要直接删除文件。

不要为绕过覆盖保护而删除 `/usr/local/etc/xray`、`/etc/node-panel` 或 `/opt/node-panel`。这些目录可能包含正在使用的节点配置、面板认证信息和密钥。

### 旧版部署凭据

本仓库仅包含程序与模板（panel.py、node-panel.service 等），**不携带任何凭据**：

- 不含 auth.json（登录凭据）
- 不含 secret.key（会话密钥）
- 不含 Xray 配置
- 不含 Cloudflare Tunnel 凭据

因此已有登录凭据与会话无法从本仓库恢复；这些文件由部署时生成，请自行妥善保管。

</details>

<details>
<summary>更早的安装脚本归档</summary>

以下文件仅供历史查阅。文件名中的哈希是 Git Blob SHA，不是文件 SHA256。

| 原路径 | 归档路径 |
| --- | --- |
| `install-dual.sh` | [`old_version/install-dual-81bbe73b7803b77281a35e9d5679ae0676edbc0d.sh`](old_version/install-dual-81bbe73b7803b77281a35e9d5679ae0676edbc0d.sh) |
| `install-dual.bak` | [`old_version/install-dual-36c1cc4e34413a46008ca4a1918147cd37bde4aa.bak`](old_version/install-dual-36c1cc4e34413a46008ca4a1918147cd37bde4aa.bak) |

</details>

## 历史验收记录

以下记录仅适用于提交 `475f019c04249170cf421e968d6219e2e1292933` 中的旧版 `install.sh`。外部 Box 报告使用模拟环境，Podman 容器只做了安装前检查。两者均未验证当前双面板的部署流程。

<details>
<summary>固定版本、外部 Box 报告、Podman 检查与旧版待验收清单</summary>

### 1. 固定版本、静态检查与新机器检查

目标 commit：

```text
475f019c04249170cf421e968d6219e2e1292933
```

`install.sh` SHA256：

```text
6e9681bed20d692f778b7ec0841fb7ebac96501a213dcf0ea7a0d13892531a45
```

以下三个文件均已通过逐文件 `bash -n` 语法检查：

- `install.sh`
- `tests/run-recovery-tests.sh`
- `tests/recovery-boundary-tests.sh`

检查命令：

```bash
for f in install.sh tests/run-recovery-tests.sh tests/recovery-boundary-tests.sh; do
  echo "检查：$f"
  bash -n "$f" || exit 1
done
```

完整输出为：

```text
检查：install.sh
检查：tests/run-recovery-tests.sh
检查：tests/recovery-boundary-tests.sh
```

语法检查退出码为 `0`。这是静态语法检查，不等于真实 VPS 安装或恢复验收。

根据用户提供的新机器实际检查记录，已完成以下检查；环境细节见下方 Podman 记录：

- `--help` 正常。
- `--check` 正常，能识别 Debian 13 x86_64 和 systemd。
- 能识别 Xray、面板及 Cloudflared 均未安装。
- 能扫描事务目录并报告无未完成事务。
- 最终判断为“未安装，可进行全新安装”。
- 检查时没有发现事务备份目录。
- 已核对代码路径：`--check` 在正常安装锁获取之前执行检查并直接退出。

以上只记录检查结果和代码路径核对结论，**不表示整个系统绝对零写入已经得到证明**。

### 2. 外部 Box 隔离测试报告

报告固定在上述目标 HEAD 执行，统计如下：

| 环境 | PASS 断言 | FAIL 断言 | SKIP |
| --- | ---: | ---: | ---: |
| 普通用户 | 660 | 0 | 2 |
| root mock | 666 | 0 | 0 |

普通用户的两个 SKIP 为需要 root 权限的测试（T0、T4）；root mock 运行没有 SKIP。**660 和 666 是 PASS 断言数量，不是测试用例数量。**

T33–T43 边界测试在普通用户和 root 两种身份下均执行，报告覆盖：

- 服务缺失时的状态恢复和安装前服务状态保护。
- 文件恢复失败时阻断服务启动。
- daemon-reload 失败时阻断服务启动。
- enabled 状态恢复失败时阻断服务启动。
- `ROLLBACK_IN_PROGRESS` 事务状态写入失败保护。
- `meta.txt`、`state.txt` 元数据和服务状态字段损坏保护。
- `manifest.tsv`、`hashes.tsv` 的格式、末行截断及换行边界。
- Xray 启动成功但 Panel 启动失败时，整体返回失败而不误报回滚成功。
- 拒绝 `SERVICE` journal action。
- 同一路径多条合法 `post` 记录仍以最后一条为准。

**来源与限制：** 以上数据来自外部 Box 隔离测试报告，未独立复核原始日志。测试使用临时目录和 mock，不涉及真实 systemd、真实账户管理或物理断电。

外部报告给出的日志位置为 Box 内的 `/workspace/validation/final-evidence.J9pPIS/`，包括 `user-full.plain.log`、`root-full.plain.log`、实际命令及版本核对记录。这些是外部环境路径，不是仓库附件或保证长期可访问的证据存档。

### 3. Podman 容器实际检查记录

日期：**2026-11-08**。以下为用户提供的容器实际检查记录，未独立复现。

| 检查项 | 实际记录 |
| --- | --- |
| `systemd-detect-virt` | `podman` |
| PID 1 | `systemd` |
| `systemctl is-system-running` | `running` |
| 运行服务 | SSH、systemd-journald |
| 根文件系统 | `overlay` |
| cgroup `memory.max` | `134217728` |
| cgroup `memory.swap.max` | `134217728` |
| 内存限制 | 128 MiB |
| Debian | 13.7 |
| 内核 | `6.12.41+deb13-amd64` |

该容器已完成：

- `--help`。
- `--check`。
- 脚本 SHA256 核对。

**没有执行正式安装。** 虽然容器内部运行 systemd，但 Podman 容器不等同完整 VM 或独立 VPS；`overlay` 文件系统和 128 MiB 内存限制也使其不能代表真实安装、磁盘持久化及异常断电验收。

### 4. 后续待验收清单

以下项目全部为**未验收**。不得使用 mock 通过结果替代真实环境验收，也不能根据上面的检查输出推断这些项目已经通过。

#### A. 完整安装——未验收

在完整 Debian 13 VM 或独立 VPS 上验证：

- [ ] 全新安装。
- [ ] Xray 实际安装及配置测试。
- [ ] Xray systemd 服务的 active/enabled 状态。
- [ ] node-panel 实际启动。
- [ ] `/usage` 返回 HTTP 200。
- [ ] WS 和 REALITY（启用时）端口监听。
- [ ] `auth.json` 内容结构、非空、属主和 `600` 权限；`secret.key` 的预期密钥格式/长度、非空、属主和 `600` 权限。
- [ ] 事务最终状态为 `COMMITTED`。
- [ ] 安装完成后重新运行 `--check`，记录实际结果。

#### B. 真实 systemd 回滚——未验收

在具有可恢复快照的环境中验证：

- [ ] 真实 EXIT trap 回滚。
- [ ] 文件和目录恢复。
- [ ] Xray 用户和组恢复。
- [ ] 服务 active/enabled 状态恢复。
- [ ] stop、disable、daemon-reload、start 等操作失败时，危险恢复步骤是否被阻断。
- [ ] Xray 启动成功但 Panel 启动失败时的真实回滚。

#### C. SIGINT / SIGTERM / SIGKILL 恢复——未验收

在可回滚快照环境中分别测试：

- [ ] SIGINT。
- [ ] SIGTERM。
- [ ] 不同安装阶段 SIGKILL。
- [ ] 新 Shell 执行 `--recover`。
- [ ] 恢复过程中再次 SIGKILL。
- [ ] 恢复中断后能否安全断点续跑。
- [ ] 核对实际结果对应的最终状态 `ROLLED_BACK` 或 `ROLLBACK_FAILED`，并核对文件、账户和服务结果。

不能只根据进程退出码判断恢复成功。

#### D. 真实磁盘持久化和异常重启——未验收

在支持快照和控制台恢复的测试 VM 中验证：

- [ ] 事务状态持久化。
- [ ] journal 持久化。
- [ ] 文件指纹持久化。
- [ ] fsync 实际行为。
- [ ] 受控重启或异常断电后，`--check` 能否发现未完成事务。
- [ ] `--recover` 能否安全恢复并避免覆盖外部修改。

**mock 的 fsync 替身不构成真实磁盘持久化证据。**

#### E. Cloudflared 共存保护——未验收

当前测试容器没有 Cloudflared，因此此项尚未验收。后续在测试 VM 中依次执行：

1. 预先安装并运行 Cloudflared。
2. 记录配置、进程、服务状态和文件指纹。
3. 执行正常安装。
4. 执行失败回滚。
5. 执行恢复。
6. 检查 Cloudflared 配置、进程、服务状态和相关文件是否完全未被修改、停止、重启或删除。

- [ ] 完成上述全部步骤，保存前后对照和日志。

#### F. 发行版与资源边界——未验收

- [ ] 在完整 Debian 13 环境重新验收。
- [ ] 评估低内存机器的安装行为。
- [ ] 记录内存峰值、OOM 和失败回滚情况。
- [ ] 补充 ShellCheck 静态检查；当前尚未执行。

### 5. PANEL_URL 的版本固定问题

该历史版本 `install.sh` 的 `PANEL_URL` 指向 GitHub 的 `main` 分支，而不是固定提交。根据当时的核对记录，目标提交与当时 `main`（`362266e46b06417108195c0569447e5431289861`）中的 `panel_dual.py` Blob SHA 相同：

```text
45be400e2e0cc1716b7fa99506c3868bd854498a
```

该比对只对当时的文件有效。当前 `install.sh` 请求的是 `main/panel.py`，不能沿用这条历史哈希验证。

### 6. 后续真实验收记录规范

每次真实验收至少记录：

- 日期。
- 机器类型（完整 VM / 独立 VPS / 容器）。
- 发行版和版本。
- 内存限制。
- 目标 commit SHA。
- 脚本 SHA256。
- 执行命令。
- 实际输出和完整日志。
- 事务最终状态。
- 快照编号。

未执行项目保持“未验收”；失败项目必须记录原因和日志，不允许用 mock 通过结果替代真实环境验收。

</details>
