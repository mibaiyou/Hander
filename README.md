# Hander

[下载 v0.1.0 试用版](https://github.com/mibaiyou/Hander/releases/tag/v0.1.0) · [反馈问题](https://github.com/mibaiyou/Hander/issues) · [GPL-3.0-only](LICENSE)

本地 Git 项目的交接、复验与文件历史。切换智能体时可以看到上一个版本、还没解决的问题、验证依据以及哪些要求要保留。历史保存在本机，无需模型 API 或云端账号。使用 Python 3.11+、Git 和 Python 标准库，主要在 Windows 测试。

## 第一次使用

解压到长期保留的目录。在包含 hander.py 的目录打开 PowerShell，先用一个空的练习项目体验。下面的练习只登记临时项目，不装客户端钩子。

```powershell
$hander = (Resolve-Path .\hander.py).Path
$demo = Join-Path ([IO.Path]::GetTempPath()) ("hander-" + [guid]::NewGuid())
git init --quiet "$demo"
python "$hander" --project "$demo" init --enable
Set-Content -LiteralPath "$demo\example.txt" -Value 'First draft' -Encoding utf8
python "$hander" --project "$demo" save --summary "已写初稿，待复核" --finish
python "$hander" --project "$demo" peek
python "$hander" --project "$demo" ui
```

浏览器打开时间线后，终端按 Ctrl+C 结束本次界面服务。想试两款客户端接力，可另用 `tools\New-Demo.ps1 -Destination <不存在的新目录>` 建立包含项目钩子的演示。

### 安装 Skill

按使用的客户端任选，两个都用就各执行一次。安装器把实际启动路径写入用户级 Skill。源码目录保留通用版本。

```powershell
python tools/install_skill.py --client codex
python tools/install_skill.py --client antigravity
```

如果技能发现目录不同，用 `--dest "技能父目录"` 指定。已有不同版本时先备份，明确更新再加 `--update`。移动工具后要重新生成 Skill 和项目钩子。请审阅原项目配置，若旧 t3.json 菜单仍指向旧位置，先区分自定义脚本再处理同名项。

### 接入自己的 Git 项目

在 Hander 目录取得上面的 $hander 绝对路径后，将终端切换到目标项目。先检查 .gitignore 排除了凭据、大型素材和私人数据。默认状态目录位于系统用户数据区，使用 HANDER_STATE 或 init --state 指定其他目录时，放在工作区之外。

```powershell
python "$hander" init --install --enable
python "$hander" peek
```

安装会合并本项目的 .codex/hooks.json、.agents/hooks.json 和 t3.json。审核并信任需要的钩子，必要时重新打开会话。生成的 .hander/ 含本机项目标识和交接信息，钩子含本机路径，建议本地排除。若打算只用 CLI，可省略 --install 并用 save 或 verify。主动的 handoff-save 会安装或更新钩子。

## 按任务选择交接方式

- 简单改动。对智能体说“做好交接”，只写改动、实际验证和下一步。若说“只留检查点，还要继续”，已领取的路线仍由当前会话持有。
- 长期协作。说“把未通过的 R1 留给下一位，附验收依据”。问题按编号更新，保留证据、风险和明确的项目约束。短简报优先列出失败和部分解决的三项，旧结论从历史查看。大仓库的一行改动仍可用简报。复杂程度按未结项、长期约束、复验、关联、风险或本轮至少 8 个文件变化判断。该阈值只影响摘要长度。
- 查询。单项目 `peek`，多项目 `workspace`，问题清单 `issues`，按需附加 --json。只读查询不执行完成事件补存，不创建节点，不改变持有者。旧节点没有结构化问题时会显示“未登记问题”。没有登记不表示零缺陷。
- 复验。在已接入的客户端里，消息开头用 `[hander:read]` 只读，或 `[hander:review]` 请求复验。前缀仅在本次请求生效，避免领取开发者的路线。它不能限制其他程序或代替文件权限。只有明确记录复验才用 review。

### 命令示例

在目标项目运行。已被钩子登记的会话应沿用注入命令中的 --owner 和 --event，以下手动示例假定路线空闲。

```powershell
python "$hander" handoff-save --summary "修复预设切换，实机待验" --check tested --proof "通过 12 项单测" --issue R1 live "换图后确认预设重置" --rule original "原件保持只读"
$version = (python "$hander" peek --json | ConvertFrom-Json).node
python "$hander" review --node $version --by "QA" --summary "切换第二张后状态残留" --check failed --proof "重开后重复两次" --issue R1 failed "第二张沿用旧选区"
python "$hander" issues --history R1
python "$hander" peek --full
python "$hander" --project .. workspace
```

上面的验证内容只演示语法，实际使用请写真实结果。handoff-save 默认交出路线，--keep-working 仅保留已有占用。为兼容脚本，标准输出仍为节点 ID，回执写入标准错误流，--json 则统一返回结构化结果。--require-file docs/notes.md 检查指定文件是否实际进入快照，缺失时中止交接。

review 会把验收说明和问题更新写入独立节点，沿用所指节点的文件清单，更新生成的交接页。不会采集开发者正在编辑的文件或释放其路线。请先在相同版本的副本上复验。只接受当前完整节点 ID，已换版须重新核对。--proof 为文字依据，--by 为记录者自报。结论仅覆盖本次验证范围，用户确认须有用户明确反馈。

| 目标 | 选项 |
|---|---|
| 查问题或追溯 | `issues` 默认未结，`issues --all` 含已结，`issues --history R1` 沿当前来源追溯。回退走恢复源，分叉和导出保留对应节点的状态 |
| 更新问题 | `--issue ID 状态 "说明"` 可重复。开发状态 open、implemented、tested、live、partial、failed。review 可登记 passed 或 confirmed，关闭后可再次 failed 重开。--check 单独标记当次整体结论，不自动关闭单项 |
| 跨项目验收 | `--related "目录名" 完整节点ID` 可重复，--unlink 取消。workspace 看当前层和直接子项目，同页对照关联节点是否变更。默认 12 个项目，--offset 和 --limit 翻页。关联仅作指引，不跨库写入或打包 |
| 约束与待办 | `--rule 编号 "要求"` 更新，--forget-rule 编号取消。--next、--risk、--proof 写当前任务的后续、风险和依据 |
| 详细资料 | peek --full 显示本路线近期历史和当前明细，show 节点ID 查看原始节点。handoff、status 和时间线会尝试核对中断恢复，纯查询使用 peek |

## 记录与恢复

默认 init 是只聊天，on 开启记录。仅在没有登记的 Git 项目首次明确 handoff-save 时自动开启。关闭过的项目需要明确重新启用。接手或查询状态时，只有原会话、轮次和完成记录吻合才尝试自动补存。中断、后台工作或证据不足时保留占用。旧会话已停时可以从时间线处理。

| 操作 | 命令或界面入口 |
| --- | --- |
| 看交接与当前持有者 | `handoff` 或 `status` |
| 手动保存完成的任务或研究发现 | `save --summary "已改内容、验证结果及下一步"`。工作和后台写入都已结束时，可用 `--finish` 保存并交给下一位。 |
| 记录实际测试结果 | `verify -- python -m unittest`。保存退出码和输出，文件变化时提示版本待确认。命令执行会继承当前终端环境。 |
| 给当前文件状态附一份现有产物 | `attach .\screenshot.png --label "调整后的页面"`。`evidence 节点ID 0 --output .\copied.png` 可取回原文件。 |
| 从历史点开始新路线 | 在时间线选择节点，点 **从此处试新方向**。也可用 `fork 节点ID ../my-new-route --name "备选方案" --install`。打开新目录时按客户端要求审核钩子。 |
| 原地回退 | 先用 `restore 节点ID` 看文件清单，确认后加 `--apply`。当前工作区先保存为救援点。 |
| 临时停止项目记录 | `off` 或页面上的 **关闭项目记录**。继续时用 `on`。 |
| 成果已写入文件，交接保存失败 | 在历史页展开 **恢复中断的交接**，确认旧会话和后台任务已停止，点 **补存成果并交接**。也可运行 `recover --confirmed-idle`。遇到 Git 所有权错误，确认目录可信后先在同一页授权，或在项目下运行 `trust-git`。授权仅用于当前 Hander 路线的 Git 调用。 |
| 仅释放已经停止的会话占用 | 在历史页选 **仅释放占用**，或执行 `release --confirmed-idle`。 |
| 停用接入 | `uninstall` 关闭项目记录并移除本工具的钩子和菜单项。已有历史可通过 `ui` 查看。 |

记录开启且某个会话已经领取写入权时，智能体可从注入的交接中取得带当前会话标识的保存命令。需要接手时先让上一位完成本轮，或从稳定节点开独立工作目录。

## NAS 和出门包

在能访问映射盘的 Windows 用户会话运行。例如在项目终端运行以下命令。

```powershell
python "$hander" nas "已存在的归档目录"
python "$hander" archive --evict --keep 5
```

归档目录应先存在。命令归档并核对后，释放超出所留近期节点和各路线最新节点的本地内容。项目离开 NAS 仍可用本地缓存。需要以前归档的文件时会提示连接归档位置。也可以通过页面执行这些命令。

出门前用时间线导出或运行 `export 节点ID ./trip.zip`。在另一台机上执行 `python "$hander" import ./trip.zip ./trip-project --name "外出" --install`。这个目录会从选中节点恢复，然后可用 `on` 开始记录。返回时导出外出路线最新节点，导入到另一个空目录即可并入原项目的历史视图。同名代码文件的两条路线分别保留。

## 记录范围

- 工作轮保存文件变化及能取得的当轮用户任务摘要。只聊天留在客户端。无文件改动的研究结论用“请保存阶段结论”或 `save`。阶段已有同版本验证结果时，轮末可以复用该节点。
- 文件覆盖 Git 已跟踪和未忽略的普通文件。排除 AGENT_HANDOFF.md、.hander/、.codex/hooks.json、.agents/hooks.json 和 t3.json。暂存区在保存时不受影响。分支和恢复重建的是可见文件内容，暂存/未暂存的划分、数据库、进程及索引外的忽略文件各自管理。符号链接、子模块和冲突文件需要先处理。
- 外出包携带项目历史和普通文件，不携带厂商完整聊天、Git 原始提交图和外部大数据。对应 Git 基础提交仍作为节点来源显示。验证能否真正复现还取决于依赖和运行环境。
- 写入权适用于已装钩子的受管会话。普通终端、手动编辑及后台程序可直接修改项目。交接前先确认手工改动和未退出的程序。

## 本地验证和共享

在 Hander 源码根目录执行。测试使用隔离目录里的 Git、Python 子进程、本地 HTTP 以及两种客户端的模拟钩子事件。真实客户端触发需分别在自己的环境确认。上下文基准默认只测字符和字节，快照基准测首次和五次热运行中位数。

```powershell
python -B -m unittest discover -s tests -v
python -B tools/benchmark_capture.py
python -B tools/benchmark_context.py
python -B tools/package_source.py dist/Hander-source.zip
```

分享程序时使用源码包。打包脚本仅包含列明的代码、文档、Skill 和测试，拒绝覆盖已有压缩包。自己的改动仍需在公开前检查。出门包可能含用户请求、源码和验证日志，不能用作公开发行包。

## 许可证

Copyright (C) 2026 mibaiyou

本项目依照 [GNU 通用公共许可证第 3 版](LICENSE)（GPL-3.0-only）发布，按现状提供，不作担保。
