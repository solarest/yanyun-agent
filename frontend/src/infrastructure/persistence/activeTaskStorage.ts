const STORAGE_KEY = 'activeTaskState';

export interface TaskIdentity {
  agentId: string;
  sessionId: string;
  taskId: string;
}

function readRecord(): Record<string, unknown> | undefined {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return;
    const record = JSON.parse(raw);
    if (record && typeof record === 'object' && !Array.isArray(record)) return record;
  } catch {
    // 浏览器禁用存储或旧记录已损坏时，仍可通过 API 恢复。
  }
}

function writeRecord(record: object) {
  localStorage.setItem(STORAGE_KEY, JSON.stringify({ ...record, timestamp: Date.now() }));
}

function readOwnedRecord(task: TaskIdentity) {
  const record = readRecord();
  if (record?.agentId === task.agentId && record.sessionId === task.sessionId && record.taskId === task.taskId) {
    return record;
  }
}

export const activeTaskStorage = {
  read(agentId: string, sessionId?: string) {
    const record = readRecord();
    if (!record || record.agentId !== agentId) return;
    if (sessionId !== undefined && record.sessionId !== sessionId) return;
    return {
      sessionId: typeof record.sessionId === 'string' ? record.sessionId : undefined,
      taskId: typeof record.taskId === 'string' ? record.taskId : undefined,
    };
  },

  save(task: TaskIdentity): boolean {
    try {
      writeRecord(task);
      return true;
    } catch (err) {
      console.warn('[useChat] Failed to save task state to localStorage:', err);
      return false;
    }
  },

  touch(task: TaskIdentity) {
    const record = readOwnedRecord(task);
    if (!record) return;
    try {
      writeRecord(record);
    } catch {
      // 续期失败不影响已打开的连接。
    }
  },

  clear(task: TaskIdentity) {
    try {
      if (readOwnedRecord(task)) localStorage.removeItem(STORAGE_KEY);
    } catch (err) {
      console.warn('[useChat] Failed to clear task state from localStorage:', err);
    }
  },
};
