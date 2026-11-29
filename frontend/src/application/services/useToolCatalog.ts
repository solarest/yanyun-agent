import { apiErrorMessage } from '@infrastructure/api/client';
import { useEffect, useState } from 'react';
import { agentApi } from '@infrastructure/api/agentApi';
import type { ToolDef } from '@domain/entities/agentTools';

export function useToolCatalog() {
  const [tools, setTools] = useState<ToolDef[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    async function fetchTools() {
      try {
        setIsLoading(true);
        const response = await agentApi.listTools();
        setTools(response.tools);
        setError(null);
      } catch (err) {
        setError(apiErrorMessage(err, '获取工具列表失败', { showClientMessage: true }));
      } finally {
        setIsLoading(false);
      }
    }

    void fetchTools();
  }, []);

  return { tools, isLoading, error };
}
