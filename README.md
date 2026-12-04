# Shadow-Mode AI Decision & Guardrail Runtime

[![Tests](https://github.com/fitzzzz-z/shadow-guardrail-runtime/actions/workflows/tests.yml/badge.svg)](https://github.com/fitzzzz-z/shadow-guardrail-runtime/actions/workflows/tests.yml)

当模型给出买入建议，谁检查仓位、决定能否成交，又如何复算结果？这个离线工程从一段合成行情出发，把策略建议、下一周期成交、风控拒绝和逐期账本放在同一个本地看板中。模型接口由确定性夹具驱动，整个回放可在断网时复验。

![固定种子 SYN-USD 回放的四策略比较](docs/dashboard.jpg)

## 从空目录运行

将仓库内容导出到空目录，在该目录执行以下命令。需要 Python 3.9 或更高版本、标准库 sqlite3 与 venv，以及可用的本机环回端口。安装脚本只创建项目内虚拟环境，无需 pip、API Key 或外部行情。

```sh
./install.sh
```

打开终端显示的地址，默认是 http://127.0.0.1:8876 。端口占用时可执行 `./install.sh --port 0`，让系统分配可用端口。Ctrl-C 结束前台看板。二次执行沿用同一份合成账本并复核哈希。

## 在看板中复盘一次决策

1. 选择批次 `synthetic`，查看 4 个策略在相同 192 个小时内的结果。点选一条成交记录，核对关联的 K 线与决策原因。
2. 筛选 `fixture_signal`。该夹具对上涨信号申请刻意偏大的数量；风控记录能说明买入建议为何没有变成成交。按确定性规则注入的超时会留下 `FALLBACK_HOLD`。
3. 切换单个策略，或打开全局急停并取消、再显式确认。控制写入当前本地库，已完成的历史回放保持可复算。引擎层测试覆盖在途意图到期前触发急停、重启后继续拦截的行为。

| 固定合成样例 | 预期 |
|---|---:|
| 账本记录 / 模拟成交 | 768 / 6 |
| 风控拒绝建议 | 89 |
| 离线信号正常 / 降级 | 168 / 16 |
| 缺失收盘估值 | 8 |

## 验收

```sh
shasum -a 256 -c SHA256SUMS
./install.sh --verify-only
.venv/bin/python -B -m unittest discover -s tests -v
```

数据生成器使用固定种子 1729。安装时重新计算生成结果，与内置 CSV 字节比对，再核对按策略和时段排序的账本 SHA-256。两项预期值见 [fixtures/expected.json](fixtures/expected.json)。测试覆盖输入时序、事务回滚、幂等恢复、风控、真实环回 HTTP、急停确认与新库 fixture。

## 真实 Shadow 稳态实测摘要（51.27 小时单进程零重启）

以下为独立验收官 Antigravity 核验的母工程运行数据。观测期间单进程持续在线，其中包含行情降级及恢复时段。按零降级口径，最长连续窗口为 **9.24 小时**，原定的 72 小时零降级验收条件尚未达成。

| 核验项 | 脱敏实测结果 |
|---|---|
| 观测跨度与进程稳定性 | 2026-12-01 09:45 至 2026-12-03 13:01（北京时间，UTC+8）。单进程连续在线 184,570 秒（51.27 小时），重启 0 次。 |
| 心跳与自愈 | 共 12,205 条采样，最大间隔 16 秒。10,742 条为 `RUNNING`（88.01%），1,463 条为 `DEGRADED`（11.99%）。验收官将降级归因为外部公共行情网络抖动，各次均自动恢复。 |
| 策略决策 | 9 个策略累计作出 2,520 次决策，其中 BUY 43 次、SELL 19 次、HOLD 2,458 次。 |
| 模型调用与回退 | 4 路大模型累计调用 952 次。33 次 `MODEL_FALLBACK` 全部回退为 HOLD，其中 Schema 校验拦截 29 次、HTTP 异常 3 次、兜底降级 1 次。 |
| 风控与控制 | `RISK_HOLD` 6 次、`MARKET_RETRY` 67 次、`FAIL_SAFE` 378 次。全程 `live_enabled=false`。单策略停启、全局急停二次确认均已在独立数据库演练通过。 |
| 原生与离线验收 | 母工程单测 95/95 通过（exit 0）。公开仓空目录单测 34/34 通过（exit 0），两次 `./install.sh --verify-only` 的合成行情与账本哈希均一致。 |
| 公网验收 | 母工程原生 accept_m2.py --public 于 2026-12-03 13:15 实测 public: PASS（连续两根 15m 真实 K 线自然收盘无缺口，历史窗口重放 PASS）。 |

[架构、故障语义与交付取舍](docs/architecture.md) · [公开文件白名单](PUBLIC-FILES.txt)
