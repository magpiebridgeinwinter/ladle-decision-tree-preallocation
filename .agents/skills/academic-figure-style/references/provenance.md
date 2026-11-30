# 规范来源与适配边界

整理日期：2026-10-20。

依据用户指定仓库 [academic-research-skills](https://github.com/Imbad0202/academic-research-skills) 的 `academic-paper` 中以下资料提炼：

- `agents/visualization_agent.md`：按数据与研究问题选图、色盲友好编码、无无义装饰、可复现代码、图注与来源追踪。
- `references/statistical_visualization_standards.md`：轴与单位、误差范围定义、图例、尺寸与格式、避免误导尺度。
- `references/vlm_figure_verification.md`：查看渲染图，检查截断、重叠、错误图值与图注夸大，并保留 figure/table trace。

本技能是绘图要求的提炼与个人风格扩展，**不是该仓库官方技能，也不宣称 Nature 认可**。该仓库示例默认无衬线，用户明确偏好白底、细轴、衬线、紧凑子图与底部图例，因此本技能采用宋体/Times/STIX。字号按最终输出尺寸调整。

视觉参考来自本次用户要求下生成的两个独立科研图：

- `assets/framework-reference.png` 及同名 PDF/SVG：固定计划的 LLM 配包机制图，包含明确设定实例，非工业实测收益。
- `assets/iteration-reference.png`：装箱小试验的实际候选轨迹，含 8 次共享上下文助手对话；非完整论文数值复现或独立重复。

EoH 机制参考：[Liu et al., Evolution of Heuristics, ICML 2024](https://arxiv.org/html/2401.02051v3)。该来源解释思想与代码共同进化，不证明任何未来配包收益。

技能附带图片用于校准视觉语言。它们不是新任务的数据集，不应复制其具体数值、研究范围或题目作为新结果。可在没有原项目目录或网络的环境中使用。
