# crypt-copy · 多交易所跟单模拟盘 & MOM 绩效轮换系统

一套面向加密货币合约跟单的 **多交易所模拟盘 + MOM（Manager of Managers）量化 HR 管理系统**，覆盖 **OKX、Binance、Bybit、Bitget** 四大 CEX 以及 **Hyperliquid（DEX 单人 / 多人共振 / 链上金库）**，打通「多渠道招人雷达 → 公开持仓核验 → 隔离账本跟单 → 全员绩效评比 → 优胜涨薪/降权 → 淘汰冷却与复评回流」完整闭环。

> **安全边界**：本仓库**只存纯代码与脱敏模板**；所有密钥（`*.env`）、实盘模拟账本（`state_*.json`、`trades_*.jsonl`、`hl_ledger.db`）和日志均存放在运行目录外，并由 `.gitignore` + `sync_push.sh` 内置敏感词强检拦截防泄密。

---

## 一、系统架构

```text
  多渠道招人雷达（每 4~6h 自动扫描）          执行引擎（隔离账本 · 独立风控）
  ├─ Binance 90D (positionShow=True)        ├─ CEX 6 席固定资金池（6,000 U 席位继承）
  ├─ Bybit 300人 (Chromium CDP + 公开仓校验)  │   ├─ bot.py          (OKX)
  ├─ Bitget 直连 (30d回撤 + currentList校验)  │   ├─ binance_bot.py  (Binance)
  ├─ OKX 榜单扫描                            │   ├─ bybit_bot.py    (Bybit)
  └─ Hyperliquid 四层扫描 + Hyperdash 聪明钱  │   └─ bitget_bot.py   (Bitget)
                     │                      ├─ DEX 单人 6 席：hl_paper_bot.py (v2.5-revB)
                     ▼                      ├─ HL 共振策略：hl_resonance_bot.py
          统一 100 分制 S/A/B/C 候补池        └─ HL 金库模拟：hl_vault_monitor.py
                     │                                     │
                     └──────────────► Web 监控看板 ◄────────┘
                                  dashboard.py (:9128)
                          总盈亏/持仓饼图 · 全员绩效榜 · 人工审批
```

---

## 二、目录结构

| 目录 / 文件 | 说明 |
|---|---|
| `engines/` | 全部交易引擎、多渠道招人雷达、风控账本、资金池与审批轮换脚本（对应生产目录 `/home/opc/okx-paper-copy/`） |
| `dashboard/` | Web 实时监控看板 `dashboard.py` 与行情/账户辅采脚本（对应生产目录 `/home/opc/okx-copywatch/`） |
| `systemd/system/` | 系统级服务与定时器脱敏模板（`okx-web`、`hl-paper-copy`、`hl-resonance-copy`、`hl-vault-paper`、`hl-daily-pipeline`） |
| `systemd/user/` | 用户级定时器脱敏模板（`okx-multi-scout`、`okx-bybit-sync`、`okx-rebalance-*`、`okx-rotate-daily`） |
| `config/` | 环境变量配置示例 `webhook.env.example`（不含真实 Webhook） |
| `scripts/sync_push.sh` | 一键将生产目录代码同步至本仓库 → 敏感词强检 → `py_compile` → `git commit && push` |
| `scripts/deploy.sh` | 一键 Python + JS 语法校验 → 发布代码至生产目录 → 按需重启服务 |

### 核心引擎速查
- **跟单引擎**：`bot.py`（OKX）、`binance_bot.py`（Binance）、`bybit_bot.py`（Bybit，经 `muse-chromium` 单标签页 + `/tmp/bybit_cdp.lock` 串行拉取，行情联采 OKX/Bitget/Gate 1,194 标的）、`bitget_bot.py`（Bitget 纯直连 HTTP + 原生 914 标的标记价）、`hl_paper_bot.py`（Hyperliquid 单人 `v2.5-revB`）、`hl_resonance_bot.py`（HL 共振）、`hl_vault_monitor.py`（HL 链上金库排雷与 1:1 模拟）。
- **招人雷达**：`multi_channel_scout.py`（Binance / Bitget / Hyperdash，带失败保留上次有效数据防冲刷保护）、`bybit_sync.py` + `bybit_cdp_pull.py`（Bybit 300 人 + 公开持仓实测）、`hl_leader_scan.py` + `hl_criteria.py`（HL 四层筛选）。
- **HR 与风控中枢**：`okx_pool_engine.py`（CEX 固定资金池、优胜涨薪倍率、四所自动补位、分级冷却与每周末位挑战者检测）、`okx_approval.py`（CEX 四所联合候补池、人工审批上下岗、退役复评回收）、`hl_rebalance.py` + `hl_approval.py` + `hl_ledger.py` + `hl_risk.py`（HL 体检、审批与跨进程原子风控锁）。

---

## 三、核心交易与风控规则

### 1. 全平台统一入场与止损纪律
| 引擎 | 新上岗存量旧仓处理 | 杠杆上限 | 仓位/敞口约束 | 止损与熔断 |
|---|---|---|---|---|
| **Hyperliquid (`hl_paper_bot.py`)** | 全量忽略存量旧仓 | `3x` | 单仓 ≤15% / 总仓 ≤30% / 总计划止损风险 ≤6%；跨账户单币同向原子锁（2.5% 风险 / 35% 名义） | 单仓 `-20%` 硬止损；净值 `<92%` 或峰值回撤 `≥8%` 或带单员权益 `<15,000 U` 盘中自动熔断 |
| **Bybit (`bybit_bot.py`)** | 全量忽略存量旧仓 | `3x` | 总保证金预算 15% / 单仓 8%（最坏总止损风险封顶 3%）；总名义 ≤3x | 单仓保证金 `-20%` 主动止损（触发后自动锁入防重入）；`-90%` 强平口径 |
| **Bitget (`bitget_bot.py`)** | 全量忽略存量旧仓 | `3x` | 总保证金预算 15% / 单仓 8%；总名义 ≤3x | 同上（纯直连 HTTP，零浏览器依赖） |
| **Binance (`binance_bot.py`)** | 全量忽略存量旧仓 | `5x` | 按带单员真实保证金占比跟仓 × 优胜涨薪倍率；总名义 ≤3x / 单笔 ≤现金 40% | 单仓保证金 `-20%` 主动止损 |
| **OKX (`bot.py`)** | 全新账本全量忽略存量旧仓 | 可配 | 按带单员自有本金占比跟仓 × 优胜涨薪倍率；总名义 ≤3x | 单仓保证金 `-20%` 主动止损；`-90%` 强平口径 |

### 2. HR 绩效闭环（优胜涨薪 · 淘汰 · 挑战者 · 回流）
- **四档实盘「优胜涨薪 / 降权」倍率**（真实乘入下单保证金，严守硬止损与敞口上限）：
  - **CEX（`okx_pool_engine.py`）**：本任 `≥+15%` 且当前回撤 `≤8%` → **S 级 `1.50x`**；`≥+5%` 且回撤 `≤6%` → **A 级 `1.25x+`**；正常/新人封顶 `1.00x`（亏损绝不放大）；本任亏 `≥3%` 或峰值回撤 `≥8%` 或水下破均线 2% → **C 级 `0.50x`**。
  - **DEX（`hl_paper_bot.py`）**：ROI `≥+8%`、回撤 `≤3%`、≥3 平仓 → **S 级 `1.50x`**（单仓/总仓上限放宽至 22%/40%）；ROI `≥+3%`、回撤 `≤2.5%`、≥2 平仓 → **A 级 `1.25x`**；ROI `≤-2%` 或回撤 `≥4%` → **C 级 `0.60x`** 自动缩仓。
- **双轨淘汰机制**：
  - **底线止血**：触发净值硬止损（CEX `<85%` / HL `<92%`）、大回撤或风格漂移时自动预警/熔断退出。
  - **末位挑战者提醒（每周限 1 席 · 人工确认）**：在岗满 **14 天** 且位列末位、本任收益 **`< +2%`**（或在岗满 **10 天** 连续 0 持仓 0 平仓），且候补池存在 **S/A 档（≥65 分）公开持仓挑战者**时，看板亮起紫色换防建议条并每周最多推一次飞书提醒，不自动强踢未违纪员工。
- **分级冷却期与四所复评回流**：
  - 无亏主动让位（`pnl ≥ 0`）：冷却 **3 天**；实亏淘汰：冷却 **30 天**。
  - OKX / Binance / Bybit / Bitget 四所统一接入复评回收（`resurrect_set`），冷却期满后若最新榜单仍过线且公开持仓，自动回流候补池。

---

## 四、Web 监控看板功能（`dashboard/dashboard.py`）

1. **顶部总览双栏**：左侧 2×2 实时汇总全盘总本金、总权益、含前任累计净盈亏、现役本任盈亏（已实现/浮盈/手续费）及 CEX / HL 分板块贡献；右侧纯 SVG **全盘持仓结构甜甜圈饼图**（支持 `按币种` / `多空比` / `按板块` 切换，自动合并同标的并展示多空净敞口）。
2. **🏆 全员绩效评比榜**：CEX 单人 + DEX 单人 + HL 共振 + HL 金库跨市场横向 PK，支持按板块筛选，展示实盘涨薪倍率、统一 0–100 绩效分、回撤、胜负与手续费磨损。
3. **DEX / CEX 轮换审批与折叠退役名单**：展示四所联合替补池、一键审批上下岗、每周末位挑战者建议条，以及默认折叠的历史已退役名单（含 `♻️ 可回收` 标识）。
4. **HL 金库稳健排行筛选** & **🔭 多渠道招人雷达**（Binance / Bitget / Hyperdash / Bybit 四标签页）。

---

## 五、定时巡航时间表（北京时间 CST）

| 时间 (CST) | 定时任务 | 作用 |
|---|---|---|
| `00:30 / 04:30 / 08:30 / 12:30 / 16:30 / 20:30` | `okx-bybit-sync.timer` | 每 4 小时经 `muse-chromium` 同步 Bybit 300 人榜与公开持仓校验 |
| `02:15 / 08:15 / 14:15 / 20:15` | `okx-multi-scout.timer` | 每 6 小时扫描 Binance 90D + Bitget（含 30d 回撤/公开仓）+ Hyperdash 聪明钱 |
| `08:15`（每日） | `hl-daily-pipeline.timer` | 串行执行 HL 扫描 → 体检预警 → 周日共振池换池 |
| `09:05`（每日） | `okx-rebalance-daily.timer` | CEX 每日体检 |
| `09:10`（每日） | `okx-rotate-daily.timer` | CEX 每日榜单轮换扫描 |

---

## 六、日常运维与代码维护

### 1. 生产改完代码 → 一键检查并存档到 GitHub
```bash
/home/opc/crypt-copy/scripts/sync_push.sh "feat: 改动说明"
```
自动执行：同步最新代码与脱敏 systemd 模板 → 敏感词防泄密扫描 → `py_compile` → `git commit && git push origin main`。

### 2. 本地修改推上 GitHub → 在服务器一键发布
```bash
cd /home/opc/crypt-copy && git pull
./scripts/deploy.sh web   # 可选参数：none | web | hl | all
```
发布前自动完成全部 Python 文件语法检查 + 看板前端 `<script>` 的 `node --check` 校验。

### 3. 常用服务状态检查
```bash
# 核心系统服务（看板 + HL 三引擎）
systemctl is-active okx-web.service hl-paper-copy.service hl-resonance-copy.service hl-vault-paper.service

# 现役 CEX 6 席跟单机器人
systemctl --user list-units "okx-paper-*.service" --no-pager

# 全部定时器排期
systemctl list-timers "hl-*" --no-pager
systemctl --user list-timers "okx-*" --no-pager
```
