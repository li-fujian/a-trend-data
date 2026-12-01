# 腾讯云分发与多来源接收

## 本机日常操作

这台电脑已经配置共享目录和腾讯云，通达信下载完成后，在仓库目录执行：

```powershell
python scripts/sync_data.py publish --update
```

程序先做本地离线增量转换，再生成一份持久发布版本，分别推送 LAN 与腾讯云。两处独立处理：某处失败不会阻止另一处成功；输出 `action=partial` 且返回非零表示仍有失败目的地，重新执行即可补传。无变化时不生成新版本、不重复传行情包，仍会核对清单和更新接收工具。

仅重试发布已有 JSON 时去掉 `--update`。原有 `python scripts/update_local_data.py` 保持离线行为。

当前这台电脑的配置保存在 `cache/.data-share/destinations.json`，不进 Git，也不要复制给另一台电脑作为生产者配置。首次指定或重新配置可用：

```powershell
python scripts/sync_data.py publish --share '\\192.168.0.127\HomeFiles\a-trend-data' --cloud 'ssh://ubuntu@152.136.228.150/home/ubuntu/a-trend-data-share' --cloud-target '/home/ubuntu/a-trend-data'
```

## 其他电脑如何使用

先在局域网内打开共享目录并运行一次新版 `sync-to-local.cmd`。成功后，接收目录里也会安装 `sync_data.py`、`sync-profile.json` 和 `sync-to-local.cmd`。

以后双击**本机接收目录里的** `sync-to-local.cmd` 即可，不需要每次从共享目录启动。入口会先尝试 LAN，无法使用或版本落后时改走配置中的 SSH 云端。已有文件按哈希和版本衔接，切换来源不要求重新下载整份基础包。

云端使用系统 OpenSSH。每台电脑需要自己的已授权 SSH 密钥，并完成服务器主机密钥核对；先确认能用自己的账号配置登录：

```powershell
ssh ubuntu@152.136.228.150
```

不要复制发布电脑的私钥，也不要把私钥、密码放入共享目录或配置文件。客户端启用 `BatchMode=yes` 和 `StrictHostKeyChecking=yes`，缺少密钥或主机身份尚未确认时会明确报错。此阶段没有开放 HTTP 下载服务。

若电脑已经有独立脚本，可指定两个来源：

```powershell
python .\sync_data.py pull --source '\\192.168.0.127\HomeFiles\a-trend-data' --source 'ssh://ubuntu@152.136.228.150/home/ubuntu/a-trend-data-share' --target 'D:\market-data'
```

只从云端接收，方便验收：

```powershell
python .\sync_data.py pull --source 'ssh://ubuntu@152.136.228.150/home/ubuntu/a-trend-data-share' --target 'D:\market-data'
```

如果从未接入 LAN，可先用自己的 SSH 身份取回独立客户端：

```powershell
scp ubuntu@152.136.228.150:/home/ubuntu/a-trend-data-share/sync_data.py .\sync_data.py
```

## 云端目录与使用

| 目录 | 职责 |
|---|---|
| `/home/ubuntu/a-trend-data-share` | 常在线的版本包、清单与独立客户端 |
| `/home/ubuntu/a-trend-data/cache/kline` | 云端可直接读取的标准前复权日线 JSON |
| `/home/ubuntu/a-trend-data/cache/market` | 两市量额 |
| `/home/ubuntu/a-trend-data/cache/compass` | 独立更新的 0AMV |

已配置 `cloud_target`：每次发布云端版本后，接着在云端应用到 `/home/ubuntu/a-trend-data`，保持这些 JSON 与发布版本同步。它不改变其他项目的读取路径；程序需要显式指向这份目录。云端 JSON 应用失败会报告失败，重试不会重复上传已有版本包。

云端数据来自本机通达信和已有历史基准。本机关机时，云端继续分发最后一次成功发布的版本；它不自行制造后续交易日。停牌等较早末日和 0AMV 的独立末日继续如实保留。

## 完整性与恢复

- 本机持久版本位于 `cache/.data-share/releases`。首次接入云端已继承原 LAN 版本，无需重新打包；后续两处引用相同版本号和内容哈希。
- SSH 上传只传云端缺失的清单/包，`.incoming/<内容哈希>.partial` 保存中断前缀，重试按实际偏移续传。包、历史链校验成功后才推进 `latest.json`。
- 云端下载把未完成的包保存在接收端 `cache/.data-sync/downloads/<内容哈希>.partial`，重试续传；完整哈希核验成功后才解包、应用。下载中显示 MiB 进度。
- 来源早于接收端已安装版本时会拒绝回退，包括末日相同但历史价格已修订的版本。多来源入口可接着尝试下一处。
- 每个目标文件单独原子替换；全部成功后才提交接收版本。全市场扫描应在同步成功后启动。
- 报告的 `uploaded_bytes` / `downloaded_bytes` 是分发文件或行情包的有效字节数，不包含 SSH、版本查询和脚本同步开销。
- 不自动删除历史版本、不创建定时任务。未来如需 HTTPS 或保留清理策略，再单独实施。

## 验证记录（2026-11-23）

- 正式版本继承 `20261122T142153-b758b892`，包含 5,595 份文件，未生成重复基础包。
- 首次云端上传 296,672,710 字节（含 2.21 MiB 清单及 280.72 MiB ZIP），约 28.2 秒。
- 云端首次 JSON 落地 5,595 份，29.731 秒；强制重新计算全部文件哈希 9.613 秒，全部一致、零改写。
- 独立真实 SSH 目录已验证：上传中断保留前缀并续传、下载按偏移续传、普通日追加、缺两个版本补齐、同末日历史修订、无变化零行情包传输、来源回退；模拟数据未进入正式数据目录，测试目录已清理。
- 自动测试 65 项通过。原有量额测试中同大小临时文件在 Windows 时钟粒度下会偶发共用修改时间，已使合成测试文件的时间变化显式化，未修改实际通达信文件时间。
- 正式日线 5,592 份，其中 5,578 份为 2026-11-20，另 14 份保留实际较早末日；两市量额为 2026-11-20，0AMV 为 2026-10-09。
- 从正式云端完整下载 280.72 MiB、接收并校验 5,595 份文件：867.394 秒（约 14.5 分钟）；无变化重跑 8.206 秒，零行情包下载、零数据改写。故新电脑先在 LAN 完成基础同步更快，之后离开 LAN 使用云端补齐版本。
- 最新客户端还在独立真实 SSH 目录验证了 NAS 中不存在的共享路径自动回退、按偏移下载续传和云端 JSON 首次自动应用。正式数据、独立模拟数据和测试目录保持分离，所有临时接收及 SSH 测试目录已清理。
- 接收验收结果记录在本机 `cache/.data-share/cloud-acceptance-latest.json`，隔离协议测试为 `cloud-fixture-latest.json`、最新客户端实测为 `cloud-smoke-latest.json`。
