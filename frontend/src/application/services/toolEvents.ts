import type { ConfirmationRequiredPayload, ToolCallPayload, ToolResultPayload } from '@domain/entities/events';
import type { MessageSegment } from '@domain/entities/session';
import type { AgentEventStream } from '@infrastructure/api/eventStream';

export type TimelineSegment = MessageSegment | { type: 'system'; content: string };
type ToolEvent =
  | { type: 'call'; data: ToolCallPayload }
  | { type: 'confirmation'; data: ConfirmationRequiredPayload }
  | { type: 'result'; data: ToolResultPayload };

export function bindToolEvents(stream: AgentEventStream, onEvent: (event: ToolEvent) => void) {
  stream.on('tool:call', data => onEvent({ type: 'call', data }));
  stream.on('tool:confirmation_required', data => onEvent({ type: 'confirmation', data }));
  stream.on('tool:result', data => onEvent({ type: 'result', data }));
}

function getTool(segment: TimelineSegment | undefined): MessageSegment | undefined {
  return segment?.type === 'tool' ? segment : undefined;
}

/** 子任务可以在同一条父流上复用调用 ID。结果只更新其来源任务中的调用。 */
export function applyToolEvent<T extends TimelineSegment>(
  segments: T[], event: ToolEvent, streamTaskId: string,
  options: { readOnly?: boolean; resultLimit?: number } = {},
): (T | MessageSegment)[] {
  const { toolCallId } = event.data;
  const taskId = event.data.taskId || streamTaskId;
  const source = event.data.sub_task_id || taskId;
  let index = segments.length - 1;
  for (; index >= 0; index--) {
    const item = segments[index];
    if (item.type !== 'tool' || (item.toolTaskId ?? taskId) !== source) continue;
    if (toolCallId ? item.toolCallId === toolCallId : item.toolStatus === 'running') break;
  }
  const tool = getTool(segments[index]);
  let next: MessageSegment;
  if (event.type === 'call') {
    next = {
      type: 'tool', content: event.data.toolName, toolInput: event.data.input || {},
      toolTaskId: source, toolCallId, toolStatus: 'running',
    };
    // 恢复已获批的工具会再次发出 call，沿用原审批卡直到真正的结果到达。
    if (toolCallId && tool?.approval && tool.toolStatus === 'awaiting_confirmation') {
      next = { ...tool, content: next.content, toolInput: next.toolInput };
    } else {
      return [...segments, next];
    }
  } else if (event.type === 'confirmation') {
    if (!toolCallId || !taskId || (tool && !['running', 'awaiting_confirmation'].includes(tool.toolStatus ?? ''))) return segments;
    const command = event.data.command ?? tool?.toolInput?.command;
    if (typeof command !== 'string' || !command) return segments;
    next = {
      type: 'tool', ...tool, toolCallId, toolTaskId: source, toolStatus: 'awaiting_confirmation',
      approval: { taskId, sub_task_id: source, toolCallId, command, riskReason: event.data.riskReason || '' },
      approvalReadOnly: options.readOnly,
    };
  } else {
    if (!tool || event.data.metadata?.confirmation_required) return segments;
    const output = event.data.output ?? event.data.error ?? '';
    next = {
      ...tool, content: tool.content || event.data.toolName,
      toolResult: options.resultLimit === undefined ? output : output.slice(0, options.resultLimit),
      toolStatus: event.data.status || 'success',
    };
  }
  if (index < 0) return [...segments, next];
  return [...segments.slice(0, index), next, ...segments.slice(index + 1)];
}
