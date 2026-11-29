/**
 * 领域层 - SSE Agent 事件类型定义
 *
 * 与后端 backend/src/infrastructure/agent/nodes/*、send_message.py 发射的事件保持一致。
 * 注意：后端在 SSE 协议层将事件名中的冒号(:) 转换为连字符(-)，前端接收后会转回冒号格式。
 */

import { SERVER_EVENT_NAMES } from './serverEventNames';
import type { SessionMessage } from './session';
import type { AgentPhase } from './task';

/** 所有事件 payload 都包含的基础字段 */
export interface BaseEventPayload {
  taskId: string;
  sub_task_id?: string;
}

/** task-started 事件 */
export type TaskStartedPayload = BaseEventPayload;

/** task-completed 事件 */
export interface TaskCompletedPayload extends BaseEventPayload {
  result?: string;
}

/** task-failed 事件 */
export interface TaskFailedPayload extends BaseEventPayload {
  error: string;
}

/** task-cancelled 事件 */
export type TaskCancelledPayload = BaseEventPayload;

/** task-paused 事件 */
export interface TaskPausedPayload extends BaseEventPayload {
  reason: string;
}

/** task-resumed 事件 */
export type TaskResumedPayload = BaseEventPayload;

/** phase-changed 事件 */
export interface PhaseChangedPayload extends BaseEventPayload {
  phase: AgentPhase | string;
  previousPhase: AgentPhase | string;
  turn: number;
}

/** llm-chunk 事件（流式增量文本） */
export interface LLMChunkPayload extends BaseEventPayload {
  turn: number;
  text: string;
  delta: boolean;
}

/** thinking-chunk 事件（深度思考流式增量文本） */
export interface ThinkingChunkPayload extends BaseEventPayload {
  turn: number;
  text: string;
  delta: boolean;
}

/** llm-complete 事件 */
export interface LLMCompletePayload extends BaseEventPayload {
  turn: number;
  fullText: string;
  thinkingText?: string;  // 完整思考内容
  hasThinking?: boolean;  // 是否有思考内容
  toolCalls: Array<{
    id: string;
    name: string;
    args: Record<string, unknown>;
  }>;
}

/** tool-call 事件 */
export interface ToolCallPayload extends BaseEventPayload {
  toolCallId: string;
  toolName: string;
  input: Record<string, unknown>;
}

/** tool-result 事件 */
export interface ToolResultPayload extends BaseEventPayload {
  toolCallId: string;
  toolName: string;
  status: 'success' | 'error' | string;
  output?: string;
  error?: string;
  metadata?: Record<string, unknown>;
}

/** 用户对一条待确认危险命令的决策 */
export type ApprovalDecision = 'allow_once' | 'allow_all' | 'deny';

/** tool-confirmation_required 事件（危险命令挂起等待确认） */
export interface ConfirmationRequiredPayload extends BaseEventPayload {
  toolCallId: string;
  command: string;
  riskReason: string;
  workingDir: string;
  options: ApprovalDecision[];
}

/** context-compacting 事件 */
export interface ContextCompactingPayload extends BaseEventPayload {
  beforeTokens: number;
  afterTokens: number;
}

/** loop-detected 事件 */
export interface LoopDetectedPayload extends BaseEventPayload {
  loopType: string;
  count: number;
  action: string;
}

/** stuck-detected 事件 */
export interface StuckDetectedPayload extends BaseEventPayload {
  stuckType: string;
  count: number;
  action: string;
}

/** step-created 事件（多步骤任务） */
export interface StepCreatedPayload extends BaseEventPayload {
  plan_id: string;
  goal?: string;
  execution_order?: unknown[];
}

/** step-started 事件（多步骤任务） */
export interface StepStartedPayload extends BaseEventPayload {
  step_id: number;
  description?: string;
}

/** step-completed 事件（多步骤任务） */
export interface StepCompletedPayload extends BaseEventPayload {
  step_id: number;
  status: 'completed' | 'failed' | string;
  result?: string | null;
  error?: string | null;
  sub_agent_task_id?: string | null;
}

/** step-parallel-group-started 事件（多步骤任务） */
export interface StepParallelGroupStartedPayload extends BaseEventPayload {
  step_ids: number[];
}

/** step-parallel-group-completed 事件（多步骤任务） */
export interface StepParallelGroupCompletedPayload extends BaseEventPayload {
  step_ids: number[];
  results?: Record<
    string,
    {
      status: 'completed' | 'failed' | string;
      result?: string | null;
      error?: string | null;
      sub_agent_task_id?: string | null;
    }
  >;
}

/** step-all-completed 事件（多步骤任务全部完成） */
export interface StepAllCompletedPayload extends BaseEventPayload {
  plan_id: string;
  summary?: string;
  step_results?: Record<
    string,
    {
      status: 'completed' | 'failed' | string;
      result?: string | null;
      error?: string | null;
      sub_agent_task_id?: string | null;
    }
  >;
}

/** sub-agent 事件 */
export interface SubAgentPayload extends BaseEventPayload {
  sub_task_id: string;
  step_id?: number;
  description?: string;
  status?: string;
  result?: string | null;
  error?: string | null;
}

/** session-message-saved 事件（最终落库消息） */
export interface SessionMessageSavedPayload extends BaseEventPayload {
  message: SessionMessage;
}

// ── Team Events ──

/** team-execution-started 事件 */
export interface TeamExecutionStartedPayload extends BaseEventPayload {
  team_id: string;
  team_name: string;
  goal: string;
  leader_agent_id: string;
  member_count: number;
  member_agent_ids: string[];
}

/** team-task-assigned 事件 */
export interface TeamTaskAssignedPayload extends BaseEventPayload {
  team_id: string;
  agent_id: string;
  task_id: string;
  request_id: string | null;
  description: string;
}

/** team-task-reported 事件 */
export interface TeamTaskReportedPayload extends BaseEventPayload {
  team_id: string;
  agent_id: string;
  task_id: string;
  request_id: string | null;
  status: 'completed' | 'failed';
  result?: string;
  error?: string;
}

/** team-task-updated 事件 */
export interface TeamTaskUpdatedPayload extends BaseEventPayload {
  team_id: string;
  tasks: Array<{
    id: string | number;
    description: string;
    assigned_to: string | null;
    status: string;
  }>;
  task_count: number;
}

/** team-member-status 事件 */
export interface TeamMemberStatusPayload extends BaseEventPayload {
  team_id: string;
  agent_id: string;
  status: 'idle' | 'busy' | 'done';
}

/** team-execution-completed 事件 */
export interface TeamExecutionCompletedPayload extends BaseEventPayload {
  team_id: string;
  team_name: string;
  status: string;
  result: string;
}

/** team-execution-failed 事件 */
export interface TeamExecutionFailedPayload extends BaseEventPayload {
  team_id: string;
  error: string;
}

/** 历史客户端预留的 stuck:detected 仍可订阅。 */
const eventNames = [...SERVER_EVENT_NAMES, 'stuck:detected'] as const;
export type AgentEventName = (typeof eventNames)[number];

/** 每个订阅必须有 payload，每个 payload 都必须有可订阅的事件名。 */
type CheckedPayloads<T extends
  Record<AgentEventName, BaseEventPayload> & Record<Exclude<keyof T, AgentEventName>, never>
> = T;

export type AgentEventMap = CheckedPayloads<{
  'task:started': TaskStartedPayload;
  'task:completed': TaskCompletedPayload;
  'task:failed': TaskFailedPayload;
  'task:cancelled': TaskCancelledPayload;
  'task:paused': TaskPausedPayload;
  'task:resumed': TaskResumedPayload;
  'phase:changed': PhaseChangedPayload;
  'thinking:chunk': ThinkingChunkPayload;
  'llm:chunk': LLMChunkPayload;
  'llm:complete': LLMCompletePayload;
  'tool:call': ToolCallPayload;
  'tool:result': ToolResultPayload;
  'tool:confirmation_required': ConfirmationRequiredPayload;
  'context:compacting': ContextCompactingPayload;
  'loop:detected': LoopDetectedPayload;
  'stuck:detected': StuckDetectedPayload;
  'step:created': StepCreatedPayload;
  'step:started': StepStartedPayload;
  'step:completed': StepCompletedPayload;
  'step:parallel_group_started': StepParallelGroupStartedPayload;
  'step:parallel_group_completed': StepParallelGroupCompletedPayload;
  'step:all_completed': StepAllCompletedPayload;
  'sub_agent:started': SubAgentPayload;
  'sub_agent:completed': SubAgentPayload;
  'sub_agent:failed': SubAgentPayload;
  'session:message:saved': SessionMessageSavedPayload;
  // Team events
  'team:execution:started': TeamExecutionStartedPayload;
  'team:task:assigned': TeamTaskAssignedPayload;
  'team:task:reported': TeamTaskReportedPayload;
  'team:task:updated': TeamTaskUpdatedPayload;
  'team:member:status': TeamMemberStatusPayload;
  'team:execution:completed': TeamExecutionCompletedPayload;
  'team:execution:failed': TeamExecutionFailedPayload;
}>;

/** SSE 的 event 字段将所有冒号替换为连字符，保留下划线。 */
export const SSE_EVENT_TYPES: readonly string[] = eventNames.map((name) => name.replace(/:/g, '-'));
