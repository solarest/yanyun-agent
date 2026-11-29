import React, { useState } from 'react';
import { useToolCatalog } from '@application/services/useToolCatalog';
import type { ToolDef } from '@domain/entities/agentTools';

interface ToolSelectorProps {
  selectedTools: string[];
  onToolsChange: (tools: string[]) => void;
  className: string;
  children: React.ReactNode;
}

const CATEGORY_LABELS: Record<string, string> = {
  web_search: '网络搜索',
  web_fetch: '网页获取',
  file: '文件操作',
  clarify: '澄清提问',
  plan: '任务规划',
  general: '通用工具',
};

export const ToolSelector: React.FC<ToolSelectorProps> = ({
  selectedTools,
  onToolsChange,
  className,
  children,
}) => {
  const { tools, isLoading, error } = useToolCatalog();
  const [filterCategory, setFilterCategory] = useState('all');

  const handleToggleTool = (toolName: string) => {
    if (selectedTools.includes(toolName)) {
      onToolsChange(selectedTools.filter((t) => t !== toolName));
    } else {
      onToolsChange([...selectedTools, toolName]);
    }
  };

  const handleSelectAll = () => {
    const filtered = filteredTools.map((t) => t.name);
    const newSelected = [...new Set([...selectedTools, ...filtered])];
    onToolsChange(newSelected);
  };

  const handleDeselectAll = () => {
    const filteredNames = new Set(filteredTools.map((t) => t.name));
    onToolsChange(selectedTools.filter((t) => !filteredNames.has(t)));
  };

  const categories = ['all', ...new Set(tools.map((t) => t.category))];
  const filteredTools =
    filterCategory === 'all'
      ? tools
      : tools.filter((t) => t.category === filterCategory);

  if (isLoading) {
    return (
      <div className="flex items-center justify-center py-12">
        <div className="text-center">
          <div className="mx-auto h-8 w-8 animate-spin rounded-full border-4 border-primary border-t-transparent"></div>
          <p className="mt-3 text-sm text-muted-foreground">加载工具列表...</p>
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="rounded-lg border border-destructive/50 bg-destructive/10 p-4">
        <p className="text-sm text-destructive">{error}</p>
      </div>
    );
  }

  return (
    <div className={className}>
      {children}

      {/* 分类筛选 */}
      <div className="flex items-center gap-2 border-b pb-3">
        <span className="text-sm font-medium">分类:</span>
        {categories.map((cat) => (
          <button
            key={cat}
            type="button"
            className={`rounded-full px-3 py-1 text-xs transition-colors ${
              filterCategory === cat
                ? 'bg-primary text-primary-foreground'
                : 'bg-secondary text-secondary-foreground hover:bg-secondary/80'
            }`}
            onClick={() => setFilterCategory(cat)}
          >
            {cat === 'all' ? '全部' : CATEGORY_LABELS[cat] || cat}
          </button>
        ))}
      </div>

      {/* 批量操作 */}
      <div className="flex items-center gap-2">
        <button
          type="button"
          className="btn btn-outline px-3 py-1 text-xs"
          onClick={handleSelectAll}
        >
          全选
        </button>
        <button
          type="button"
          className="btn btn-outline px-3 py-1 text-xs"
          onClick={handleDeselectAll}
        >
          取消全选
        </button>
        <span className="ml-auto text-sm text-muted-foreground">
          已选择 {selectedTools.length} 个工具
        </span>
      </div>

      {/* 工具列表 */}
      <div className="space-y-3">
        {filteredTools.length === 0 ? (
          <div className="py-8 text-center text-sm text-muted-foreground">
            该分类下没有可用工具
          </div>
        ) : (
          filteredTools.map((tool) => (
            <ToolCard
              key={tool.name}
              tool={tool}
              isSelected={selectedTools.includes(tool.name)}
              onToggle={() => handleToggleTool(tool.name)}
            />
          ))
        )}
      </div>
    </div>
  );
};

interface ToolCardProps {
  tool: ToolDef;
  isSelected: boolean;
  onToggle: () => void;
}

const ToolCard: React.FC<ToolCardProps> = ({ tool, isSelected, onToggle }) => {
  return (
    <div
      className={`rounded-lg border p-4 transition-all cursor-pointer ${
        isSelected
          ? 'border-primary bg-primary/5'
          : 'border-border hover:border-primary/50'
      }`}
      onClick={onToggle}
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex-1">
          <div className="flex items-center gap-2">
            <h4 className="font-medium">{tool.name}</h4>
            <span className="rounded-full bg-secondary px-2 py-0.5 text-xs text-secondary-foreground">
              {CATEGORY_LABELS[tool.category] || tool.category}
            </span>
          </div>
          <p className="mt-1 text-sm text-muted-foreground">{tool.description}</p>

          {/* 参数信息 */}
          {tool.parameters.length > 0 && (
            <div className="mt-3">
              <p className="mb-1 text-xs font-medium text-muted-foreground">
                参数:
              </p>
              <div className="flex flex-wrap gap-1">
                {tool.parameters.map((param) => (
                  <span
                    key={param.name}
                    className="rounded bg-secondary/50 px-2 py-0.5 text-xs"
                  >
                    {param.name}
                    {param.required && (
                      <span className="text-destructive">*</span>
                    )}
                  </span>
                ))}
              </div>
            </div>
          )}
        </div>

        {/* 选择框 */}
        <div className="flex-shrink-0">
          <div
            className={`flex h-6 w-6 items-center justify-center rounded border-2 transition-colors ${
              isSelected
                ? 'border-primary bg-primary text-primary-foreground'
                : 'border-border'
            }`}
          >
            {isSelected && (
              <svg
                className="h-4 w-4"
                fill="none"
                viewBox="0 0 24 24"
                stroke="currentColor"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeWidth={2}
                  d="M5 13l4 4L19 7"
                />
              </svg>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
