import type { TimelineSegment } from '@application/services/toolEvents';
import type { ToolApprovals } from '@application/services/useToolApprovals';
import type { MessageSegment } from '@domain/entities/session';

export interface ToolTimelineItem {
  key: string;
  name: string;
  status: string;
  result?: string;
  input?: Record<string, unknown>;
  args?: Record<string, unknown>;
  approval?: MessageSegment['approval'];
  approvalReadOnly?: boolean;
}

export type TimelineRenderItem =
  | { type: 'tool_group'; tools: ToolTimelineItem[] }
  | { type: 'thinking' | 'text' | 'system' | 'clarify'; content: string; toolCallId?: string };

export function buildTimeline(segments: TimelineSegment[], separateClarify = false): TimelineRenderItem[] {
  const items: TimelineRenderItem[] = [];
  for (const [index, segment] of segments.entries()) {
    const last = items[items.length - 1];
    const content = segment.content || '';
    if (segment.type === 'tool') {
      if (separateClarify && content === 'clarify' && segment.toolResult) {
        items.push({ type: 'clarify', content: segment.toolResult, toolCallId: segment.toolCallId });
        continue;
      }
      const tool = {
        key: segment.toolCallId ? JSON.stringify([segment.toolTaskId, segment.toolCallId]) : `${content}-${index}`,
        name: content, result: segment.toolResult, input: segment.toolInput,
        status: segment.toolStatus || 'running', approval: segment.approval,
        approvalReadOnly: segment.approvalReadOnly,
      };
      if (last?.type === 'tool_group') last.tools.push(tool);
      else items.push({ type: 'tool_group', tools: [tool] });
    } else if (segment.type !== 'system' && last?.type === segment.type) {
      last.content += content;
    } else {
      items.push({ type: segment.type, content });
    }
  }
  return items;
}

export function hasPendingApproval(segments: TimelineSegment[], taskId: string | null | undefined, approvals: ToolApprovals) {
  return segments.some(segment => {
    if (segment.type !== 'tool' || segment.toolStatus !== 'awaiting_confirmation' ||
        !segment.approval || segment.approvalReadOnly || segment.approval.taskId !== taskId) return false;
    const state = approvals.get(segment.approval);
    return !state?.decision;
  });
}
