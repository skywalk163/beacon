# 灯台 Beacon · 备份与恢复 Runbook（P2）

> 目标：lightmem（记忆是命根子）异地备份可定时触发、可校验；
> 恢复演练只恢复到**只读派生节点**，绝不覆盖现网。
>
> 相关文件：`lightmem/scripts/zfs_backup.sh`（ZFS 快照/清理/发送真源）、
> `beacon/scripts/backup.py`（定时触发 + 台账）、
> `beacon/scripts/restore.py`（只读派生恢复 + 一致性校验）。

## 1. 前置条件

1. **源机**：FreeBSD + ZFS，lightmem 数据集根默认 `tank/lims`（含子数据集如 `tank/lims/pg`）。
2. **容灾机**：已配置 **SSH 免密**（`BatchMode=yes` 可登录，建议密钥登录 + 固定 known_hosts）；
   目标池可接收 `zfs receive`（例如 `fb98:tank/lims-dr`）。
3. **lightmem REST**：可访问 `GET/POST http://192.168.0.88:18443`；记忆条数走
   `POST /api/v1/gdpr/export`，需在环境变量提供作用域与凭据（不进仓）：
   ```sh
   export BEACON_LIGHTMEM_TENANT=tenant-a
   export BEACON_LIGHTMEM_USER=skywalk
   export BEACON_LIGHTMEM_TOKEN=***        # 仅环境变量
   ```
4. **脚本定位**：`BEACON_ZFS_BACKUP_SCRIPT` 或 `BEACON_LIGHTMEM_DIR` 可显式指定
   `zfs_backup.sh` 路径；默认取 `../lightmem/scripts/zfs_backup.sh`。

## 2. 备份 Runbook

### 2.1 手动备份

```sh
# 快照 + 清理 + 增量/全量发送（失败/超时退出码非 0，便于告警）
python scripts/backup.py all \
  --src tank/lims --type hourly \
  --dest fb98:tank/lims-dr \
  --ledger reports/backup_ledger.jsonl

# 只打快照 / 只清理 / 只发送
python scripts/backup.py snapshot --src tank/lims --type hourly
python scripts/backup.py prune    --src tank/lims --type daily --keep 7
python scripts/backup.py send     --src tank/lims --type hourly --dest fb98:tank/lims-dr

# 演练：只打印将执行的 zfs 命令（不落盘、不发送）
python scripts/backup.py all --dry-run --dest fb98:tank/lims-dr
```

退出码：`0` 成功（含同快照去重）；`1` zfs/ssh 失败或超时（rc=124）；
`2` 参数/前置检查失败（脚本缺失、SSH 免密失败、记忆条数获取失败）。

### 2.2 定时触发（cron 建议）

| 类型 | 频率 | 保留 | 示例（FreeBSD cron） |
|---|---|---|---|
| hourly | 每小时 | 48 | `5 * * * * cd /path/beacon && python scripts/backup.py all -t hourly -d fb98:tank/lims-dr` |
| daily | 每天 02:10 | 7 | `10 2 * * * cd /path/beacon && python scripts/backup.py all -t daily -d fb98:tank/lims-dr` |
| weekly | 周日 03:20 | 4 | `20 3 * * 0 cd /path/beacon && python scripts/backup.py all -t weekly -d fb98:tank/lims-dr` |

> 定时任务必须把非零退出接入告警通道（灯台看门狗/晨报会读取台账 `ok=false` 条目）。

### 2.3 备份台账

文件：`reports/backup_ledger.jsonl`（一行一次备份，字段：`ts` 落盘时间戳、
`memory_count` 记忆条数、`snapshot`/`snapshots` 快照名、`action`、`ok`、
`dest`、`returncode`、`timed_out`）。同动作 + 同快照 + 同结果自动去重。

样例：

```json
{"kind":"backup_manifest","ts":"2026-12-17T10:40:46+08:00","action":"all","ok":true,"snapshot":"tank/lims/pg@hourly-20261217100000","snapshots":["tank/lims@hourly-20261217100000","tank/lims/pg@hourly-20261217100000"],"memory_count":1287,"dest":"fb98:tank/lims-dr","src":"tank/lims","returncode":0,"timed_out":false,"duration_s":0.0}
```

### 2.4 备份验收检查

- 容灾机：`ssh fb98 zfs list -t snapshot <dest>` 存在最新 `@hourly-<stamp>`；
- 源机：`sh scripts/zfs_backup.sh list -p tank/lims -t hourly` 快照与台账一致；
- 台账最新成功条目的 `memory_count` 与 lightmem export 返回的 `exported` 一致；
- `ok=false` 条目必须有人跟进（超时看 `timed_out=true`，SSH 失败看 stderr）。

## 3. 恢复演练 Runbook（只读派生节点）

> 铁律：只恢复到**新建的派生数据集**（如 `tank/lims-restore-<日期>`），
> 目标已存在或等于源数据集时脚本直接拒绝。不碰现网 `tank/lims`。

### 3.1 演练步骤

1. 从备份台账选一个成功快照，取出 `snapshot` 与 `memory_count`：
   ```sh
   tail -n 1 reports/backup_ledger.jsonl
   ```
2. 先看计划（默认 dry-run，不执行任何 zfs 命令）：
   ```sh
   python scripts/restore.py \
     --snapshot tank/lims@hourly-20261217100000 \
     --target tank/lims-restore-20261217 \
     --expected-count 1287
   ```
3. 真执行（要求：有只读 SQLite 派生库路径，或自行注入计数器）：
   ```sh
   python scripts/restore.py \
     --snapshot tank/lims@hourly-20261217100000 \
     --target tank/lims-restore-20261217 \
     --expected-count 1287 \
     --db /mnt/lims-restore-20261217/lightmem.sqlite \
     --execute \
     --ledger reports/restore_drills.jsonl
   ```
   脚本依次执行：`zfs list`（确认目标不存在）→
   `zfs clone -o readonly=on <snapshot> <target>` →
   `zfs get -H -o value readonly <target>`（必须为 `on`）→
   统计派生库 `SELECT COUNT(*) FROM memories` 并与 `--expected-count` 比对。
4. 退出码：`0` 一致（`matched=true`）；`1` 条数不一致（`ok=false`，看
   `expected_count`/`actual_count`）；`2` 参数/执行错误（含目标已存在、只读未生效）。
5. 演练记录落 `reports/restore_drills.jsonl`（字段：`ts`/`snapshot`/`target`/
   `read_only`/`expected_count`/`actual_count`/`matched`/`ok`/`rollback_cmd`）。

### 3.2 恢复后验证

- 只读性：`zfs get -H -o value readonly <target>` 为 `on`；
- 条数一致：`actual_count == expected_count`（与备份台账 `memory_count` 同源）；
- 抽样校验：在派生节点起临时只读 lightmem 或直接查 SQLite 抽样比对记忆正文；
- 确认恢复期间现网 `tank/lims` 未被改动（演练前后 `zfs list -t snapshot tank/lims` 对照）。

### 3.3 回滚（演练清理）

```sh
python scripts/restore.py --snapshot tank/lims@hourly-20261217100000 \
  --target tank/lims-restore-20261217 --rollback --execute
# 等价：zfs destroy -r tank/lims-restore-20261217
```

- 派生节点恢复/演练完成后**必须销毁**，释放空间并避免误挂载；
- 销毁前确认目标是 `*-restore-*` 派生命名，禁止对 `tank/lims` 执行 destroy。

### 3.4 真回滚现网（仅在灾难恢复、经人工确认后）

> 这是破坏性操作，不属于自动链路。先保全现场（拍照/记录当前快照），
> 由人工执行 `zfs rollback -r tank/lims@<snap>` 后重启 lightmem 并核对 /healthz 与记忆条数。
> 灯台/看门狗不自动执行此步骤。

## 4. 故障排查

| 现象 | 排查 | 处置 |
|---|---|---|
| `SSH 免密预检失败` | `ssh -o BatchMode=yes fb98 true` 手动验证 | 修密钥/known_hosts 后重跑；退出码非 0 已触发告警 |
| `zfs_backup.sh 不存在` | 检查 `BEACON_ZFS_BACKUP_SCRIPT` / `BEACON_LIGHTMEM_DIR` | 指到 lightmem/scripts/zfs_backup.sh |
| 备份 `timed_out=true` | 检查网络/容灾机负载 | 调大 `--timeout`，确认增量是否卡住 |
| `记忆条数获取失败` | 检查 lightmem REST / token / tenant+user | 修通后重跑；或临时 `--memory-count N` |
| 恢复 `目标数据集已存在` | 查 `zfs list -t all <target>` | 换新派生名，或先确认后 `--rollback --execute` 清理旧派生节点 |
| `只读属性未生效` | 检查 zfs 版本/属性 | 按提示 `zfs destroy -r <target>` 后重试 |
| 条数不一致 | 对比 `expected_count`/`actual_count` | 保留派生节点取证，别销毁；查备份是否截断或查错库 |

## 5. 演练验收清单

- [ ] `scripts/backup.py all` mock 测试 28 例全绿（成功/失败/超时/去重/SSH 预检）
- [ ] `scripts/restore.py` mock 测试全绿（只读 clone/拒绝覆盖/条数校验/回滚）
- [ ] 真机备份演练一次：台账出现 `ok=true` 条目且 `memory_count` 与 export 一致
- [ ] 真机恢复演练一次：只读派生节点建立、条数一致、记录落 `restore_drills.jsonl`
- [ ] 演练后派生节点已销毁，现网数据集与快照未被改动

> AI生成