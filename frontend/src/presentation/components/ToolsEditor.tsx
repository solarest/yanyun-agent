import React from 'react';
import { formatEnabledTools, parseEnabledTools } from '@domain/entities/agentTools';
import { ToolSelector } from './ToolSelector';

interface ToolsEditorProps {
  value: string;
  onChange: (value: string) => void;
  label: string;
  description?: string;
}

export const ToolsEditor: React.FC<ToolsEditorProps> = ({
  value,
  onChange,
  label,
  description,
}) => (
  <ToolSelector
    selectedTools={parseEnabledTools(value)}
    onToolsChange={(tools) => onChange(formatEnabledTools(tools))}
    className="flex flex-col gap-4"
  >
    <div className="flex items-baseline justify-between">
      <label className="text-sm font-medium">{label}</label>
      <span className="text-xs text-muted-foreground">
        {value.length} / 50000
      </span>
    </div>
    {description && (
      <p className="text-xs text-muted-foreground">{description}</p>
    )}
  </ToolSelector>
);
