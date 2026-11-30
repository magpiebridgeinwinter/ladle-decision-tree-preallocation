# 钢包配包扰动响应 P3：执行器腾挪能力 技术设计

> 版本 v1.0　日期 2026-11-30　对应需求：[ladle-repair-repair-escape-requirements.md](ladle-repair-repair-escape-requirements.md)
> 新增 `ladle_preallocation/ladle_repair/escape.py`，改动 `baseline.py` / `evolve.py` / `scenarios.py`，新增 `tests/test_repair_escape.py`

## 1. 核心结论：问题不是“包不够”，是“碎片化”

P1 里 10 个人工规则失败的场景，看上去像“钢包不够用”。量化之后并非如此：

| 指标 | 数值 |
| --- | --- |
| 每个被逐出炉次的占用时长 | 2.8 – 5.5 h |
| 该窗口内同时在用的炉次数 | 25 – 33 |
| 全池钢包数 | 21 – 22 |
| **全天峰值占用 / 钢包数** | **平均 0.758，102 个场景无一个真正饱和** |

也就是说：**总量够，但没有一段连续 3–5 小时的空位**。每个钢包在关键时段都被一段长占用切走，中间的空隙只能塞进更短的炉次。CP-SAT 的做法不是“找到空包”，而是把若干炉次整体重排一次。

因此单步腾挪（挪开一个占位）在真实数据上 0 次成功——测试里也记录了这一点。需要的是**有界的链式迁移**。

## 2. 算法

### 2.1 主函数 `find_ejection`

对每个候选钢包，尝试“清空它”，取迁移数最少、且尽量落在原配包上的方案。

```
for each ladle L not already holding the blocked heat:
    trial = copy(assignments)
    if not _clear(plan, trial, blocked_heat, L, ctx): continue
    moves = diff(assignments, trial)          # 从两份分配表反推，不靠累积列表
    keep best by (len(moves), -#original_bindings, L)
```

### 2.2 `_clear`：递归腾空

```
occupants = 所有与 blocked_heat 占用重叠、且当前在 L 上的炉次
for occupant in sorted(occupants, by blow time):
    if occupant in seen:            return False   # 环，放弃
    if occupant in locked:          return False   # 已执行/已确认，不动
    if movable and occupant not in movable: return False
    if occupant.blow_at < blocked_at - lookback: return False   # 太早，别动
    target = _target(...)           # 递归
    if target is None:              return False
    trial[occupant] = target
```

### 2.3 `_target`：先找空地，再递归

1. 先扫一遍，有**任何**直接可行的包就用（一次到位，链长 1）；
2. 都不行且还有深度预算，才对每个候选包做**投机式**递归：在 `trial` 的副本上清，成功才把副本合回。失败不留半成品。

### 2.4 三个护栏

| 护栏 | 作用 | 测试 |
| --- | --- | --- |
| `locked` | 已执行/已确认炉次永不被挪 | `test_locked_heats_are_never_moved` |
| `lookback_seconds`（默认 3 h） | 不追溯太早的已稳定安排 | `test_lookback_excludes_remote_occupants` |
| `seen` 集合 | 防止 A→B→A 的震荡，保证终止 | 深度为 0 时退化为单步 |

`_fits` 内部已调用 `usability_violation`，所以禁用包和降级包天然不会成为迁移目标。

### 2.5 从分配表反推移动，而不是累积列表

实现过程中踩到的真实 bug：递归里的 `moves` 列表会和最终 `trial` 不一致——同一个炉次可能在嵌套里被挪两次，列表留下两条矛盾的记录，导致把两个炉次放到同一个包上。

修正方式是**只从 `diff(before, after)` 推导迁移**。这条经验写在这里，因为任何“递归里维护增量列表”的改法都会重现它。

## 3. 接口改动

| 位置 | 改动 |
| --- | --- |
| `baseline._repair` | 新增 `allow_moves` / `log`；无候选时调用 `find_ejection` |
| `baseline.repair_*` | 三个公开函数转发这两个关键字，默认关闭 |
| `evolve.repair_with_score` | 同样接入；腾挪后**重建** `LadleState`（占用簿是增量的，挪动后必须重算） |
| `scenarios._best_over_levels` | 返回第 4 个值 `ejections`；各层分别记录，取最优层 |
| `scenarios.run_ladle_scenario` | 新增 `allow_moves`；输出每个方法的 `ejections` 与 `ejected_heats` |
| `scenarios.summarize_ladle` | 新增 `ejections` 统计块 |
| CLI | `--allow-moves`；输出文件名前缀 `ladle_moves_`，不覆盖 P1 存档 |

默认全部关闭，因此 P1 的行为与结果完全可复现（已验证）。

## 4. 结果（真实 PLAN，102 个场景）

| 方法 | 可行率 | 平均改包 | 最大改包 | 平均耗时 |
| --- | --- | --- | --- | --- |
| 原包优先（P1） | 90.2% | 1.52 | 5 | 0.002 s |
| **原包优先（P3）** | **100%** | 1.90 | 8 | 0.074 s |
| 最大余量（P3） | 100% | 1.92 | 9 | 0.237 s |
| 最少占用（P3） | 100% | 1.90 | 8 | 0.075 s |
| CP-SAT（参照） | 100% | 1.81 | 7 | 0.017 s |

按扰动类型（三条人工规则一致 / CP-SAT）：

| 类型 | P1 可行率 | P3 可行率 | P3 平均改包 | CP-SAT 改包 |
| --- | --- | --- | --- | --- |
| 不可用 | 97.9% | **100%** | 1.10 | 1.10 |
| 损坏 | 70.8% | **100%** | 4.33 | 3.96 |
| 降级 | 93.3% | **100%** | 1.23 | 1.23 |

腾挪统计：408 次方法运行中 30 次用到腾挪，用到时平均挪 2.57 炉，最多 4 炉。

### 4.1 怎么读这组数

1. **可行率从 90.2% 提到 100%，代价是平均改包 +0.38。** 新增的改包几乎全部来自腾挪本身（30 次 × 2.57 炉 / 408 次 ≈ 0.19，剩余来自损坏场景里本来就需要多改几炉）。
2. **损坏场景是主战场**：可行率 70.8% → 100%，改包从 3.41 → 4.33。少了 29% 的“修不了”，多改 0.9 炉，这个交换在现场是可接受的——改包只是告知调度员，修不了就得出人工。
3. **CP-SAT 仍然略优（1.81 vs 1.90）**：链式迁移是贪心、单向、有界的，CP-SAT 是全局最优。差距 0.09 炉，约 5%。这说明 P3 已经把这个结构性差距基本补平，剩下的不值得再用回溯搜索去追。
4. **`max_slack` 略差且慢**：它的评分偏好会把迁移导向余量更大的包，链更长（最长 4 级），单场景最慢 7.8 s。这是规则本身的性质，不是 bug——报告里应当说明。

### 4.2 剩余 3 个“需人工复核”

P1 里就有的 3 个不可用场景，属于“检修开始时钢包还在服务快照前已开吹的炉次”。这类冲突不可能通过重配解决，系统如实标出。P3 不影响它们。

## 5. 测试（14 项）

| 组 | 覆盖 |
| --- | --- |
| 原语 | 半开重叠、占用含周转、`_fits` 边界、`apply_ejection` 只动被挪炉次 |
| 护栏 | `locked` 不动、lookback 排除、禁用包不作目标 |
| 代价与确定性 | 被挪炉次计入 changed、两次运行结果相同 |
| 兼容 | 默认关闭、无扰动时不产生腾挪 |
| 真实效果 | 4 个 P1 失败场景：无腾挪必失败 → 有腾挪可解且重放干净；三条规则一致；进化执行器同样可行 |

变异验证：把递归深度置 0 → 3 项失败；允许挪动 locked 炉次 → 1 项失败。

## 6. 已知局限

1. **贪心且有界**：深度上限 3、lookback 3 h，超出的场景仍可能无解。当前 102 个场景里未触发。
2. **不看全局最优**：链式迁移只保证“能解”，不保证“改包最少”。与 CP-SAT 差约 5%。
3. **`max_slack` 的链偏长**：规则偏好与链长没有耦合，长链会让单场景耗时升到秒级。若上生产需要加链长惩罚。
4. **腾挪仍改变未受影响炉次**：这是 P3 的立意，但也意味着下发前必须让调度员看到 `ejections` 清单逐条确认。
