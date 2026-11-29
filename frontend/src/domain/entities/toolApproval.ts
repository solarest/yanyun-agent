/** 人工确认的事件身份、展示内容与决策。 */
export type ApprovalDecision = 'allow_once' | 'allow_all' | 'deny';

export interface ToolApproval {
  taskId: string;
  sub_task_id?: string;
  toolCallId: string;
  command: string;
  riskReason: string;
}
