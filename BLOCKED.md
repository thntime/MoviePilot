# 待裁决清单

## 2026-12-26 任务 0 基线数字与任务书不一致（继续做不受影响部分）

- 任务书说「上轮核心回归 159 passed」，并要求在当前 worktree 跑三文件。实测：WSL Debian + 独立 Linux 测试环境（Python 3.14.7、uv 0.12.5、`uv sync --locked --no-install-project`）三文件为 **151 passed in 16.37s**；Windows 工作区 Python 3.14.10 因无 `os.pread/os.pwrite` 为 21 failed / 130 passed（既有环境限制）。当前 HEAD 254d67128 只改 version.py，a236122be 未改这三文件；差 8 条的原因待查，不能把 151 谎报为 159。后续按“旧行为不降、新增全绿、最终实数照实报告”继续做，保留原始日志。

## 1. 多喜一家人两个 E27 文件互相覆盖（任务书要求记录，本次不修）
生产上 `/media/downloads/国产剧/c218780864aa/` 里有 `S01E027 27 DV.mkv`（3.07GB）与 `S01E027 27.mkv`（1.53GB），
两者都解析为第 27 集，会整理到同一目标 `多喜一家人 - S01E027.mkv`；目录配置 `overwrite_mode=latest`，
后整理的覆盖先整理的，最终只剩一个版本。需要决定：按版本区分文件名、只保留体积最大的一个，还是允许覆盖。
不在本次范围内，未改动。

## 2. 白名单与任务 2 下手点矛盾（已按任务 2 执行，请确认范围）
任务书「界限」只允许改 `app/modules/netdisk/__init__.py` 与 `tests/modules/netdisk/test_netdisk_module_naming.py`，
但任务 2 的下手点明确指向 `_collect_transfer_candidates` 与 `_empty_candidates_result`，两者都在
`app/chain/transfer/workflow.py`；测试按项目测试目录规范放在 `tests/chain/transfer/test_transfer_workflow_helpers.py`。
实际改动文件因此是 4 个（2 个源码 + 2 个测试），不是白名单里的 2 个。若要求严格只动白名单两文件，
任务 2 无法实现，需要领导改范围。

## 2026-12-06 全面体检任务遗留
1. MoviePilot-App 的 Actions 被 GitHub 停用：actions/permissions 显示 enabled=true，但 workflow dispatch 仍返回 422，gh workflow enable 无效；本轮改为本地合并上游后推送，behind 已归零。恢复定时同步需要在网页点「I understand my workflows, go ahead and re-enable them」。
2. 三个 Rust 基准脚本因模块迁移失效（benchmark_indexer_rust.py 引用已不存在的 app.application.site.sites；benchmark_rss_rust.py 引用 app.application.rss.RequestUtils；benchmark_metainfo_rust.py 的 Rust/Python 输出不等价），本轮未修。
3. 本机 Windows 环境限制：os.pwrite 缺失导致 tests/modules/netdisk/test_netdisk_engine.py 本地必红；冷导入约 4.9 秒超过 3000ms 预算（CI Linux 约 1.2 秒）；pylint 缓存目录不可写；临时目录回退到仓库根。
4. 前端仓库本地工作区存在另一路并行开发的未提交改动（内容审核删除相关），本轮未提交。
