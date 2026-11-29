import { useRef, useState } from 'react';
import type { ApprovalDecision, ToolApproval } from '@domain/entities/toolApproval';
import { approvalApi } from '@infrastructure/api/approvals';
import { apiErrorMessage } from '@infrastructure/api/client';

type Submission = { card: ToolApproval; submitting?: boolean; decision?: ApprovalDecision; error?: string };
const keyFor = (card: ToolApproval) => JSON.stringify([card.taskId, card.sub_task_id, card.toolCallId]);

/** 卡片在折叠和标签切换时会卸载，提交状态由所在对话或执行页持有。 */
export function useToolApprovals() {
  const current = useRef(new Map<string, Submission>());
  const [submissions, setSubmissions] = useState(current.current);
  function update(submission: Submission) {
    current.current = new Map(current.current).set(keyFor(submission.card), submission);
    setSubmissions(current.current);
  }
  async function submit(card: ToolApproval, decision: ApprovalDecision) {
    const key = keyFor(card);
    const existing = current.current.get(key);
    if (existing?.submitting || existing?.decision) return;
    update({ card, submitting: true });
    try {
      await approvalApi.postApproval(card.taskId, card.toolCallId, decision, card.sub_task_id);
      update({ card, decision });
    } catch (error) {
      update({ card, error: apiErrorMessage(error, '审批提交失败，请重试') });
    }
  }
  return {
    get: (card: ToolApproval) => submissions.get(keyFor(card)),
    receiptsFor: (source: string | null) => [...submissions.values()].filter(
      item => (item.card.sub_task_id || item.card.taskId) === source && (item.submitting || item.decision),
    ),
    submit,
  };
}

export type ToolApprovals = ReturnType<typeof useToolApprovals>;
