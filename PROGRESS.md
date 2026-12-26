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

## 2026-12-06 全面体检任务 · 开工回执
- 目标：修掉 5 条红与前端 3 条红，四仓 behind 归零，版本号四段不倒退，卫生清理，性能与功能检查，全量 CI 全绿后上线 v3.3.0.8+。
- 任务 0 实测：五条红用例 5 failed / 1 passed（29 秒，与任务书一致）；behind=23、ahead=318；生产 v3.3.0.7。
- 顺序：任务 1 修红 → 任务 2 版本号 → 任务 3 同步 → 任务 4 卫生 → 任务 5 性能与功能 → 任务 6 全量 → 任务 7 上线。
- 最大风险：任务 3 合上游 23+14+3+1 个提交的冲突面；其次 CI 六分片每次约 3 分钟，重试轮次多。

## 任务 1 修红（完成 00:58）
- 五条红全绿：干净工作树复跑 6 passed（含 test_type_gate 两条）。
- mypy：Success: no issues found in 1287 source files；pylint 改动三文件 10.00/10。
- 依赖基线按新模块重生成：edge_count 11421 → 11433（+12 条全部来自新增 app/application/netdisk/custom.py 与搜索端点新导入），module_count 1283 → 1284；事务与配置债务基线未变。
- 架构总览文档「内部导入边」同步为 11,433；CI 事件语义策略子集 174 passed。
- 并行开发说明：本地工作区另有未提交的「内容审核删除」改动（app/api/endpoints/history.py 等 6 个文件），本次修复在独立 worktree 完成，未触碰。
- 环境坑：本机沙箱禁用系统临时目录，Python 回退到 cwd，仓库根的 mp-test-config-*/pytest-of-* 由此产生；根因在环境，任务 4 只清理并补忽略规则，不改用例。

## 任务 1 收尾（01:30）
- 棘轮门禁补齐：complexity 由 16→17（既有增长，非本次引入）经抽方法回到 16；concurrency 新事实登记进 concurrency-policy.json 而非改基线。
- 账号刷新用例在 CI 分片里受进程级冷却状态污染（本地单跑不复现）：夹具补 selection.clear_selection_state()，并用「冷却→报错 / 清理→通过」两次直调留红绿证据。
- 新功能提交 e9ac5a811 漏刷 app/schemas/exports.py 与三条删除文案翻译，一并补齐。
- 本机限制：Windows 无 os.pwrite，tests/modules/netdisk/test_netdisk_engine.py 本地必红（CI Linux 正常）；worktree 目录名带点号会被隐藏文件规则误判，已改名。
- 更正：父仓 sync-forks 的 exit 1 在开 issue 之后，告警链路本身没坏，不需要改。

## 任务 2 版本号治本（01:40）
- bump_version.py 新增 --floor：基准段取上游/本地/已发布 tag 三者的较大者，合上游把 version.py 换成三段版本后从 tag 取回小版本历史。
- docker-hub.yml 用同段最大 tag 作 floor，实测：current 3.3.0 + upstream 3.3.0 + floor 3.3.0.11 -> 3.3.0.12（不倒退）。
- 用例 13 passed；pylint 10.00/10。
- 启动性能基线只同步模块数（lifecycle 630->647、factory 644->661、main 646->663，全部来自新增 custom 模块链）；本机 Windows 冷导入约 4.9 秒超 3 秒预算，CI Linux 采样约 1.2 秒，预算不动。

## 任务 3 上游同步归零（01:52）
- 四仓 behind 全部归零：后端 23、App 14、前端 3、插件 1；前端同步加了 package.json 冲突自动取上游（依赖清单跟上游，版本号由发版工作流补回），插件与前端手动 dispatch 成功。
- App 仓库 Actions 被 GitHub 停用（API 显示 enabled=true 但 dispatch 仍 422，gh workflow enable 无效），改为本地合并上游 14 个提交后推送；冲突只在 android/gradle.properties 版本行，保留四段 2.1.0.1，合并后 behind=0。
- 合并后补齐生成物：schema 导出清单、依赖基线（边数 11433→11449）、事件契约基线、架构总览文档、启动性能模块数（647/661/663→650/664/666）。
- 文件位置清理：删除 4 个被误提交的 subscription-governance-*/*.db，忽略规则从 .git/info/exclude 挪进 .gitignore。

## 任务 5 性能与功能检查（02:00）
- 性能：启动性能门禁模块数按合并后实测同步（650/664/666），预算 3000ms 不动；filter 基准 rust 56.0ms/loop 对 python 444.6ms/loop，7.93 倍加速。
- 基准脚本缺陷：benchmark_indexer_rust.py（app.application.site.sites 已迁走）、benchmark_rss_rust.py（app.application.rss 无 RequestUtils）、benchmark_metainfo_rust.py（Rust/Python 输出不等价）三个跑不起来，属既有脚本未跟上重构，记 BLOCKED。
- 功能：生产容器内 9 个网盘平台枚举齐全；SearchChain/SubscribeChain/TransferChain 可导入；API 鉴权边界 /api/v1/netdisk/accounts 与 /platforms 返回 401、/api/v1/search/custom 返回 405（POST-only，说明路由存在）。

## 任务 7 上线 v3.3.0.13（02:00）
- 回滚点 /root/moviepilot-v3.rollback = sha256:26226cf6ec4f...（v3.3.0.11）；compose 备份 /data/movie-pilot/backups/docker-compose.yml.bak-20261206-015758。
- docker compose pull + up -d 完成，容器 healthy，APP/FRONTEND 均为 v3.3.0.13。
- 验收：http://thntime.fun:3200 200（17ms）、127.0.0.1:3200 200、日志 500 行 0 traceback、CPU 2.95%、内存 476MiB、镜像 1.02GB。
- 生产 compose 备份已从根目录收进 backups/（根目录 0 个，backups 31 个）。
- 前端产物体积：v3.3.1.3 的 dist.zip 40.1MB，构建耗时 172 秒（CI）。

## 2026-12-18 MoviePilot 接入 MusicDock 站点（完成）
- 目标：MoviePilot 可添加 MusicDock 音乐站；音乐详情页只显示严格确认匹配且预检可用的整曲，直接写入下载目录并进入现有历史与整理。
- 顺序：前端站点类型/表单 → 后端站点配置与严格搜索预检 → 直接下载 → 发布上线 → 生产验收。
- 前端提交 5fe1657f：MusicDock 站点类型、三语表单/卡片/筛选；站点弹窗、卡片、列表 61 passed，typecheck、eslint、生产 build 通过。
- 后端提交 595863e80、d6ce9b609、4f59a9d16、5f67b9afc：MusicDockModule + MusicDockDownloaderModule；严格歌手/标题/版本匹配，只信 /api/tracks/check 的实际音质并降级排序；同步验证后原子落盘并接入下载历史/整理。生产验收发现异步详情页漏加站点，补 _async_indexers 及异步路由回归测试；补齐连接测试成功/错密码、重复域名验收。
- 反向验证：去掉 MusicDock 密码必填 → 1 failed；忽略候选歌手身份 → 1 failed；放行短试听片段 → 1 failed；恢复后对应 4 passed。
- 本地验证：核心 MusicDock/站点测试 108 passed；搜索链 107 passed；架构契约 174 + 65 passed；mypy 1343 files 0 error；pylint 10.00/10；ruff/复杂度 ratchet 通过。任务书指定后端命令 1720 passed / 248 failed，248 个失败与基线工作树完全同一集合（Windows 既有环境失败，无新增）；前端指定 3 个 spec 61 passed。
- CI：最终 v3.3.6.3 对应 Docker Hub Image、Pylint、Architecture Contract Gate、Architecture Ratchet Gate 成功；Unit Tests 仅 3/6 的既有 test_subscription_air_search 时间相关失败（历史提交 c8133a13c 的 CI 已有同样失败，本地同文件 32 passed）。
- 上线：备份 /data/movie-pilot/backups/docker-compose.yml.bak-20261218-124823-pre-musicdock（sha256 一致）；回滚 tag thntime/moviepilot-v3:rollback-pre-musicdock-20261218-124823 = 旧 v3.3.4.10 镜像，另存 rollback-before-3362-20261218-130024、rollback-before-3363-20261218-133216；生产容器 moviepilot-v3 运行最终 v3.3.6.3 digest sha256:f2fbb8bd…，healthy、/health/ready 200、启动日志 traceback 0。v3.3.6.3 重启后站点连接和《夜曲》详情搜索再次验证成功。
- 生产验收：新增站点 id=3（musicdock、auth、timeout 90），连接测试“MusicDock 连接成功”，/site/media/music 仅含它、movie/tv 不含它。真实 MusicBrainz《夜曲》recording 详情页等价搜索（include_candidates=true）返回 1 个严格候选“周杰伦_ - 夜曲 [320K]”（8,563,065 字节）；真实异歌手《夜曲》目标返回 0，而 MusicDock 原始搜索确有周杰伦同名曲，证明严格过滤生效。
- 生产下载：download/ 返回 download_id 868fbe…，任务索引 progress 100、state completed；文件先落 /media/downloads/音乐，5 分钟整理线程自动入库 /media/important/周杰伦/范特西 (2005)/夜曲.mp3；ffprobe 214.000000 秒、320000 bps MP3；下载历史 id 398、整理历史 id 2312 成功；MusicDock music 文件 6 个及清单 sha256 前后不变、downloads 行数 2 不变，日志无 /api/downloads 或 /api/library 调用。
- 无受阻项。

## 2026-12-18 MusicDock 音乐订阅接入
- 目标：复用 MusicDock 严格匹配/预检/直接下载，单曲订阅只把下载受理算完成；专辑订阅按目标曲目表逐首补齐，稳定键写入 downloaded_tracks，缺曲不完成、收满完成、重跑不重复。
- 顺序：基线 130 passed → 单曲订阅自动入队 → 专辑逐曲补齐/记账 → 反向验证与架构门禁 → 发布上线 → 生产单曲订阅验收与清理。
- 最大风险：下载器同步完成导致“已受理”与“已成功”混淆；专辑曲目键与现有完成判定不一致、重复下载或未收满误报完成。
- 任务 0：上本 PROGRESS 已确认 v3.3.6.3 上线，生产 site id=3 连接成功；当前后端 origin/v3=8e086faea，4 个订阅基线文件 130 passed。
- 单曲订阅：音乐订阅站点范围补入启用 MusicDock（仍受 MusicRssSites 与单条 sites 交集限制），既有搜索/过滤/预检/直接下载链不变；新集成测试覆盖自动入队完成、错歌手/翻唱/不可下载跳过、失败切换下一候选、全部失败不完成。
- 专辑订阅：从目标元数据源 get_music_album 取曲目表，按 [碟号,曲序] 稳定键跳过 downloaded_tracks 已有项，仅逐首搜索 MusicDock 缺失曲；受理后把上下文归并回专辑并写入既有 downloaded_tracks，缺曲不完成、收满才完成、重跑不搜索已收曲目。
- 当前测试：4 个订阅基线文件 130 passed；新增 MusicDock 订阅集成测试 10 passed（合跑 140 passed）。
- 反向验证：临时绕过 MusicDock 预检（强制候选 available）→ `skips_wrong_artist_and_unavailable` 的不可下载参数 1 failed（错歌手/翻唱仍拒绝），恢复后 10 passed；临时删除逐曲 `context.music_track_keys=[key]` → 2 个专辑测试 failed（downloaded_tracks 为空），恢复后 10 passed。
- 本地门禁：mypy 1341 source files 0 issue；pylint 10.00/10；complexity/concurrency/async_blocking/task_ownership/service_locator/ruff_ratchet/mypy_ratchet/channel_platforms/baseline --check-host 通过；架构契约 239 passed；mypy_policy 与基线同为既有 `app/application/site/sites.pyi` CRLF 报错（本任务未改该文件）。
- 指定回归：`tests/chain/music tests/integration/music tests/integration/subscription` 分支 2671 passed / 252 failed / 21 skipped；基线 worktree 2661 passed / 252 failed / 21 skipped；252 个失败名称完全一致（新增 10 passed，失败均为 Windows 既有环境问题）。
- CI：c5ad026a7 的 Docker Hub Image success（v3.3.6.4，digest sha256:1e393c3838050737db3ed833b2d092b255b5d835c78a757fe78bcdfb37775aa8），Pylint、Architecture Contract Gate、Architecture Ratchet Gate success。新测试文件默认 1s 权重把既有 channel_authorization 挤入 shard 3 触发其网络 mock 顺序失败；按 docs/testing.md 实测耗时补录 30s（70e978187，仅测试耗时、[skip ci] 避免再次自动升版）后手动派发 Unit Tests：5 个 shard、两个架构 gate 全过，3/6 仅剩与基线完全相同的 test_subscription_air_search 时间相关失败；新 MusicDock 订阅测试 10 个在 shard 3 通过。最终 v3=70e978187，Pylint 手动派发 success。
- 上线：备份 `/data/movie-pilot/backups/docker-compose.yml.bak-20261218-143805-pre-musicdock-subs`（sha256 97187c8ee4bdd0ad249b34ef8d08e2cb578c61cb32b0813ba5fc958b42be4fc8）；旧镜像 f2fbb8bd… 打回滚 tag `thntime/moviepilot-v3:rollback-before-3364-20261218-143805`。拉 v3.3.6.4（digest sha256:1e393c38…）重建 moviepilot-v3：running/healthy，APP/FRONTEND v3.3.6.4，/health/ready 200，部署以来日志 traceback 0。
- 生产单曲订阅：新建 id=55《修炼爱情》林俊杰（musicbrainz 44bc226c…，recording，sites=[3]）→ 日志自动安排新订阅搜索 → 15:08:55 last_search → 15:10:22 搜索到 3 个严格候选 → 15:10:24 MusicDock 下载完成（download history id=399）→ 完成订阅（music history id=62）→ 15:14:20 自动整理（transfer history id=2313）到 `/media/important/林俊杰/因你而在 (2013)/修炼爱情.flac`。ffprobe：duration 287.000000、size 33418990、codec flac、44100 Hz 2ch、931539 bps，size 与 MusicDock 预检返回一致。
- 未写 MusicDock：订阅前后 /api/library stats count=2、size=63839627，music/ 6 个文件及 sha256 清单完全一致；downloads 表仍 2 行（上本已记录基线 2）。未调用 /api/downloads 或 /api/library。
- 清理：DELETE /api/v1/subscribe/history/62 → success/deleted；音乐订阅历史 total=0，活动订阅 16 条（原样）、music_active=0、id=55 不存在。下载文件与下载/整理历史保留作验收证据；未做生产专辑批量下载。
- 无受阻项。

## 2026-12-18 MusicDock 站点图标修复
- 用户反馈音乐站点图标缺失。生产实测 `GET /api/v1/site/icon/3` 返回 `{"success":false,"message":"站点图标不存在！","data":null}`；MusicDock 页面声明 `<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">`，实测 `/static/favicon.svg` 200、427 字节、内容以 `<svg` 开头。
- 根因：`app/chain/site.py` 的 favicon 回填补抓白名单只有 CD/PS，漏了 musicdock；`app/db/oper/site.py` 的 `_icon_data_url` 不识别 SVG 魔数，会把已抓到的 SVG 错标为 `data:image/ico`。
- 修复：新增仅用于 favicon 补抓的 `_FAVICON_FETCH_SITE_KINDS`（CD/PS + musicdock，不改变全局网盘/登录行为）；`_icon_data_url` 按小写魔数识别 SVG/XML，返回 `data:image/svg+xml`。新增 4 条回归测试覆盖 MusicDock 图标抓取、SiteUpdated 回填、SVG data URL 和图标 API 补抓。
- 验证：`tests/api/site/test_netdisk_site_icon.py` 12 passed；`tests/api/site tests/integration/site tests/application/site` 588 passed；反向去掉 musicdock 图标资格与 SVG 识别 → 3 failed, 9 passed，恢复后 12 passed；ruff、complexity、mypy（1341 files）、pylint 10.00/10 通过。
- CI：715413b52 的 Pylint success、Architecture Contract Gate success、Architecture Ratchet Gate success、Docker Hub Image success；Unit Tests 1,2,4,5,6 shard success，3/6 仅剩与基线完全相同的 `test_subscription_air_search` 时间相关失败（未新增失败）。Docker 自动升版 v3.3.6.5（版本提交 abe7d8b24），digest `sha256:f650c490a987902c41417d797aeb0bafb129d929c5d1d525bf0919161fa5a65a`。
- 上线：备份 `/data/movie-pilot/backups/docker-compose.yml.bak-20261218-164736-pre-musicdock-icon`（sha256 与源一致 97187c8e…）；旧 v3.3.6.4 镜像打回滚 tag `thntime/moviepilot-v3:rollback-before-3365-20261218-164736`。拉取 v3.3.6.5 digest `sha256:f650c490…` 重建 moviepilot-v3：running/healthy，APP/FRONTEND v3.3.6.5，/health/ready 200，部署以来日志 traceback 0。
- 生产图标验收：`GET /api/v1/site/icon/3` 由失败变为 success=true，返回 `data:image/svg+xml;base64,...`（icon 字符串 598 字符，解码 427 字节，开头 `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">`）；站点卡片现在可显示 MusicDock 自己的 favicon。

## 2026-12-18 MusicDock 下载三件套修复（歌曲/歌词/封面）
- 用户澄清不是刮削问题：MusicDock 正常下载会同时保存音频、同名 .lrc 与同名封面图（曲库 `/music` 现有两首共 6 个文件）。查证 MoviePilot 的 `MusicDockDownloaderModule` 为了不写对方曲库只调用 `/api/tracks/download` 原流接口，该接口按 MusicDock 文档明确“不生成封面或歌词；整曲由调用方落盘”，所以 MoviePilot 之前只落了音频；随后下载目录里没有 .lrc/封面可随音频整理，Emby 自然没有歌词/封面。诊断中曾临时把 `Directories["其他"].scraping` 由 false 改为 true，确认误判后已按备份完整回滚（当前仍为 false），未把刮削当作本问题修复。
- 修复：`MusicDockClient` 增加 `get_lyrics(uid)`（`/api/lyrics/{uid}`）与 `fetch_cover(url)`（限制 6MB、校验 JPEG/PNG/WebP 魔数）；`MusicDockDownloaderModule` 下载校验成功后在原音频旁写同名 .lrc、同主名封面图片，并用 `AudioMetadataHelper.write` 写入 MusicDock 的 title/artists/album 基础标签和内嵌封面。歌词/封面获取或标签写入失败只记 warning，不回滚已校验通过的音频。`MUSIC_COVER_FILE_PATTERNS` 默认值追加 `*.jpg,*.jpeg,*.webp`；生产该设置已同样追加并备份到 `/data/movie-pilot/backups/music-cover-patterns-before-musicdock-sidecars.txt`，使 MusicDock 同名 jpg 封面可随音频进入整理链。
- 验证：新增下载器测试断言 3 件套（.flac + .lrc + .jpg）和 FLAC title/artist/album/内嵌封面；新增歌词/封面失败不拖垮音频测试及客户端歌词编码、封面魔数/超限测试。`tests/modules/musicdock tests/integration/music/test_musicdock_subscription.py` 29 passed；ruff、complexity、mypy（1341 files）、pylint 10.00/10 通过。`tests/integration/music/test_music_cover_fallback.py` 42 failed / 59 passed，与 c18f87f61 基线失败名单完全一致（Windows 既有环境问题，非本次新增）。
- CI/架构门禁：69c9816d 的 Pylint、Docker Hub Image success；Unit Tests 1/2/4/5/6 shard success，3/6 仅既有 `test_subscription_air_search` 时间相关失败。Architecture Contract Gate 先报 dependency-baseline 未登记新增 2 条 `musicdock_downloader -> app.domain/context` 边 → 43a597041 刷新 dependency-baseline（edge_count 12087→12089）；仍报 `docs/architecture-overview.md` 边数未同步 → dfc3a25ec 改为 12,089，本地同组 `test_architecture_contract_baseline.py test_architecture_baseline_cli.py` 65 passed、`baseline.py --check-host` 通过。文档提交带 `[skip ci]`，最终 v3=8b9ccd6816（含架构文档同步）。
- 上线：备份 `/data/movie-pilot/backups/docker-compose.yml.bak-20261218-175946-pre-musicdock-sidecars`（sha256 与源一致 97187c8e…）；旧 v3.3.6.5 镜像打回滚 tag `thntime/moviepilot-v3:rollback-before-3367-20261218-175946`。拉取 v3.3.6.7 digest `sha256:9d88ce9a0c9eaa51c26fd9d4084238970049f473e62364660b3a30a0795ab482` 重建 moviepilot-v3：running/healthy，APP/FRONTEND v3.3.6.7，/health/ready 200，部署以来日志 traceback 0。生产 v3.3.6.7 容器内实调新客户端：`get_lyrics('netease:25727803')` 返回 1847 字符，`fetch_cover` 返回 7105 字节 JPEG；对新 helper 的 /tmp 副本实跑得到音频+同名 .lrc+同名 .jpg。
- Emby 音乐库：先备份 `/data/movie-pilot/backups/emby-library.db.bak-20261218-173435-before-music-library`、`emby-config-dir.bak-20261218-173435-before-music-library.tar.gz` 和 `emby-virtualfolders-before-music-20261218-173435.json`；新建 `音乐` 库 ItemId `378984`、CollectionType `music`、路径 `/data/important`，删除旧 `混合内容` 库 Id `7`（它只指向同一路径且仅有这两首歌）。Emby 用户 Views 现在包含 `音乐`，旧混合库已不在；旧浏览器标签页需刷新一次清掉 `latestmedia_7` 的残留请求。
- 生产两首旧歌回填：原文件备份目录 `/data/movie-pilot/backups/music-before-sidecar-backfill-20261218-173739`（含 manifest/sha256）。对两首用已知 MusicBrainz recording ID 手动补刮削，写入 title/artist/album/date/封面（内嵌 mjpeg）与 .lrc/.lyricsfile.yaml；随后从 MusicDock cover_url 补写同名 .jpg 封面（修炼爱情 7105 字节、夜曲 5581 字节）。回填后两首目录各有音频、.lrc、.jpg 和 .lyricsfile.yaml。Emby 刷新后两首 Album/Artists/ImageTags 正确：修炼爱情→林俊杰/因你 而在/Primary，夜曲→周杰伦/11月的萧邦/Primary；`Items/{id}/PlaybackInfo` 的 DefaultSubtitleStreamIndex=2，实际 `Items/{id}/{mediaSourceId}/Subtitles/2/Stream.js` 返回 107 / 47 个带时间轴 TrackEvents（歌词 UI 真实取数路径），封面 API 200 image/jpeg。
- 发现：夜曲文件当前仍在旧目录 `/media/important/周杰伦/范特西 (2005)/夜曲.mp3`，但正确专辑标签是“11月的萧邦”（2005）；这是上一轮按 MusicDock 候选错误专辑字段整理留下的目录名，本次只回填标签/歌词/封面，未擅自移动目录，待用户确认是否改名。另 MusicDock 对当时选中的 kuwo:345182154《夜曲》候选 `get_lyrics` 返回空，回填的歌词来自 MoviePilot 歌词来源（LRCLIB/AMLL 择优），不是 MusicDock 歌词。
- 待用户确认：MoviePilot 当前电影规则是 /media/downloads/电影 → /media/movies，按 动画电影/华语电影/外语电影/未分类 分类（下载与媒体库均按分类目录），重命名模板为 `{{title}}{% if year %} ({{year}}){% endif %}/{{title}}{% if year %} ({{year}}){% endif %}{% if part %}-{{part}}{% endif %}{% if videoFormat %} - {{videoFormat}}{% endif %}{{fileExt}}`，重命名/刮削/通知开启；Emby 影片库 `/data/movies` 已对应。用户所说“movie 整理规则啥的”具体要改哪项（分类/命名/路径/其他）尚未明确，未改任何电影规则。
- 用户回复“1 2 都弄一下”后处理：已将 `/media/important/周杰伦/范特西 (2005)` 整目录改名为 `/media/important/周杰伦/11月的萧邦 (2005)`，夜曲.mp3/.lrc/.jpg/.lyricsfile.yaml 四个文件 sha256 移动前后完全一致；Emby 刷新后《夜曲》条目路径已变为 `/data/important/周杰伦/11月的萧邦 (2005)/夜曲.mp3`，Album=11月的萧邦、Artists=周杰伦、Primary 封面保留，旧路径不再出现在音乐库列表。MoviePilot 的 transferhistory id=2312 保留原历史 dest（只读历史记录，未改）。
- Movie 整理规则复查：`电影` 目录配置已是 /media/downloads/电影 → /media/movies，download_category_folder 与 library_category_folder 均为 true，renaming/scraping/notify 均为 true，transfer_type=move、overwrite_mode=latest；分类规则 动画电影(priority0，genre animation) → 华语电影(priority1，language zh/cn/bo/za) → 外语电影(priority2，language not_in 同集合)，fallback movie.uncategorized；重命名模板与项目默认推荐值一致；Emby `影片` 库 CollectionType=movies、路径 `/data/movies`、实测 51 部电影。规则完整且与 Emby 已对齐，本次未改动电影配置。

## 2026-12-25 龙珠断集修复
- 目标：账号冷却/暂不可用时不降级游客；部分失败不冒充完成，手动与订阅都只补缺、跨重启可续、不依赖 AI，原 148 用例保留并全过、补 ≥2 回归。
- 顺序：基线 148 passed（本次实测 3.35s）→ 写冷却降游客失败测试 → 任务1 修选号与可观测性 → 任务2 补缺队列/状态/通知 → 任务0 合并回归与反向验证。
- 最大风险：旧用例把部分失败 state=completed / organize_now 不补当契约，需按任务书同名改写并保留原覆盖；重试可能重下已完成文件，必须只补 missing 且跨重启。
- 实现完成（后端 worktree，未提交/未 push/未部署）：
  - 冷却不再降级游客：`NetdiskAccountService.select` 在 active 账号全部冷却时抛 `RATE_LIMITED`，错误含平台、账号名、约 N 分钟与可重试时刻 `HH:MM:SS`（不含 token）；`NetdiskResolveService._resolve_accounts` 仅在没有账号配置或全部 disabled 时回落游客，expired/冷却一律上抛，multi_source 也跳过冷却账号。
  - 部分失败改 `state=retry_wait`（不再 completed）：`_record_partial_outcome` 不再调用 `judge_batch`，清除旧 `ai_decision`；保留 partial、missing_episodes、failed_files、warning，新增 retryable/retry_count/next_retry_at，progress 按整任务已完成文件重算（<100），error 写明待补数量与下次补缺时刻。
  - 同分享有界自动补缺：3 轮退避 `(60s, 600s, 1800s)`，账号有剩余冷却时至少等到冷却结束+5s；`start_torrents` 对 retry_wait 消耗轮次并只下载 pending 的缺失文件，对耗尽后的手动重试重置轮次；成功时清空 partial/failed_files/missing_episodes/warning/ai_decision/retryable/retry_count/next_retry_at。补缺轮次在 walk 阶段遇冷却等非分享级错误也继续下一轮，不会直接写成终态；分享级失败仍拉黑并终态失败。`retry_wait` 加入同分享去重活跃态。
  - 自动续跑：`reconcile_netdisk_failures` 在任何 AI/订阅回滚/换源逻辑前，对 `retry_wait` 且 `next_retry_at<=now` 的任务调用 `start_torrents`（未到期跳过）；进程重启后记录仍在，5 分钟对账可继续。`DownloaderTorrent` 与 `list_torrents` 透传 retryable/retry_count/next_retry_at。
- 旧用例改写（仅旧缺陷断言；原 148 条均同名保留）：
  - `test_run_task_isolates_file_failure`：`state=="completed"` → `state=="retry_wait"`，并断言 retryable、retry_count==0、next_retry_at>0、progress<100、error 含待补；原残片删除/有效文件保留覆盖不变。
  - `test_run_task_partial_records_ai_decision`（沿用历史名）：旧断言 `ai_decision.decision=="retry_missing"`、captured summary/source → 断言 `state=="retry_wait"`、`ai_decision is None`、retryable、missing_episodes==[2]、failed_files 与 warning 不变；参数化 AI 抛异常/organize_now/非法值三种结果并断言 `ai_calls==[]`（根本不再询问 AI）。
  - `test_run_task_manual_downgrades_retry_missing`（沿用历史名）：旧 `explain_only` → 手动来源同样 `retry_wait`、missing [2]、retryable、warning。
  - `test_run_task_partial_share_level_failure_blacklists_share`：旧 `state=="completed"` → `state=="retry_wait"`，仍断言拉黑分享；新增 retryable 断言。
  - `test_run_task_resume_reads_source_from_task_record`：旧 `ai_decision.decision=="retry_missing"` → 截获 `_record_partial_outcome` 并断言恢复出的 `source=="Subscribe|test"`；`test_list_torrents_projects_partial_fields` 改为 retry_wait 并新增 3 个重试字段投影断言。
- 新增 11 个回归用例（总 159）：冷却账号不降游客（先 active 成功→cool 后 RATE_LIMITED 且游客调用增量为 0、无 .done→解冷恢复）、expired 不游客而全部 disabled 才游客；重启后只请求缺失文件并清空字段（手动/订阅参数化 2 条）；153 集预置 106 .done、缺 47 集经重启只请求这 47 集后 153 全完成（手动/订阅 2 条）；3 轮耗尽停在 error 保留缺集；walk 阶段冷却会重排；对账只拉起到期 retry_wait；AI 三结果参数化 2 个额外节点。全部使用临时 CONFIG_DIR 与假 adapter/下载器，不触真实网盘。
- 红→绿：临时 `git apply -R` 仅回滚 5 个生产文件（新测试保留）→ 9 个新增/规模回归用例 9 failed（冷却游客、自动补缺、153 集、对账）；`git apply` 恢复后文件 SHA256 全部一致。最终指定 5 文件：159 passed in 4.07s（0 failed/0 skipped）；红测试命令同范围 9 failed, 121 deselected in 2.30s。对照 HEAD 与工作树 `def test_*`：原 148 个测试函数名全部仍存在（新增 7 个函数；参数化后总用例 159）。
- 宽回归/门禁：网盘相关与 API 目录 1281 passed, 1 deselected in 70.48s（排除 `test_netdisk_engine.py`：Windows 无 os.pwrite 的既有环境限制；deselect `cleanup_orphans_edge_branches`：WinError 1314 无 symlink 权限）；架构依赖 109 passed；ruff check 改动 8 文件通过；mypy 5 生产文件 no issues；pylint 5 生产文件 0 消息（仅缓存目录权限提示，exit 0）。
- 未做：未提交、未 push、未部署；生产 v3.3.9.5 未动；未调用真实网盘。全仓全量测试未跑（本轮按任务书做指定基线与宽网盘回归）。

---

# 2026-12-26 按任务书修复四处网盘下载缺陷

## 开工回执与基线

- 目标：按 `.artifacts/recent-download-integrity-20261225/修复任务书.md` 修四处根因：ffprobe fail-open、单流回退覆盖账本、retry_wait 的旧 reconciled、单流回退无进展挂死。
- 顺序：基线 → 任务1 ffprobe → 任务2 覆盖账本 → 任务3 reconciled → 任务4 watchdog → 宽回归/静态检查。
- 最大风险：watchdog 改单流状态机可能破坏原 single_stream 与多线程分片；已用真实 `ChunkedDownloader.run()` 假网络逐路径验证。
- 基线环境：Windows 工作区 Python 3.14.10 无 `os.pread/os.pwrite`，任务书三文件 21 failed / 130 passed；另在 WSL Debian 仓外创建独立测试环境 `/mnt/e/buildtmp/mp-wsl-test-venv`（Python3.14.7、uv0.12.5、`uv sync --locked --no-install-project`），三文件实测 **151 passed in 16.37s**，与任务书“上轮159”差8条，已记 `BLOCKED.md` 最上面，继续做不受影响部分。后续实数按 Linux 环境报告。

## 任务 1：ffprobe 失败不得放行

- RED：新增 `test_ffprobe_failure_never_passes_download`（旧实现 DID NOT RAISE，日志仍“跳过校验”）与 `test_ffprobe_failure_retries_once_then_passes`（旧实现只探测1次）；2 failed。
- 实现：`_validate_video_duration` 探测 None 时最多重试1次；仍 None 则日志含文件名/原因、调用 `_discard_invalid_video` 删除目标/.done/.plan 并抛 `NetdiskError(UNSUPPORTED, 无法读取视频时长：...)`；原短时长/期望时长校验及清理逻辑不变。
- GREEN：新增2条+旧 fail-open 用例改为拒绝契约（原函数名改为 `test_validate_video_duration_rejects_file_when_probe_fails`，原缺陷断言必须更新）3 passed；完整 `test_netdisk_module.py` 84 passed。自动 fixture `_skip_ffprobe` 默认由 None 改为合法600s，避免非 ffprobe 用例误触新失败路径。

## 任务 2：单流回退成功覆盖账本完整

- RED：`test_fallback_single_stream_success_marks_full_coverage` 用假网络让 Range 全503、补缺再失败、不带 Range 的单流返回完整6MB；旧实现回退成功但 `_verify` 报 `下载区间未覆盖完整文件，缺少 1887441 字节`（1 failed）；`test_fallback_single_stream_failure_keeps_error` 断言单流仍失败必须抛错（旧绿）。
- 实现：`_fallback_single_stream` 从文件头重写前把 `_chunks` 重建为单个 `[0,total)` 分片，清 `_restored` 与 `_written`；单流成功后既有逐分片摘要校验按整个文件通过，`.plan` 删除、`.done` 写出；单流仍失败保留异常。
- GREEN：新增成功/失败2条通过。

## 任务 3：retry_wait 不被旧 reconciled 卡死

- RED：新增 `test_partial_outcome_clears_reconciled`、`test_handle_task_failure_retry_wait_clears_reconciled`、`test_reconcile_due_retry_wait_ignores_stale_reconciled`，旧实现3 failed（reconciled 仍 True / 到期未调用 start_torrents）。
- 实现：`_record_partial_outcome`（含 retry_wait/耗尽分支）、`_handle_task_failure` retry_wait 与 error 写回均清 `reconciled=False`；`reconcile_netdisk_failures` 先处理 retry_wait（到期即 start_torrents），再对非 retry_wait 应用 reconciled 去重。
- GREEN：3条全绿；旧对账/补缺用例均保留。

## 任务 4：单流回退无进展超时与取消

- RED：新增 `test_fallback_single_stream_stalled_aborts_without_done`、`test_fallback_single_stream_stop_event_aborts_hung`：Range 503 后单流响应阻塞，旧实现线程在2s后仍 alive（2 failed）。
- 实现：`_fallback_single_stream` 把覆盖全文件的分片传给 `_single_stream`，watchdog 无条件启动；记录 `_single_stream_active/_single_stream_progress_at`，单流活跃响应超过 `min(PREEMPT_TAIL_ELAPSED, preempt_age_seconds)` 无新字节即置 `_single_stream_stalled`、关闭响应，`_single_stream` 抛 `SingleStreamTimeout`；`_discard_stalled_single_stream` 保存 `.plan` 证据、删除目标与 `.done`；外部 `stop_event` 时 watchdog 关闭全部在飞响应并返回取消；内部 `_abort` 会被 refill/fallback 清除，watchdog 不因它退出（新增 `test_watchdog_survives_internal_abort`）。单流正常、提前断开续传、错误页/短流、single_stream 平台取消等旧用例全绿。
- GREEN：新增单流超时/取消/ watchdog存活3条通过；成功/失败回退2条也通过；关键时序用例重复3次均3 passed。`test_range_ignored_falls_back_to_single_stream` 等旧引擎用例全绿。

## 最终验证与边界

- 任务书核心三文件：**161 passed in 10.45s**（基线151+新增10，无 failed/skipped）；完整 `tests/modules/netdisk`：**267 passed in 57.05s**；完整 `tests/chain/download`：**111 passed in 10.85s**；架构依赖门禁：**109 passed in 181.32s**。
- `ruff check` 改动6个Python文件 All checks passed；mypy 3个生产文件 Success: no issues；pylint 6文件 10.00/10；`scripts/testing/maintenance.py --base origin/v3` violations=[]（Windows工作区Python运行，WSL gitdir路径不兼容）。
- 改动文件：生产 `app/modules/netdisk/engine.py`、`app/modules/netdisk/__init__.py`、`app/chain/download/reconcile.py`；测试 `tests/modules/netdisk/test_netdisk_engine.py`、`tests/modules/netdisk/test_netdisk_module.py`、`tests/chain/download/test_netdisk_failure_reconcile.py`；另 `PROGRESS.md`/`BLOCKED.md`。均在任务书白名单内。
- 未提交、未push、未部署、未动生产任务/限速；全仓全量测试未跑。无新增受阻项；基线159 vs151差异仍记 BLOCKED 待裁决。
