# 待裁决清单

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
