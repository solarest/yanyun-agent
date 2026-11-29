import type { Team } from '@domain/entities/team';

const statuses = {
  idle: { label: '空闲', color: 'bg-gray-100 text-gray-600' },
  planning: { label: '规划中', color: 'bg-blue-100 text-blue-700' },
  executing: { label: '执行中', color: 'bg-yellow-100 text-yellow-700' },
  completed: { label: '已完成', color: 'bg-green-100 text-green-700' },
  failed: { label: '失败', color: 'bg-red-100 text-red-700' },
} satisfies Record<Team['status'], { label: string; color: string }>;

export function describeTeamStatus(status: Team['status']) {
  return Object.prototype.hasOwnProperty.call(statuses, status)
    ? statuses[status]
    : { label: status, color: statuses.idle.color };
}

export function TeamStatusBadge({ status }: { status: Team['status'] }) {
  const { label, color } = describeTeamStatus(status);
  return <span className={`rounded-full px-2 py-0.5 text-xs ${color}`}>{label}</span>;
}
