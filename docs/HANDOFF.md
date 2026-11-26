# 聊天交接记录

更新时间：2026-11-03。用户明确要求“上下文窗口满了，换个聊天”。本次只接续同一目标，不发布、不升级现有项目、不默认恢复已被Escape停止的界面控制。

## 位置与身份

- 保存项目：codex_workflow，根F:/Workplace/codex_workflow；projectId=4efb1065-ebf0-4ff5-82f8-ce874f0f29ca，hostId=local。
- 源码仓库：F:/Workplace/codex_workflow/codex-project-flow，main，HEAD=4794d96bd7b68d0dc1b6a37f27c7a05faa1f115b。大量0.17.0未提交改动均须保留。
- 前任真实聊天：01a1a504-1516-7261-9109-b70dee36e0b5，标题“评审原生工具缺失方案”。当前源码项目没有可核实的hub/request登记；这是用户明确授权的普通聊天接续，不伪造受管requestId、generation或hub/planning登记。
- 本次唯一接续意图token：4332d5a8-45ea-413f-83b1-89d415e9ef12。唯一新聊天已创建：threadId=01a1a549-6801-7b93-a5ec-fbcb1273aece，hostId=local，标题“0.17.0 桌面隔离验证（续接）”。已保存创建结果；不得重复创建。前任归档结果由原生工具确认，继任开始前须定向核验。

## 已完成

- 原生工具缺失已修复：此前助手排障将0.1.6插件完整启动定义复制到用户config，版本路径失效。现已移除顶层启动定义，改为官方插件级启用/审批策略，原审批保留。重启后原生项目/聊天只读调用及ready日志通过。兼容模式暂不做。
- 用户批准R1（U-01～U-06）后已完成0.17.0源码：升级登记原暂停聊天，SessionStart/UserPromptSubmit只读恢复指引，恢复核对动态规则/身份/范围/批准链，不自动唤醒旧任务。批准全文和用户原文归档docs/approvals/resume-r1.json，SHA在其中；docs/CODE_STRUCTURE.md旧说明未覆盖。
- Windows完整回归通过：记忆22（1跳过）、恢复25（1跳过）、模型5/5、包12/12、中枢6/6及安装/锁/名额/移交。两端包各12/12，跨引擎0.16→0.17差分通过8文件/2锁；首次基线预期遗漏已修，首次parity退出超时后未放宽断言串行重跑通过。日志C:/Temp/codex-flow-0170-regression.log、codex-flow-0170-parity.log。Linux及真实宿主流程不冒称通过。
- 用户最新明确授权本机安装与隔离真实测试。已通过官方CLI注册既有personal marketplace根C:/Users/唯精医疗，安装codex-project-flow@personal 0.17.0；plugin list installed/enabled=true。安装根C:/Users/唯精医疗/.codex/plugins/cache/personal/codex-project-flow/0.17.0，6关键文件与源码逐字节相同。新聊天技能目录已识别0.17.0。

## 隔离测试准备与未完成

- 唯一新测试目录F:/Workplace/codex-flow-desktop-test-0170，当前manifest版本0.16.0，8文件校验通过。安装CLI清理了旧0.16cache，故从发布HEAD git archive还原完整包到C:/Temp/codex-flow-desktop-0170-source0160并使用其正式引擎装入此新目录。
- codex app TESTROOT返回Opening workspace，但原生list_projects尚未发现该目录；不能当作保存项目，不伪造projectId。尚无测试中枢/规划/编程聊天，尚未将隔离项目升级0.17，也未进行真实恢复测试。
- 钩子尚未经过正常宿主审查信任。hooks/list成功只证明目录查询，不证明运行。
- CUA可在Raise后读AX；点击报coordinate input geometry is unavailable，截图超时。工具随后明确报告被用户physical Escape停止；已停止界面操作。不要绕过信任，不用私有RPC、会话DB、手改trust或伪造身份。
- 已请用户在桌面添加TESTROOT为保存本地项目，并在Settings > Hooks或Review hooks审查codex-project-flow两条只读钩子；如未显示可重开应用。尚未收到完成确认。

## 新聊天下一步

1. 先读本文件、AGENTS、docs/PROJECT_PLAN.md、docs/PROJECT_STATE.md，核对工作区和安装版本，保留全部未提交内容。计划0/3保持，不把测试通过当用户验收。
2. 等精确前任已归档后再开展工作；父只创建本次唯一接续，先读原生记录核验，不从标题认领其他聊天。
3. 接着只读查原生list_projects，确认用户是否已添加TESTROOT。检查正常host hook信任/实际触发；若仍需用户完成入口，清楚报告，不自动恢复此前停止的桌面控制。
4. 在新隔离项目精确绑定后，按用户授权创建仅测试用旧聊天、保存归档，只升级这个测试项目并验证原ID恢复、规划不实施、缺批准先评审、真实hook触发证据。现有业务项目、聊天不得改动或唤醒。
5. 保持不提交推送、不发布、不升级现有项目。只对新隔离项目实施必要测试；发现超出已批准结构的实质变化先局部复审。区分本地自测、真实桌面触发和未覆盖项。
