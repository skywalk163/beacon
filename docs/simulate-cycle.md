# 灯台 Beacon · 分钟级全链路模拟验收

> 核心认知：**「你不在的时候公司是否还在运转」= 无人值守闭环，不等于「夜里跑」。**
> AI 时代以小时/分钟计量——白天随时触发一次完整闭环，几分钟出结论，发现问题立刻修、立刻再验。

## 一、它解决什么

传统「夜跑」把验证绑在 22:00、按天计，反馈周期太长。分钟级模拟把同一条链路压缩到 **约 25 秒**：

```
起本地 mock LLM → preflight 6/6 → run_night.sh 完整链路 → 双验收门禁 → 清理 mock → 结构化结论
```

产出三个独立结论，互不混淆：

| 字段 | 含义 |
|---|---|
| `ok` | 闭环链路通不通（preflight 过、夜跑跑完、mock 清理） |
| `gate_ok` | 验收门禁过不过（verify + verify_nogateway，cycle 模式） |
| `artifacts_ok` | 产物齐不齐（preflight.json / run_night.json / beacon.log） |

## 二、跑法

```bash
# 完整模拟（约 25 秒）
python scripts/simulate_cycle.py --json reports/simulate_cycle.json

# 快速自检（约 15 秒，只跑 preflight）
python scripts/simulate_cycle.py --quick
```

典型输出（节选）：

```json
{
  "steps": [
    {"step": "mock_llm", "ok": true, "port": 18099},
    {"step": "full_chain", "ok": true, "rc": 0, "gate_ok": true}
  ],
  "ok": true,
  "gate_ok": true,
  "artifacts_ok": true,
  "elapsed_s": 25.3
}
```

退出码：0=闭环通；1=链路断了。

## 三、前置条件

1. `.beacon-data/beacon.yaml` 的 `llm_url` 指向 mock 网关（`http://127.0.0.1:18099/v1`）
2. lightharness 已合入 T-1162/T-1163：`scripts/模拟大模型.py` 提供 OpenAI 兼容端点（含 `/models`）
3. lightmem token 在 Windows Credential Manager（CLI 启动时自动读取）
4. `BEACON_RUN_MODE=cycle` 已由 `simulate_cycle.py` 自动注入（无需手工设置）

## 四、cycle 模式与 night 模式的区别

| 判据 | night（默认，生产夜跑） | cycle（分钟级模拟） |
|---|---|---|
| 晨报领/完 | 必须 ≥ 5 | 无新卡周期（stats 全 0 + goals_done）时，晨报与 stats 一致即可 |
| `service_requests.jsonl` | 必须有 | mock 网关（18099）缺失时判 ok 并标注 `mock_trace_skipped` |
| 其它证据判据 | 不变 | 不变 |
| 反证 | `--min-claimed 5` 仍生效 | 真网关无 trace 仍判红、stats 非 0 仍要求真实数字 |

**门禁语义不降级**：cycle 只放宽「无新卡 + mock trace」两个特例，生产夜跑的判据逐字不变。

## 五、与 mock 数据的边界

mock LLM 不消耗真实 token，因此：
- ✅ 可验证：链路连通、preflight 放行、usage 落账、双验收门禁、产物归档
- ❌ 不可替代：真实成本阈值校准（mock 数据全是 0）、真实误拆率验证（mock 回复是固定短文本）

影子期（预算 / 知识注入）的最终校准仍需真实模型数据；分钟级模拟用于**快速发现链路问题**，不用于替代真实校准。

## 六、历史踩坑（供排障）

- **Windows PYTHONPATH**：POSIX 路径 `G:/...` 会让 `python -m beacon.cli` 报 `ModuleNotFoundError`；`run_night.sh` 已改为「已注入的原生 PYTHONPATH 优先」。
- **PowerShell 5.1 读 UTF-8 无 BOM 配置的中文注释会乱码**：`beacon.yaml` 注释一律用 ASCII。
- **DSH harness 下后台进程活不过父 shell**：mock 不能常驻，必须由模拟脚本在同进程内起→用→清。
- **Windows 无裸 `sh`**：测试用 `sh.exe` 发现逻辑（Git Bash 路径），找不到则跳过语法检查。

## 七、相关

- 工具源码：`scripts/simulate_cycle.py`
- 门禁判据：`scripts/verify_night_run.py` / `scripts/verify_nogateway.py`（`--mode cycle|night`）
- 接线卡：T-1163（mock `/models`）、T-1166（scheduler 自包含）、T-1167（cycle 门禁）
