# 项目进度

**最后更新：2026-11-30**

## 一、当前状态

| 模块 | 状态 | 说明 |
|------|------|------|
| 钢包配包核心决策树 | ✅ 生产就绪 | `ladle_preallocation/decision_tree/`，416 炉次真实数据测试通过 |
| 钢包配包扰动响应 | 🚧 研究阶段 | `ladle_preallocation/ladle_repair/`，推迟扰动 + 钢包侧扰动（P1）+ 腾挪修复（P3）已跑通，时间侧扰动待补充 |
| 评分函数进化框架 | ✅ 完成 | `ladle_preallocation/research/`，支持 EoH 与 GP 两条路径 |
| 测试覆盖 | ✅ 509 项通过（全量） | 钢包相关：`test_ladle_repair*`、`test_ladle_disturbance`、`test_repair_escape`、`test_ladle_sequence_mixed` |

## 二、最近完成（2026-11-11 至 2026-11-24）

### 2.1 EoH 装箱基准复现（11-11 完成）

- **目的**：在公开装箱数据上校准评价器
- **结果**：Best Fit 2067.0 箱、FunSearch 2001.4 箱，与官方逐值一致；EoH 单次运行测试集 2.73%，20 次交流预算
- **位置**：`outputs/eoh_repro_20261111/`（本地）

### 2.2 钢包配包扰动响应链路（11-18 至 11-24）

- **实现内容**：
  - 7 维候选特征：前序余量、后继余量、是否原包、后继服务数、已占用次数、最小余量、是否新启用
  - 三条人工规则改写为统一评分函数
  - 推迟扰动的影响识别（S0/S1/S2 三级）与独立重放校验
  - GP 进化与连续扰动序贯目标
- **数据**：PLAN 真实生产计划 2026-03-06 至 03-09，每天 84–99 炉、21 个钢包
- **结果**：
  - 单次扰动目标：GP 收敛到"原包优先"，4.42 次改包，不如人工 4.25 次
  - 连续 6 次推迟累计目标：4 个种子均值 62 次对人工 120 次，降 48%
- **模块**：`ladle_preallocation/ladle_repair/`
- **测试**：17 项通过，覆盖非有限分数拒绝、形状校验、越权访问、占用推进、独立重放

### 2.3 P1 钢包侧扰动（11-30 完成）

- **文档**：[需求](docs/ladle-repair-ladle-disturbance-requirements.md)、[技术设计与结果](docs/ladle-repair-ladle-disturbance-design.md)
- **实现**：钢包不可用区间、损坏（至日终，可 `return_ladle` 送修提前返回）、包况降级（带生效时刻）；四个可行性消费点共用 `usability_violation`；`infeasible_facts` 显式暴露落在已执行炉次上的冲突
- **数据发现**：全局“钢包等级 ≥ 要求等级”被真实数据证伪（原方案每天 8–24 炉违规），降级改用局部的降级区间假设 A1
- **结果**（102 场景）：人工规则可行率 90.2%，损坏场景仅 70.8%；CP-SAT 100%。失败全部是“没坏就不动”无法腾位置，CP-SAT 每次多挪 1–2 个未坏炉次；都可解时四种方法改包数相同（1.52）
- **兼容**：时间扰动基准输出逐字节不变；同种子两次运行 summary 逐字节一致

### 2.4 P3 执行器腾挪能力（11-30 完成）

- **文档**：[需求](docs/ladle-repair-repair-escape-requirements.md)、[技术设计与结果](docs/ladle-repair-repair-escape-design.md)
- **根因**：P1 的失败不是钢包不够（全天峰值占用仅 75.8%），而是碎片化——没有连续 3–5 h 空位，单步腾挪 0 次成功
- **实现**：有界链式迁移（`escape.py`），先找空地再递归，护栏为 locked / 3 h lookback / 环检测；迁移从分配表差异反推
- **结果**：可行率 90.2% → **100%**（损坏场景 70.8% → 100%），平均改包 1.52 → 1.90；CP-SAT 1.81，差距约 5%
- **兼容**：默认关闭；关闭时与 P1 结果逐值一致（仅新增 `ejections` 统计字段）

### 2.5 混合扰动下的连续重配复测（11-30）

- **文档**：[结果与结论](docs/ladle-repair-sequence-mixed-result.md)
- **动机**：原“连续扰动降 48%”建立在“只有推迟、不能腾挪”的前提上，P1/P3 之后必须重测
- **修正**：序列实验原先把既成事实违规算作规则失败，改为只统计非锁定炉次的残留违规
- **结果**：混合扰动下最优人工规则是**原包优先**（175 次），不是留余地的最大余量（459 次）；腾挪在纯推迟下 0 次触发，只救活了最少占用规则
- **影响**：原先“降 48%”的表述需撤回，改为“混合扰动下进化能否超过原包优先”，待下一步验证

### 2.6 P3.5 混合条件下重跑进化（11-30）

- **结论**：混合扰动下进化规则**优于**最优人工规则；稳定区间 −10%~−17%，最好一次 −53%
- **方差**：5 个种子测试集 42–80，训练集最优的种子并非测试集最优，存在过拟合
- **形态**：稳定收敛到 `is_baseline × slack_after + is_baseline`，是原包优先的精细化
- **入口**：`python -m ladle_preallocation.ladle_repair.evolve_sequence --ladle-events --allow-moves`
- **当日总结**：[docs/daily/2026-11-30-summary.md](docs/daily/2026-11-30-summary.md)

## 三、下一步工作（详见飞书文档）

**飞书文档**：[钢包配包扰动响应：现状盘点与分阶段工作计划](https://scn7513emwn2.feishu.cn/wiki/XCTtwP45ii3VHUk0yu2cCDInnZd)

| 阶段 | 任务 | 预计时间 |
|------|------|----------|
| ~~P1~~ | ~~补钢包侧扰动：不可用、损坏、包况降级~~ | ✅ 11-30 完成 |
| P2 | 补时间侧扰动：转炉延迟、连铸延迟、插单 | 1 周 |
| ~~P3.5~~ | ~~混合条件下重跑进化规则~~ | ✅ 11-30 初测完成，待扩种子与消融 |
| ~~P3~~ | ~~执行器腾挪能力~~ | ✅ 11-30 完成（特征显式化并入 P6 消融） |
| P4 | 大模型进化对比（需网关密钥） | 待定 |
| P5 | 打通生产接口 | 1 周 |
| P6 | 扩规模与消融实验 | 2 周 |

**关键决策点**：
1. ~~钢包损坏的业务口径~~：P1 已用同一数据结构同时支持两种口径，不再阻塞
2. P5 优先级：先接口演示 vs 先算法扎实
3. 网关密钥：P4 依赖项

## 四、目录结构

```
ladle_preallocation/
├── decision_tree/        # 核心决策树（生产）
├── ladle_repair/         # 扰动响应（研究）
│   ├── PROGRESS.md      # 子模块进度
│   ├── features.py      # 7 维候选特征
│   ├── evolve.py        # GP 进化
│   ├── sequence.py      # 连续扰动
│   └── ...
├── research/             # 评价器与进化框架
│   ├── binpacking.py    # 装箱同构基准
│   ├── resources.py     # 钢包配包接口
│   └── evolution.py     # 统一进化循环
└── ...

tests/
├── test_ladle_repair.py          # 核心测试 11 项
└── test_ladle_repair_evolution.py # 进化测试 6 项

outputs/                   # 本地实验输出（不提交）
├── eoh_repro_20261111/   # EoH 装箱复现
├── ladle_repair_*/       # 配包进化实验
└── weekly_*/             # 周报（临时）
```

## 五、复现实验

### 5.1 装箱基准（EoH 复现）

```bash
# 评价器校准
python -m ladle_preallocation.research.binpacking \
  --mode check --output outputs/eoh_repro_check/

# EoH 单次运行（20 次交流）
python -m ladle_preallocation.research.evolution \
  --problem binpacking --method eoh --budget 20 \
  --output outputs/eoh_single/
```

### 5.2 钢包配包进化

```bash
# 单次扰动（无改进）
python -m ladle_preallocation.ladle_repair.evolve \
  --train-days 2026-03-06 2026-03-07 \
  --test-days 2026-03-09 --budget 60 --seeds 2

# 连续扰动（48% 改进）
python -m ladle_preallocation.ladle_repair.evolve_sequence \
  --train 2026-03-06:0 2026-03-06:1 2026-03-07:0 2026-03-07:1 \
  --test 2026-03-08:0 2026-03-08:1 2026-03-09:0 2026-03-09:1 \
  --budget 40 --seeds 4
```

### 5.3 钢包侧扰动基准（P1）

```bash
python -m ladle_preallocation.ladle_repair.scenarios --disturbance ladle --out outputs/ladle_repair_ladle_p1
```

### 5.4 腾挪基准（P3）

```bash
python -m ladle_preallocation.ladle_repair.scenarios --disturbance ladle --allow-moves --out outputs/ladle_repair_ladle_p3
```

## 六、已知限制

1. **扰动类型窄**：时间推迟与钢包侧扰动已建模；转炉延迟/连铸延迟/插单未建模
2. **规则取舍偶然**：进化规则只学到"优先原包"，保留不下时依赖编号顺序
3. **未接生产接口**：独立脚本，未与 `disturbances` API 打通
4. **腾挪贪心且有界**：深度 3、lookback 3 h，超出仍可能无解；与 CP-SAT 差约 5%
5. **样本量小**：训练 2 天、测试 2 天、每序列 6 次推迟

## 七、论文与汇报材料

| 文档 | 位置 | 状态 |
|------|------|------|
| 周报 11-11 EoH 复现 | 桌面 `2026-11-12-EoH复现.docx` | ✅ 定稿 |
| 周报 11-24 配包进化 | 桌面 `2026-11-24-真实计划上的配包规则进化.docx` | ✅ 定稿 |
| 飞书工作计划 | [链接](https://scn7513emwn2.feishu.cn/wiki/XCTtwP45ii3VHUk0yu2cCDInnZd) | ✅ 已发布 |
