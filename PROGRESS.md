# 进度记录

## 开工回执（2026-12-05 21:36）
- 目标：网盘落盘时把以点开头的文件名净化为非隐藏名，并让「候选为空」的原因在日志与返回消息里可见。
- 顺序：任务 1 落盘净化 → 任务 2 空候选可见 → 提交。
- 基线：test_netdisk_module_naming.py + test_netdisk_module.py 合计 83 passed，EXITCODE=0（已实测）。
- 最大风险：_safe_filename 同时被 _prepare_files 与 download_existing 调用，改动会牵动同名去重与断点续传标记；只改函数体、不动调用方。
- 次风险：任务 2 要改 _collect_transfer_candidates 的返回值，需同步改唯一调用点。

## 任务 1 落盘净化（完成 21:40）
- `_safe_filename` 在前导点分支去掉点并补下划线；全是点的名字仍返回空串。
- 新增 3 条用例（前导点、正常名、全点）。
- 反向验证：注释掉净化分支后 2 条用例变红（test_safe_filename_strips_leading_dot、test_safe_filename_rejects_dot_only_name），还原后全绿。

## 任务 2 空候选原因可见（完成 21:52）
- `_collect_transfer_candidates` 返回三元组，新增 hidden_skipped 收集被隐藏/回收站规则过滤的媒体文件（只登记，不逐条打日志）。
- `_empty_candidates_result` 新增 hidden_skipped 参数：有被过滤项时用 warning 打一条汇总（数量 + 首个路径），返回消息同样带出；没有则保持原文案。
- 唯一调用点同步改。
- 新增 3 条用例（含直接验证候选收集会登记隐藏文件）。
- 反向验证：注释掉登记逻辑后 test_collect_transfer_candidates_reports_hidden_media 变红，还原后全绿。

## 验收记录（21:54）
- 任务 0 命令（naming + module）：86 passed，EXITCODE=0。
- 加 helper 三文件一起跑：94 passed，EXITCODE=0。
- pylint 改动四个文件：均 10.00/10。
- 说明：任务书硬指标一写「≥ 87 passed」是按 4 条新增全落在任务 0 命令覆盖的文件里算的；任务 2 的测试按项目测试目录规范放在 tests/chain/transfer/test_transfer_workflow_helpers.py，所以任务 0 命令本身是 86，三文件一起跑是 94。

## 偏差记录
- 白名单只列 netdisk 两个文件，但任务 2 必须改 app/chain/transfer/workflow.py 与 tests/chain/transfer/test_transfer_workflow_helpers.py。按任务 2 下手点执行，已在 BLOCKED.md 第 2 条记录。
