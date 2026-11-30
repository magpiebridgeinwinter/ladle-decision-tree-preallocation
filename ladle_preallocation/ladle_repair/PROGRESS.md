# ladle_repair 模块进度

**钢包配包扰动响应与规则自动进化**

## 模块职责

在生产计划发生扰动时（炉次推迟、钢包损坏、设备故障等），自动识别受影响范围、修复配包方案，并通过搜索自动改进评分规则。

**核心设计原则**：
- 可行性判定（工艺、时间、占用）固定在执行器中，规则无法绕过
- 评分函数只决定可行集合内部的排序
- 独立重放校验保证输出方案的合法性

## 已实现功能

### 1. 数据与扰动

| 功能 | 文件 | 说明 |
|------|------|------|
| 计划载入 | `model.py` | 从 PLAN Excel 载入四天真实数据，每天 84–99 炉、21 个钢包 |
| 扰动注入 | `model.py` | 单炉推迟、释放时间延长；钢包不可用、损坏、送修返回、包况降级（P1） |
| 场景生成 | `scenarios.py` | 推迟场景；钢包侧场景 `build_ladle_scenarios`（命中池、可复现） |

### 2. 影响识别与修复

| 功能 | 文件 | 说明 |
|------|------|------|
| 冲突检测 | `impact.py` | 独立重放找出时间、占用、钢包不可用、降级冲突；`infeasible_facts` 暴露已执行炉次上的冲突 |
| 范围传播 | `impact.py` | S0（直接冲突）→ S1（钢包链）→ S2（扩展） |
| 人工规则 | `baseline.py` | 三条：原包优先、最大余量、最少占用 |
| CP-SAT 参照 | `cpsat_repair.py` | 最少改动作为质量上界 |

### 3. 评分函数进化

| 功能 | 文件 | 说明 |
|------|------|------|
| 候选特征 | `features.py` | 7 维：前序余量、后继余量、是否原包、后继服务数、已占用次数、最小余量、是否新启用 |
| GP 搜索 | `evolve.py` | 表达式树、交叉与变异、单次扰动目标 |
| 连续扰动 | `sequence.py` | 同一班次连续 6 次推迟，状态传递到下一步 |
| 序贯目标 | `evolve_sequence.py` | 训练适应度 = 累计改包数 + 1000 × 不可行次数 |

## 测试覆盖

**73 项测试通过**（`tests/test_ladle_repair*.py` 17 项 + `tests/test_ladle_disturbance.py` 42 项 + `tests/test_repair_escape.py` 14 项）

| 类别 | 测试项 |
|------|--------|
| 特征与规则 | 特征宽度匹配、人工规则合法性、原包优先优于忽略原包 |
| 执行器 | 输出通过独立重放、锁定炉次作为事实、非有限分数拒绝、形状错误拒绝 |
| 安全性 | 规则无法访问文件系统 |
| 占用 | 钢包占用日历正确阻止后继炉次 |
| 影响识别 | 冲突识别非空、改包数计算正确 |

## 当前结论

### 单次扰动目标（无改进）

- **数据**：训练 03-06/07，测试 03-09，各 12 个场景
- **结果**：GP 收敛到"原包优先"，训练 4.42 次改包，不如人工 4.25 次
- **原因**：原方案已是该目标下的近似最优

### 连续扰动目标（48% 改进）

- **数据**：训练 03-06/07（各 2 个序列），测试 03-08/09（各 2 个序列），每序列 6 次推迟
- **结果**：4 个种子均值 62 次对人工 120 次，降 48%；16 次单序列比较中 11 次更好、2 次持平、3 次更差
- **结论**：连续扰动下"为后续留余地"的策略获得回报

### 钢包侧扰动（P1，11-30）

- **数据**：四天 × 三个快照，102 个命中场景（不可用 48、损坏 24、降级 30）
- **结果**：人工规则可行率 90.2%（损坏 70.8%），CP-SAT 100%；都可解时四种方法改包数相同
- **结论**：失败全部来自"没坏就不动"无法腾位置；CP-SAT 每次多挪 1–2 个未坏炉次
- **详情**：[技术设计与结果](../../docs/ladle-repair-ladle-disturbance-design.md)

### 执行器腾挪（P3，11-30）

- **根因**：失败源于时间碎片化（峰值占用 75.8%），而非钢包不足
- **实现**：`escape.py` 有界链式迁移，护栏 locked / lookback / 环检测
- **结果**：可行率 90.2% → 100%，平均改包 1.52 → 1.90，CP-SAT 1.81
- **开关**：`--allow-moves`，默认关闭；输出前缀 `ladle_moves_`
- **详情**：[技术设计与结果](../../docs/ladle-repair-repair-escape-design.md)

### 混合扰动连续重配复测（11-30）

- **修正**：序列实验只统计非锁定炉次的残留违规，既成事实不算规则失败
- **结果**：混合扰动下最优是原包优先（175 次），最大余量 459 次；腾挪在纯推迟下 0 次触发
- **入口**：`python -m ladle_preallocation.ladle_repair.sequence_benchmark`
- **详情**：[结果与结论](../../docs/ladle-repair-sequence-mixed-result.md)

## 已知限制

1. **扰动类型窄**：时间推迟与钢包侧扰动已建模；转炉延迟、连铸延迟、插单未建模
2. **降级规则是假设**：真实数据无等级相容关系，降级使用局部假设 A1，结论只作敏感性分析
3. **规则取舍偶然**：进化规则只学到"优先原包"；保留不下时选谁依赖钢包编号顺序
4. **样本量小**：训练 2 天、测试 2 天、每序列 6 次推迟
5. **特征缺失**：未建模"该包未来需求度""换包连带影响数"

## 下一步工作

详见全局 `PROGRESS.md` 和[飞书工作计划](https://scn7513emwn2.feishu.cn/wiki/XCTtwP45ii3VHUk0yu2cCDInnZd)。

**P1 已完成（11-30）**。下一优先级 P2：时间侧扰动——转炉延迟、连铸延迟、插单；P3 需让执行器能主动腾挪未坏炉次。

## 使用示例

### 单次扰动进化

```bash
python -m ladle_preallocation.ladle_repair.evolve \
  --train-days 2026-03-06 2026-03-07 \
  --test-days 2026-03-09 \
  --budget 60 --seeds 2 \
  --out outputs/ladle_repair_evolution
```

### 连续扰动进化

```bash
python -m ladle_preallocation.ladle_repair.evolve_sequence \
  --train 2026-03-06:0 2026-03-06:1 2026-03-07:0 2026-03-07:1 \
  --test 2026-03-08:0 2026-03-08:1 2026-03-09:0 2026-03-09:1 \
  --budget 40 --seeds 4 \
  --out outputs/ladle_repair_sequence_v2
```

### 人工规则基准

```python
from ladle_preallocation.ladle_repair.evolve import BASELINES, build_instances, evaluate

# 构建训练场景
train = build_instances(("2026-03-06", "2026-03-07"), limit=12)

# 评价人工规则
for name, code in BASELINES.items():
    result = evaluate(code, train)
    print(name, result["mean_changed"], result["feasible_rate"])
```

### 连续扰动仿真

```python
from ladle_preallocation.ladle_repair.sequence import run_sequence
from ladle_preallocation.ladle_repair.evolve import BASELINES

# 单个序列
result = run_sequence(
    day="2026-03-08",
    score_code=BASELINES["keep_first"],
    event_count=6,
    seed=0
)
print(result.total_changed, result.feasible)
```

## 文件职责

| 文件 | 行数 | 职责 |
|------|------|------|
| `model.py` | 300 | DayPlan 数据类、Excel 载入、扰动注入 |
| `features.py` | 150 | 7 维特征定义、占用状态、特征矩阵构建 |
| `impact.py` | 320 | 冲突检测、范围识别、独立重放校验 |
| `baseline.py` | 210 | 三条人工规则 |
| `cpsat_repair.py` | 150 | CP-SAT 最少改动参照 |
| `evolve.py` | 490 | GP 搜索、单次扰动目标、CLI |
| `sequence.py` | 190 | 连续扰动链路、状态传递 |
| `evolve_sequence.py` | 200 | 序贯目标 GP、CLI |
| `scenarios.py` | 480 | 场景生成器 |
| `escape.py` | 190 | 腾挪：递归清空、迁移推导、护栏 |
| `sequence_benchmark.py` | 110 | 混合扰动 × 腾挪的四条件基准 |

**最后更新：2026-11-30**
