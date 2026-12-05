[English](../desktop-streaming.md) · [简体中文](desktop-streaming.md)

# 桌面流式呈现

!!! abstract "区分模型增量与展示动画"

    桌面在收到模型增量时更新正文，平滑动画控制已收到文字的展示节奏。思考区域仅显示服务商返回的可展示内容。

## 设计参考

呈现设计参考 PI-Desktop 版本 `f589deec80b4be928146db0eca74e6f3f5e4e4b0`。组件来源与许可证见桌面的第三方声明。

| 上游实现 | 实际规则 | VERA 接入方式 |
| --- | --- | --- |
| [AssistantTurnParts](https://github.com/vastsa/PI-Desktop/blob/f589deec80b4be928146db0eca74e6f3f5e4e4b0/apps/desktop/src/features/chat/transcript/AssistantTurnParts.tsx) | 正文片段与过程活动分开，保留先后顺序 | 复用 Markdown、MetaGroup 与工具卡 |
| [活动折叠](https://github.com/vastsa/PI-Desktop/blob/f589deec80b4be928146db0eca74e6f3f5e4e4b0/apps/desktop/src/lib/activity-group-folding.ts) | 生成中的思考展开，结束后折叠，用户手动选择优先 | 自动展开默认值与明确的手动开合分开 |
| [思考可见性](https://github.com/vastsa/PI-Desktop/blob/f589deec80b4be928146db0eca74e6f3f5e4e4b0/apps/desktop/src/lib/thinking-visibility.ts) | 思考可见性属于展示偏好，与整个过程的折叠分开 | 思考单独显示；等待响应不标成实际思考内容 |
| [平滑文字](https://github.com/vastsa/PI-Desktop/blob/f589deec80b4be928146db0eca74e6f3f5e4e4b0/apps/desktop/src/hooks/useSmoothText.ts) | 自适应释放、限制视觉延迟、尊重减少动效设置 | 保留已有增量 Markdown 与平滑呈现 |
| [流式合流](https://github.com/vastsa/PI-Desktop/blob/f589deec80b4be928146db0eca74e6f3f5e4e4b0/packages/agent-runtime/src/stream-coalescer.ts) | 合并高频更新，语义边界先冲刷再发送 | 复用 renderer EventConflator，按帧更新且不打乱边界 |
| [阅读位置](https://github.com/vastsa/PI-Desktop/blob/f589deec80b4be928146db0eca74e6f3f5e4e4b0/apps/desktop/src/lib/transcript-scroll.ts) | 向上阅读后停止跟随底部，回到底部后恢复 | 保留现有消息列表阅读位置机制 |

## 事件链路

```text
服务商 SSE → 桌面流式模型适配器 → worker JSON 事件
→ 带认证的回环事件缓冲 → Electron main/preload
→ EventConflator → transcript reducer → 正文 / 思考 / 工具卡
```

桌面选择已有 LiteLLM 模型的流式子类。Chat Completions 经 LiteLLM 统一 OpenAI 兼容、Anthropic 和 Gemini；Responses 使用原生响应事件。增量汇总为完整服务商响应后，仍交给原有动作解析、费用统计、工具校验与运行存储。Agent Loop 不变。

桌面 worker 使用 Token 统计，并在导入 SDK 前设置 `LITELLM_LOCAL_MODEL_COST_MAP=True`。LiteLLM 启动时读取内置模型元数据，不下载远程价格表；模型请求仍需连接已配置的服务商。

任务性能收据记录从任务开始计算的毫秒数：`runtimeReadyMs` 对应首个根级 `tools_ready` 事件，`modelRequestMs` 对应首个根级 `model_request`，`firstResponseMs` 对应首个有效根级输出。`providerWaitMs` 为 `firstResponseMs - modelRequestMs`，任一值缺失时为 `null`。这些字段用于区分运行环境准备与实际等待服务商输出的时间，不承诺固定响应速度。

每条模型回复开启一个轮次，正文与可展示思考分别追加；工具参数片段不执行。完整工具调用经校验后，在 confirm 模式下等待对应审批。工具结果先回传，再结束轮次。稳定的消息标识避免结束时重播整段回复。

主会话与委派会话的每个增量都通过内存中的实时投影发布，重连基线合并实时投影与最新事件序号。流式快照最多每 250 毫秒写入一次，生命周期边界也会持久化状态。因此，服务崩溃可能丢失最近一次持久快照之后收到的增量。

停止后，已收到的文字保留在展示历史中，部分工具参数始终只用于展示。worker 在模型请求前及工具执行前后保存服务商历史检查点。中断历史保留已提交任务与已完成工具的结果，为未完成调用补充明确的结果未知记录，保证下次任务的工具调用与结果配对。重试未完成操作前应先检查实际状态。缺少完成记录时返回错误。不透明签名与加密推理内容保留用于服务商上下文回放，思考面板显示服务商提供的可读内容。

watcher 在请求处理器的会话锁之外，将任务输入写入私有 worker 管道。worker 等待导入服务商 SDK 时，不会因此阻塞提交请求或其他会话的访问；SDK 冷导入与等待服务商响应仍会占用任务启动时间。

## 回归测试

- `tests/run/test_desktop_streaming.py`：本机 HTTP SSE 服务在发送完整回复前暂停，此时后端必须已暴露正文和思考，随后验证完整工具与用量；另一项测试验证完成前中止。
- `tests/run/test_desktop_streaming.py`：中断 Chat Completions 和 Responses 工具批次时，每个调用均有对应结果，未完成调用明确记录为结果未知。
- `tests/run/test_desktop_performance.py`：长历史增量突发测试核对快照写入次数有界、重连正文与游标一致，并保留并发修改的会话元数据。
- `tests/run/test_desktop_queue.py`：核对纯 Skill 排队输入继续推进、多项显式 Skill、中断任务历史，以及 worker 输入管道缓慢的行为。
- `desktop/tests/contracts/transcript/harness.integration.test.ts`：实际 Python worker 执行 Bash，TypeScript 消费其事件，验证思考、正文、工具完成和空闲状态。

在 `desktop/` 执行 `npm run test:ui` 运行桌面交互测试。环境与命令见[测试文档](testing.md)。
