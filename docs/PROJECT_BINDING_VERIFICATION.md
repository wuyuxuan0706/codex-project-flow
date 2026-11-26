# 项目身份恢复 R1 实施与验证

## 2026-11-15 同目录重绑定补充复核

本轮用户再次要求为 codex-project-flow 增加同目录项目 ID 重绑定，并以 PLCForceSensor 为场景。只读查证发现现有未提交源码已包含经批准的 R1 实现，故复用现有迁移器，没有另写全局 ID 替换或第二套迁移代码。原生历史已核实本报告下述 R1 正文与用户“批准”消息；三份生产代码 SHA-256 与下述 checked 构建记录一致。

本轮在 Windows 隔离夹具重新运行实际源码：`tests/test-project-binding.py` 共 23 项，22 通过、1 项 POSIX inode 场景跳过；`tests/test-binding-engines.py` 共 13 项，10 通过、3 项真实 POSIX inode 场景跳过，PowerShell 与 Git Bash 入口均覆盖。未重跑完整回归，Git Bash 结果不代表 Linux 实测。两名独立只读审查者分别核对当前结构化字段迁移、历史身份桥和事务恢复机制，未确认现有 R1 范围内必须修复的阻断项。

原生当前项目查询确认 `F:/Workplace/PLC/PLCForceSensor` 唯一绑定新 ID `3e696172-a604-49bd-9e59-b7a213b66fb2`，本地 hub/planning 仍为旧 ID `fcbf866b-9335-4002-a506-009792aca618`。原中枢 `01a1a5a1-9249-7c81-8959-39aa68aa4597`、规划 `01a15dd8-8316-7ac2-8948-ddc640fd796f` 的登记仅作只读核对，没有迁移、升级、唤醒或归档该项目聊天；当前未见 binding 索引或 journal。本轮没有重装插件缓存；已安装 0.17.0 helper 未包含 `project-binding-*` 命令，因此源码已有能力不能当作安装版本已具备。

迁移本身保留原中枢与规划线程，只改变 hub/planning/resume 顶层当前项目 ID；计划、状态、设计、批准正文及历史创建键不在迁移写集合。若另行执行普通工作流升级，该操作包含独立的中枢刷新，不能将其混入“仅重绑定、保留原中枢”的目标。多文件通过统一锁、pending journal 和逐文件 before/after CAS 提供逻辑原子性；失败恢复为同 migrationId/owner 前向完成，第三方改动停止，不宣称自动 rollback 或已验证真实断电耐久性。

## 范围与批准

本轮修复同一路径保存项目被重新添加后，本地登记仍使用旧项目 ID 的恢复缺口。批准正文在 `docs/approvals/PROJECT_BINDING_R1.md`，批准记录在 `docs/approvals/project-binding-r1.json`。用户批准原文为“批准”，原生消息 ID 为 `01a1afcd-c34d-7803-873a-926fc62f9150`；执行请求 `0a0718cd-e788-426c-b92b-eb126b15716a`，执行聊天 `01a1afbd-a911-7742-a3bd-e5b8061c835d`。源码已有未提交修改保持原状，没有提交、推送、发布或手改插件缓存。

## 文档—代码—验证对照

| 约定 | 实际代码证据 | 本轮验证及判定 |
| --- | --- | --- |
| A01、I01～I03 | `project-memory.py` 的 `_binding_read`、`_binding_plan`、`_binding_apply`、`_binding_resume` 及 CLI | 核心23项中22通过、1真实POSIX竞争场景在Windows跳过；CLI、只读计划、CAS、幂等、逐登记替换与发布阶段恢复均有测试 |
| L01 | `_binding_registry`、`_binding_historical_rotation`；迁移当前登记仅改顶层项目ID | 多代续接、第二次迁移、新代次、queued解析、真实线程伪造拒绝、scope/approval/evidence保留通过 |
| L02、A02 | helper `_locked`、`_binding_bootstrap`、journal自身CAS；两引擎入口及事务锁 | Windows双锁及争锁通过；两端入口13项中10通过、3真实POSIX inode机制在Windows跳过；缺失锁临时生命周期、已有锁保留、默认cwd和probe管道兼容通过 |
| L03 | 不可变历史record及独立原始upgrade-hub归档 | CRLF原字节保留、未完成旧意图阻塞、归档损坏拒绝通过 |
| L04 | 限定登记写集合及旧意图迁移后新refresh串联 | 夹具串联及真实项目迁移、0.17.0部署、唯一中枢CAS/退休/规划重绑定/释放已完成，原计划哈希保持 |
| A03 | 协调协议、升级技能、manager技能、测试driver | 两份技能格式校验、8份修改文档标题层级及围栏、差异格式检查通过；完整套件结果在下节单列 |

## 隔离端到端证据

最终修复构建为 `C:/Temp/codex-binding-r1-checked-p1kgm9x3/plugin`，原始文件清单在父目录 `snapshot.json`。该构建与完成Windows回归及串联验证的 `C:/Temp/codex-binding-r1-final-nexjuiux/plugin` 的生产代码、核心/入口专项及Windows driver逐字节相同；新增只读争锁期待与兼容说明在checked构建完整GitBash套件核验。helper SHA256 为 `19330013d1fef2ebfd8a6f6ef081bcdfeaa677d424ff07a81a35eb3c4bc918aa`，PowerShell 为 `5a096f85697735600497330b515a606a4b7eab3290d4b04d51a953f1aa478c8f`，POSIX 为 `bc0b9847751978abfbae499302945e7008144b2e4c4e82df85209c107a47a3d9`。

`C:/Temp/codex-binding-r1-final-nexjuiux/verify-chain.py` 使用认证0.14.0基线构造独立夹具，不使用真实聊天身份或伪称原生证据。流程为身份迁移及幂等重试、正式引擎升级、运行时validator、部署后helper建立唯一新refresh意图及重复恢复。结果在同目录 `chain-result.json` 与 `chain.log`：APPLIED事务 `20261106T080508Z-1272-9eb5c92f`，manifest=0.17.0，计划/状态字节、规划真实身份/token、旧complete意图原字节及历史链保留。首次refresh为create，重复为同一token的recover。该结果不包含原生聊天创建、置顶、退休或工控机操作。

## 整体回归状态

- 原有项目记忆22项（1符号链接权限跳过）、恢复登记25项（1同类跳过）、中枢交接6项、模型默认5项及两端包专项各12项在本轮早期检查通过；后续源码改动的最终整体验证仍单独核对。
- 首轮完整PowerShell回归发现probe success pipeline兼容问题及只读校验残留锁问题，均已修复并新增专项，不改旧断言掩盖失败。
- 旧GitBash套件要求活跃写锁期间plan/validate/dry-run成功。R1 A02统一串行保护有意改为busy，现改为持锁拒绝、业务字节及锁身份零变化、释放后成功且原锁字节保留的更强断言。运维说明明确此兼容变化；并非放宽安全校验。
- 最终生产代码完整Windows套件退出0，明确输出 `All PowerShell regression tests passed.`；日志 `C:/Temp/codex-binding-r1-final-nexjuiux/full-windows.log`。
- 更新争锁契约后的完整GitBash套件退出0，明确输出 `All POSIX regression tests passed.`；日志 `C:/Temp/codex-binding-r1-checked-p1kgm9x3/full-gitbash.log`。该checked构建的PowerShell包validator亦通过。GitBash在Windows运行，不代表Linux验证。

## 真实项目与未覆盖项

真实项目 `F:/Workplace/PLC/PLClog` 已迁移至当前应用项目ID `a8c906aa-4e2b-43aa-8e59-85cbadc82721`，原ID `872caa9d-ccff-4469-abbf-2d17331bd9ab` 保存在不可变迁移链与历史原文中。用户以原生消息 `01a1b002-ad71-7e93-a5da-adc362293157` 明确授权“允许代为保存归档并继续升级”，仅对两个精确旧聊天替代自行保存归档步骤；已先CAS补存检查点，再分别原生归档并穷尽元数据确认，不修改全局规则或伪造原聊天消息。

真实迁移 `4d5d37c9-dca2-4e8f-b601-9b13ad1a7f81` 已提交，owner `2a74f660-941b-4090-8395-2e0d4b929b97`，records=1且pending=false。随后真实文件事务 `20261106T084147Z-11944-f4af91f1` APPLIED，manifest=0.17.0，事务内及独立runtime validator通过。plan/state在升级事务中原始字节保留；后续状态仅作CAS追加合并。计划SHA256始终为 `c791534dce5469f7c4e5eaabe5aba8f537b97202d4e50334a293e56aed54a3a9`，保持4/5、S05未验收。首次附加helper原始hash断言因引擎规范化CRLF/LF失败，随后逐字核对normalized正文一致；部署LF helper原始SHA256为 `60c3bc7d3dba535c1367f25bceb6a265a2aad17dca20397d237f517ab84e0b6d`。没有重跑成功apply。

唯一新永久中枢 `01a1b007-bc72-7701-bb95-3386564e393b` 冷加载0.17.0/schema13，经owner `43b085ab-b590-4567-9b75-b3c2b869428f`、原始旧token的引擎CAS正式切换；新标题“项目中枢 · PLC log”及置顶确认。旧中枢 `01a12dbc-3bab-7381-a1d3-f6e0cd6e7aa6` 已依次规范退休标题、取消置顶、归档，owner锁释放。原规划 `01a12e39-8c09-71b0-ac4b-ec638012cdae` 同根token/线程/generation1重绑定新hub并保持归档，辅导 `01a19129-661c-7f82-8415-fb4bb7e301dc` 亦保持归档。refresh token `1980ac86-eb9c-4223-964a-8a0ac056812b` state=complete。最终普通一页/归档两页到null，无不可用来源、无owner或迁移journal残留；原始released屏障消息 `msg_06861cf2d23b9077016aed94a72b0487d093098979f5efb534` 已核实。

恢复登记仅认证原规划一条paused_archived/pending，evidence=null；targetVersion=0.17.0，rulesFingerprint=`sha256:cb950071aeeb005ff9a87a7a264ef7ca5a42b2471b1241c142dee4cd1d8e8ffc`。辅导普通续接缺正式requestId/代次，历史与检查点保留，未补造身份用于登记。旧聊天均未被唤醒，不替它们调用resume-verify。

新中枢核验登记/complete/released后，只创建一次已获批独立自测请求 `840adcc8-53c0-4a8f-bb08-a9aa254f9499`，真实执行聊天 `01a1b00f-9d75-7ec3-a2f8-0d5d98086fb8`，当前标题“工控机独立自测 · AuditPLC”。原生创建参数及该聊天首行request key逐字段核实，角色是升级后新请求，generation1。自测后续、现场操作及验收由其独立负责，创建身份不代表测试通过；本升级执行任务未连接工控机。

## 已纠正的交接角色偏离

交接提示“保存派发意图及身份”有歧义，新中枢使用helper写入了creating和created两条派发状态。这不符合正常中枢只读项目文件的约束。已在同一中枢完成角色边界修复，明确正常派发只用原生聊天/任务元数据留证、不调用记忆保存或验收、不参与已移交自测；原记录保留，由执行任务合并结果。原生回合 `01a1b012-e8b6-7e52-82b3-293bc4cfa3a4` 最终消息 `msg_0dabb75038ddbd19016aed963e4ba887d08e8f0dfba74eb32c` 明确确认，修复回合无文件/聊天工具操作。此处不声称中枢从始至终未写文件。

未覆盖真实Linux inode竞争、断电耐久性、旧聊天钩子触发与恢复、辅导缺正式身份的自动恢复登记及工控机自测结果。helper只能保存调用者证据，不能认证人类授权或原生API；本轮人类授权与原生交接由调用者及独立只读审查实证核对。全局插件缓存未重装，当前项目使用指定修复构建及实际部署。空/半写owner锁无法认证归属时保留阻塞；POSIX临时reader争锁失败时保留其他writer正在使用的锁，不承诺任意竞争失败都无协调文件。回滚到不支持迁移历史的旧helper须另行核对，不宣称兼容。本恢复请求已于2026-11-07由用户原文“验收归档”（原生消息01a1ba62-25a9-7b93-ac24-271f4dbd9bc1）明确验收；仅同步无步骤映射的请求状态，归档原升级聊天，不勾选业务S05或源码计划。
