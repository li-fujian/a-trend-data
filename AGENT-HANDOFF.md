# 本机数据维护说明

本项目仅负责市场数据的更新、格式、口径、缓存和分发。以当前文件与运行报告为准。

## 默认工作流程

用户先在通达信下载行情，随后直接运行：

```powershell
python scripts\update_local_data.py
```

默认通达信根目录为 `E:\new_tdx64`，仓库为 `D:\cursorworkspace\a-trend-data`，这些设置仅适用于这台电脑。命令无需其它项目、第三方 Python 包或 Java；没有网络请求代码。

执行后阅读 `logs/local-update-latest.json` 的 `counts`、`dates`、`errors`、`elapsed_seconds`。只报告实际日期和写入范围。空文件和落后市场日期的文件如实列出；不要把停牌或未下载新记录等情况伪装成目标日已有数据。

## 实现入口

- `scripts/update_local_data.py`：CLI，默认写入；`--dry-run` 只预览行情变化，`--symbol` 可定向处理。
- `scripts/tdx_local/reader.py`：32 字节小端日线；GBBQ 29 字节记录与解码。
- `scripts/tdx_local/adjust.py`：本地等比前复权，真实成交量不复权。
- `scripts/tdx_local/update.py`：范围发现、增量状态、历史基准与原子替换。
- `scripts/tdx_local/market.py`：直接读取 `sh000001/sz399106`，生成 `cache/market/sh_sz_turnover.json`；不依赖个股池或旧指数 JSON 的 amount 字段。
- `tests/test_local_update.py`：格式、除权、继承历史和增量行为验证。

范围来自本机沪深北 A 股文件、六个主要指数和已有缓存，不使用带市值筛选的列表限制数据更新。除权只使用影响交易价格的类别 1（除权除息）、11（扩缩股）；类别 12 为非流通股缩股，不单独用于价格调整。

## 增量判断

1. 解码 GBBQ 后按内容哈希缓存。原文件未改变就复用结果；不比较修改日期与目标交易日来决定是否允许更新。
2. 对每个标的比较源文件状态、内容指纹、有效除权记录及缓存文件状态。
3. 全部相同：跳过，不读取大 JSON，也不重写数据文件。
4. 原二进制前缀不变、仅增加记录、没有新除权：只解析新增记录，追加现有 JSON。
5. 新除权或本地历史变化：仅重算对应标的，不重新跑全部文件。

`cache/.local-update/state.json` 是加速索引；`actions.json` 是解码缓存。`baselines/` 保存首次接入时继承的旧前复权历史，这是重算历史价格所需的数据，不能当作可随意删除的临时文件。状态丢失后可借助缓存元数据和基准文件恢复。

## 继承历史与复权

本机日线未必覆盖旧缓存的全部历史。首次接入先用本地日线核对旧缓存末日的 OHLC，保留旧历史基准；从该日之后使用本地日线与除权记录。新增期间发生除权时，计算历史乘数、重定旧基准并追加本地日线。之后每次需要重算都从原基准重新计算，避免重复复权。

新建文件使用本机全部可用日线。已有历史的来源保留在 `history_origin`、`baseline_date` 元数据中，不宣称旧历史已由本机完整重建。若继承基准之前的除权记录被修订，或基准日缺失/被改写，列出对应文件并保留旧缓存，进行定向处理；不自动全市场联网补抓。

指数原始成交量为手，输出统一为股。首次接入时识别旧指数缓存的单位量级，修正旧单位，并用本地可用日期的成交量覆盖同日旧值。个股保持 `.day` 中实际股数。历史 JSON 可能没有成交额；新增本地记录保存 `amount`。

## 写入与异常

单实例文件锁避免并发更新。格式、日期顺序、OHLC、除权参数及源文件稳定性在写入前检查；临时文件完成写入和同步后原子替换。按用户要求不备份旧数据文件，只保留 `logs/cron/local-*/report.json` 运行报告；历史基准属于复权必需数据，继续保留。每 250 个文件保存一次状态，异常退出后可重跑；已经写入但状态尚未保存的文件仍可从基准恢复。

单个文件异常不阻止其它有效文件更新。返回码非零表示报告中仍有待处理文件，不代表正常部分没有写入。不要修改源文件时间来满足检查，不做默认逐只联网比价。用户只需要使用行情软件，二进制格式与口径问题由维护程序处理。

## 验证与文档

```powershell
python -m unittest discover -s tests -v
```

验证本地追加、除权、日期、单位和失败保护；真实更新后测一次无变化重跑，确认 `unchanged` 和零改写。不要无理由重复读取全量缓存或启动长时间远程审计。设计与公式参考见 [本地更新设计](docs/plans/2026-09-29-local-data-design.md)。

两市量额使用同一个更新锁，源文件/输出状态均不变时跳过；变化时仅核对两份小型指数源，保留更早汇总历史，校验后原子替换，不备份旧文件。状态保存在 `state.json` 的 `market` 项。默认全量范围命令同时更新量额；`--symbol` 不更新量额；`--market-only` 只更新量额且不要求 GBBQ 存在。两边源日期不一致、重叠区间缺日等异常保留旧汇总，禁止取交集静默截断末日或把缺失市场当零。`tests/test_market_turnover.py` 验证这些行为。查看报告 `market` 字段，不能把 K 线的 `counts/dates` 当成汇总日期；下游接口见 [两市量额说明](docs/market-turnover.md)。

### 2026-09-29 本机验收记录

- 首次接入 5,576 个文件：继承更新 3,568 个，新建 2,008 个，391.455 秒，零异常、零网络请求。
- 无变化重跑 3.981 秒，全部跳过；逐文件比较大小和修改时间，5,576 个行情文件均未改写。此耗时仅代表无变化重跑，不代表新增日线时的耗时。
- 5,563 个文件末日为 2026-09-28，其余 13 个与对应本地源的实际末日一致。
- 抽查 8 个沪深北股票及指数的末日 OHLC、成交量，与本机二进制一致；继承文件保留更早历史。13 项本地自动测试通过。
- 首次报告：`logs/cron/local-20260929-085218-221504/report.json`；重跑报告：`logs/cron/local-20260929-085906-289796/report.json`。这是当次实测记录，后续状态以最新报告为准。

## 局域网分发（2026-11-22）

`scripts/sync_data.py` 为独立、可复制的标准库工具；`publish --update --share <共享路径>` 显式组合本地转换与发布，不改变原有离线命令。当前 LAN 目录为 `\\192.168.0.127\HomeFiles\a-trend-data`。首版全量 ZIP、后续追加补丁或定向完整替换，manifest 与包均带 SHA-256，最后推进 `latest.json`。

共享根目录带接收脚本、`sync-to-local.cmd` 和说明；其他电脑不需要仓库。`pull --source <共享目录> --target <本机目录>` 会合并缺失版本、校验并暂存、单文件原子替换，全部成功才提交接收状态。无变化跳过；`--verify` 强制校验所有受管数据。多文件应用不是共同事务，扫描需在同步成功后启动。

本机发布状态为 `cache/.data-share/`，接收状态为 `cache/.data-sync/`；两者不提交 Git、不混同 `.local-update`，后者的增量状态和基准不随包复制。发布与接收均使用现有本地更新锁防止竞写。缺失源文件不触发删除，首次接入不静默截短既有历史；0AMV 独立报告日期。详见 [共享维护说明](docs/local-share-sync.md)。

### 腾讯云接入（2026-11-23）

CLI `publish` 先在 `cache/.data-share/releases` 生成持久版本，再独立镜像 LAN 和 SSH；生产者目的地配置位于 `cache/.data-share/destinations.json`。当前已配置 `ssh://ubuntu@152.136.228.150/home/ubuntu/a-trend-data-share`，以及云端 JSON 目标 `/home/ubuntu/a-trend-data`。本机日常可用 `python scripts/sync_data.py publish --update`，无变化不传行情包；目的地失败返回 partial/非零，另一处继续成功，重跑补齐。

SSH 使用既有 OpenSSH 和独立脚本 helper，不开放新端口。上传/下载按内容哈希保存未完成前缀并续传，所有包与完整历史链验证后推进 latest；远端版本早于本地已安装版本时拒绝回退。`pull --source <LAN> --source <SSH URL> --target <目录>` 按顺序尝试。成功后接收目录保存独立脚本、本地 launcher 和只含来源的 `sync-profile.json`，离开 LAN 也能从本地启动；其他电脑需自己的已授权 SSH 密钥及已核对的 known_hosts，私钥不分发。

正式云包和 JSON 已部署，沿用 `20261122T142153-b758b892`、5,595 份文件；云端全哈希核验通过，真实 SSH 隔离测试验证追加、修订、补多版本、两向续传及来源回退。自动测试 65 项通过。详细使用和实测见 [腾讯云分发说明](docs/cloud-share-sync.md)。未接入自动定时和 HTTPS，未改其他项目的行情读取路径或服务。

## 0AMV 独立维护

通达信与指南针是两个独立数据来源。指南针完成更新并退出 `WavMain` 和所有 `ZnzBrowser` 后，运行 `python scripts/extract_compass_amv.py --repo-root D:\cursorworkspace\a-trend-data`。核对 `last_updated`、`bar_count`、最后一根日期；若源文件仍旧，就明确报告源末日。0AMV 保存在 `cache/compass/`，不进入 K 线包。

联网 Java 更新、Release 发布和云端操作是可选独立入口，见 [联网与发布参考](docs/online-pipeline.md)。只有明确需要这些操作时才使用。
