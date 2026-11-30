# 钢包侧扰动响应 技术设计（P1）

> 版本 v1.1　日期 2026-11-30　对应需求：[ladle-repair-ladle-disturbance-requirements.md](ladle-repair-ladle-disturbance-requirements.md)
> 影响模块：`ladle_preallocation/ladle_repair/`（7 个文件）+ 新增 `tests/test_ladle_disturbance.py`
>
> v1.1 变更：实施中发现两处设计问题并已修正——等级规则改为降级区间（§2.4），降级增加生效时刻（§2.2）。结果见 §9。

## 1. 设计要点

一句话：**把"钢包可用性"做成 `DayPlan` 上的正交属性，而不是一种扰动类型。**

现有扰动原语只产出新的 `DayPlan`（`delay_heat` / `extend_release`），下游的 `analyze_impact` / `baseline` / `features` / `cpsat_repair` 都只认 `DayPlan`。所以钢包侧扰动不新增任何"扰动分支"，只往 `DayPlan` 加字段，再让四个可行性消费点经由**同一个入口** `usability_violation` 判定。这样：

- 时间扰动与资源扰动可以自由组合（P2 的复合扰动直接受益）；
- 不改执行器、规则加载器、进化循环的骨架；
- 不传扰动时行为与现在逐字节一致（已用回归快照验证，见 §8）。

| 选择 | 备选方案 | 为什么选它 |
| --- | --- | --- |
| 不可用用**半开区间列表**表示 | 布尔 `available`；枚举状态机 | 区间能同时表达"临时不可用 / 损坏退出 / 送修返回"，且与占用区间共用一套重叠判定 |
| 四个消费点共用 **`usability_violation`** | 每处各写判定 | 新增钢包侧约束只改一处；反向验证（§8）证明四处缺一不可 |
| 等级规则挂在 **`DayPlan.grade_rule`** 上 | 每个调用点传参 | 降级是场景属性；挂 plan 上可让回放、执行器、场景驱动一致生效，避免某处忘传而静默失效 |
| 等级按**降级区间**判定 | 全局 L ≥ R；等值比较 | 全局规则被真实数据证伪（原方案每天 8–24 炉违规）；等值比较在两个互不相交的代码集合上无意义 |

## 2. 数据结构（`model.py`）

### 2.1 `Outage`

```python
@dataclass(frozen=True)
class Outage:
    ladle_id: str
    start_at: int          # 含
    end_at: int            # 不含
    kind: str = "unavailable"   # "unavailable" | "damage"
    note: str = ""
```

`DayPlan.outages` 用 `tuple[Outage, ...]` 持有：`DayPlan` 是可变数据类，又被 `dataclasses.replace` 大量复制，元组可避免列表别名导致的跨场景串扰。

### 2.2 `DayPlan` 扩展

```python
outages: tuple[Outage, ...] = ()
degraded: dict[str, str] = {}      # ladle_id -> 降级后包况代码
degraded_at: dict[str, int] = {}   # ladle_id -> 降级生效时刻；缺省 0
grade_rule: str = "off"            # "off" | "equality" | "level"
```

全部带默认值，现有构造点不改也能跑。**显式重建 `DayPlan` 的地方必须透传字段**，否则扰动会被静默丢弃；唯一一处是 `evolve.prune_ladles`，已改为 `dataclasses.replace` 并过滤到保留的钢包上（有测试覆盖）。

`degraded_at` 是实施中补上的：最初的降级没有时间维，真实数据上快照前早已浇完的炉次被拿新等级追溯校验，产生了 6 个虚假的"需人工复核"。加入生效时刻后降为 0。

### 2.3 方法与判定

| 名称 | 作用 |
| --- | --- |
| `DayPlan.day_end()` | `max(86400, 当日最后 release + 周转)` |
| `DayPlan.unavailable(ladle, start, end)` | 半开重叠，O(区间数) |
| `DayPlan.degraded_for(ladle, blow_at)` | 该服务是否落在降级生效之后 |
| `DayPlan.grade_of(ladle, blow_at=None)` | 某时刻生效的包况代码 |
| `grade_level(code)` | `<数字><字母>` → 整数；其余 → `None`（无约束） |
| `grade_allows(plan, ladle, required, *, blow_at)` | 等级判定，见 §2.4 |
| `usability_violation(plan, ladle, heat)` | **唯一入口**，返回 `"ladle_unavailable"` / `"grade_mismatch"` / `None` |

### 2.4 降级区间规则（假设 A1）

```
grade_rule == "level" 时：
  未降级的钢包，或服务开吹早于降级生效时刻 → 允许
  need = grade_level(炉次要求)   new = grade_level(降级后)   old = grade_level(原包况)
  need 或 new 为 None → 允许
  old 为 None → need <= new
  否则 → 不允许 当且仅当 new < need <= old
```

只约束被降级的包，只剥夺它失去的那一段能力。原方案中"22A 包服务 26A 要求"这类越级配对，调度员依据的是我们看不到的信息，规则不去动它。

## 3. 注入原语（`model.py`）

全部是纯函数，返回新 `DayPlan`，不改入参。

| 函数 | 行为 |
| --- | --- |
| `disable_ladle(plan, ladle, start, end, *, kind, note)` | `end <= start` → `ValueError("empty_outage")`；未知钢包 → `ValueError("unknown_ladle")`；追加区间 |
| `damage_ladle(plan, ladle, at, *, note)` | 等价于 `disable_ladle(plan, ladle, at, day_end, kind="damage")` |
| `return_ladle(plan, ladle, at)` | 把该包最早一段 `end_at > at` 的区间截到 `at`；`at <= start_at` 时整段删除；无区间时原样返回 |
| `degrade_ladle(plan, ladle, grade, *, at=None)` | 写 `degraded` 和 `degraded_at`（默认 `plan.snapshot_at`） |
| `set_grade_rule(plan, rule)` | 设 `grade_rule`，非法值抛错 |

"损坏永久退出"与"送修后复用"共用一条路径：先 `damage_ladle`，需要时再 `return_ladle`。业务口径未定不再阻塞实现。

## 4. 可行性消费点

| 消费点 | 改动 |
| --- | --- |
| `impact.replay` | 已配炉次调用 `usability_violation`，追加 `ladle_unavailable`；等级检查在 `grade_rule != "off"` 时生效。`assume_grade_rule` 改为三态：`True` 强制旧等值规则（向后兼容），`None` 跟随 `plan.grade_rule`，`False` 强制关闭 |
| `baseline.feasible` | 占用判定前先查 `usability_violation`，三条人工规则一处生效 |
| `features.LadleState.free` | 同上，进化执行器的候选过滤 |
| `cpsat_repair` | 对不可用的 (炉次, 钢包) 对逐条加 `x == 0`；全部封死时模型不可行 → 返回 `None` |

## 5. 影响识别（`impact.py`）

```python
analyze_impact(plan, *, window_seconds=10800, assume_grade_rule=None,
               baseline_violations: frozenset[tuple[str, str]] | None = None)
```

- **增量基准**：给出 `baseline_violations` 时，集合内的 `(heat_id, code)` 不计入 `direct`。
- **`infeasible_facts`**：落在 locked（已执行或已确认）炉次上的违规移入此处，不进 `direct`、不进 `scope`。它们是修复器无法消除的既成事实，必须转人工。`as_dict()` 只在非空时输出该键——时间扰动下它恒为空（违规总落在快照后开吹的炉次上），这样既有结果文件保持逐字节不变。
- 传播逻辑不动。

## 6. 场景与实验驱动（`scenarios.py`）

### 6.1 `Scenario.detail`

新增 `detail: dict`，`as_dict()` 只在非空时输出，`build_scenarios` 的输出逐字节不变。

### 6.2 `build_ladle_scenarios(seed=7, *, days, snapshots, kinds)`

每天 × 3 个快照（02:00 / 06:00 / 10:00），三类场景，**只从命中池抽样**——即只选扰动窗口内至少有一个可改服务的钢包。不命中任何东西的扰动是空操作，对比较规则没有信息量。

| kind | 参数 | detail |
| --- | --- | --- |
| `disable` | 起点 = 快照 + {1 h, 3 h}，时长 {1 h, 3 h} | `ladle_id, start_at, end_at` |
| `damage` | 时刻 = 快照 + {2 h, 5 h}，至当日结束 | `ladle_id, start_at, end_at` |
| `degrade` | 降 {1, 2, 3} 级，只选会失去后续服务的包 | `ladle_id, from_grade, to_grade, at, lost_services, grade_rule` |

同种子 → 同场景（列表均排序后再抽样）。

### 6.3 `run_ladle_scenario`

与 `run_scenario` 共用同一扩范围阶梯（`_best_over_levels` 与新抽出的 `_cpsat_over_levels`），差异只在打分口径：

1. 用去掉扰动的同一 plan 算出扰动前违规集合 `pre`，传入 `analyze_impact`；
2. 每个方法的 `feasible` 由**残余违规**决定：排除 locked 炉次上的违规和 `pre` 中的违规。修复器不为既成事实背锅；
3. 输出追加 `disturbance`、`degraded`（含生效时刻）、`grade_rule`、`pre_existing_violations`、`needs_review`。

`run_scenario` 的 CP-SAT 段改为调用 `_cpsat_over_levels`，行为不变（回归快照验证）。

### 6.4 `summarize_ladle`

在 `summarize` 之上增加 `needs_review`、`unrepairable` / `unrepairable_rate`（所有方法都不可行的场景）、`by_kind`、`assumptions`。耗时字段拆到单独的 `timing` 返回值，**保证同种子两次运行的 summary 逐字节一致**。

### 6.5 CLI

```bash
python -m ladle_preallocation.ladle_repair.scenarios --disturbance ladle --out outputs/ladle_repair_ladle_p1
```

`--disturbance` 默认 `time`（原基准，输出文件名不变）；`ladle` 输出 `ladle_scenarios.json` / `ladle_results.json` / `ladle_summary.json` / `ladle_timing.json`。

## 7. 测试（`tests/test_ladle_disturbance.py`，42 项）

| 组 | 覆盖 | 数量 |
| --- | --- | --- |
| 区间边界 | FR-2：左贴、右贴、包含、被包含、左交、右交 | 6 + 1 |
| 注入原语 | FR-1/3：纯函数、损坏至日终、送修截短、截到起点前删除、多段只动最早一段 | 5 |
| 四个消费点 | FR-4：replay、baseline+executor、CP-SAT 避开、全部封死无解、剪枝透传 | 5 |
| 既成事实 | FR-5：locked 炉次进 `infeasible_facts` 不进 scope；空时不输出键 | 2 |
| 增量影响 | FR-6 | 1 |
| 等级 | A1：代码解析 10 例、只剥夺失去区间、规则关闭无效、生效前不追溯、降级炉次被修走 | 14 |
| 兼容 | 无扰动行为不变、旧等值开关、`Outage` 往返 | 3 |
| 真实数据 | FR-7/9：可复现、每个场景都命中、时间场景无 detail、残余违规口径、summary 拆分耗时 | 5 |

## 8. 验证记录

| 检查 | 结果 |
| --- | --- |
| `ladle_repair` 相关测试 | 59 项通过（原 17 + 新 42） |
| 仓库其余可运行测试 | 全部通过（见下方既有问题） |
| 反向验证：逐个关掉四个消费点 | baseline → 4 项失败；executor → 2 项；CP-SAT → 2 项；replay → 7 项。四处缺一都会被发现 |
| 时间扰动回归 | 场景列表逐字节一致；前 12 个场景的完整结果逐字节一致；全量 144 场景的 summary（去掉耗时）与改动前存档一致 |
| 确定性 | 钢包侧基准连跑两次，`ladle_summary.json` 与 `ladle_scenarios.json` 逐字节一致 |

**既有问题（与本次改动无关）**：7 个测试文件在收集阶段失败，原因是 `bcebc68` 中 `offline_scenarios/repository.py` 与 `production_rescheduling.py` 引用了从未提交的模块 `ladle_preallocation.sqlite_connection`。另外 Windows 系统临时目录无写权限，需加 `--basetemp=.claude-tmp/pytest-tmp`。

## 9. 实施结果（真实 PLAN，2026-03-06 至 03-09）

102 个钢包侧场景（不可用 48、损坏 24、降级 30），全部命中可改炉次。CP-SAT 限时 5 s，实际最长 0.2 s。

| 方法 | 可行率 | 平均改包（可行时） | 最大改包 |
| --- | --- | --- | --- |
| 原包优先 | 90.2% | 1.52 | 5 |
| 最大余量 | 90.2% | 1.52 | 5 |
| 最少占用 | 90.2% | 1.52 | 5 |
| CP-SAT | **100%** | 1.81 | 7 |

按扰动类型的可行率（三条人工规则结果相同 / CP-SAT）：

| 类型 | 场景 | 平均直接受影响 | 人工规则 | CP-SAT | 需人工复核 |
| --- | --- | --- | --- | --- | --- |
| 临时不可用 | 48 | 1.08 | 97.9% | 100% | 3 |
| 损坏 | 24 | 3.42 | **70.8%** | 100% | 0 |
| 降级（假设 A1） | 30 | 1.17 | 93.3% | 100% | 0 |

对照时间扰动基准（144 场景，其中 103 个有影响）：人工规则可行率 83.5%–87.4%，CP-SAT 100%。

结论：

1. **失败全部来自"没坏就不动"的骨架，而不是规则偏好。** 10 个人工规则失败场景的原因都是 `no_feasible_candidate`；CP-SAT 在这 10 个场景里都额外挪动了 1–2 个本身没坏的炉次来腾位置。三条规则只在"坏了以后选哪个包"上有差异，从不会主动腾挪，所以在资源整日减少的损坏场景里失败率接近三成。这正是 P3（显式化"保留不下时选谁"）要解决的问题，也说明进化执行器需要能改动非直接受影响炉次。
2. **在都能解的 92 个场景上，四种方法改包数完全相同（1.522）。** CP-SAT 的优势只在可行性，不在改包数；三条人工规则之间的差异只体现在余量上（544–556 min）。
3. **需人工复核的 3 个场景**都是检修窗口开始时，钢包仍处于快照前已开吹炉次的浇注或周转期内。这是真实冲突，系统已显式标出，修复器不会静默吞掉。
4. 降级结果建立在假设 A1 上，只能作为敏感性分析，不能表述为生产规则。
