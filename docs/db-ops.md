# SQLite 运维

## 后台操作

管理员打开「帖子与日志 → 数据库运维」（/admin/ops?tab=database）。展开占用明细查看表与索引，按需运行月度分析。日期均按北京时间。消息可多选大V并下载为 posts-日期.jsonl.gz，支持文件保存选择器的浏览器会先询问保存位置，再将响应分块写入文件。其他浏览器会暂存整个压缩包，大批量导出建议用命令行。服务器仍需足够的临时磁盘空间。

清理默认为仅清空 AI 提示词。选择范围后先预览，再确认。后台复核匹配数量、内容字节和最大 ID，随后自动创建并校验本机快照，失败时停止。快照位于数据库同级 backups 目录，沿用备份页的加密配置及最近 3 份轮换规则。清理和导出会记录操作日志。每批最多提交 1000 条。备份后发生数据库或磁盘错误时，页面会提示已提交条数和备份文件名。如遇网络断开或服务重启，请重新预览并核对剩余记录。备份、恢复和运维扫描共用互斥锁，忙时请稍后重试。

## 命令行

在仓库根目录运行 Python 3.11+，默认使用 DB_PATH 或 data/dav.db。独立运行时可将 app/db_ops.py 复制到数据库所在主机。先确认路径指向目标实例。

```sh
python scripts/db_ops.py --db data/dav.db stats
python scripts/db_ops.py export --start 2026-09-01 --end 2026-09-07 --kol-id 7 --kol-id 12 --out week.jsonl
python scripts/db_ops.py export --name "大V名称" --out author.jsonl
python scripts/db_ops.py prune --table ai_analysis_logs --before 2026-09-01
```

- stats 只读扫描全库，建议低峰运行。文件、WAL、SHM 大小和逻辑页占用分别展示，勿重复相加。free_bytes 为库内可复用空闲页。按表列出行数、合计、数据和索引字节。SQLite 缺少 dbstat 时可选装 apsw。两者都没有时，256 MiB 以内用私有内存副本估算合计，更大的库只列行数。
- export 按北京时间发布日期筛选，含首尾两日，发布时间为空串时使用抓取时间。可单独按日期或作者筛选，同名可能跨平台，优先使用数字 ID。无条件导出全部 posts，包括隐藏、私有、被屏蔽消息。每行一个 JSON 对象，含原始字段和 kol_name，图片仅保留字段内容。请限制文件访问权限，已有文件不会覆盖。
- prune 仅允许 push_logs、error_logs、source_events、admin_logs、ai_analysis_logs。截止日当天保留，按北京时间换算 UTC 创建时间。AI 日志只清理已结束的成功或失败记录。确认预览数量、审计和推送重试需求，完成 SQLite 一致性备份后，在原命令末尾追加 --apply 才会删除。每批最多 1000 条，已提交批次不会因中断回滚。删除后空间通常留给 SQLite 复用。需要缩小文件时另安排维护窗口，备份并确认额外磁盘空间后再考虑 VACUUM。
- 应用调度器已有 AI 日志清理逻辑，ai_log_retention_days 默认 30 天。应先核对线上配置和调度执行情况。

## 定位增长与备份

```sh
python scripts/db_ops.py breakdown --top 20
python scripts/db_ops.py backup --out snapshot.db
python scripts/db_ops.py export --kol-id 7 --out posts.jsonl.gz
python scripts/db_ops.py prune --table ai_analysis_logs --before 2026-09-01 --prompts-only
python scripts/db_ops.py prune --table ai_analysis_logs --before 2026-09-01 --prompts-only --backup before.db --apply
```

前四条命令只读源库。最后一条会修改源库，确认预览后再执行。

- breakdown 按抓取月汇总消息和新闻，按创建月汇总日志，均为北京时间。末尾按消息内容大小列出大V，--top 0 可隐藏名单。反映现存记录的月份分布，已删除的历史数据无法还原。全表扫描建议在备份上执行。
- payload_bytes 为 TEXT 和 BLOB 列内容字节数之和，清空提示词时只统计 prompt_text。该值不含索引、页开销和数字列，不能用于预测文件缩小量。
- --prompts-only 只清空已结束 AI 任务的提示词，保留状态、用量和输出关联。清空后无法直接查看原提示词。省略该参数会删除整条符合条件的日志。
- backup 使用 SQLite 在线备份并执行 quick_check。--backup 仅在 --apply 有匹配项时执行，失败即停止。备份与分批清理之间仍允许业务写入。请预留足够空间，使用全新文件名，妥善保管含敏感信息的备份。导出目标以 .gz 结尾时自动压缩。
