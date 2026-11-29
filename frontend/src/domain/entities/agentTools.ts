export interface ToolDef {
  name: string;
  description: string;
  category: string;
  parameters: Array<{
    name: string;
    type: string;
    description: string;
    required: boolean;
    enum?: any[];
  }>;
  returns: string;
}

const enabledToolsTitle = '已启用工具';
const enabledToolsHeading = `## ${enabledToolsTitle}`;

export function parseEnabledTools(content: string): string[] {
  const lines = content.split('\n');
  const selected: string[] = [];
  let inEnabledSection = false;

  for (const line of lines) {
    if (line.includes(enabledToolsHeading)) {
      inEnabledSection = true;
      continue;
    }
    if (inEnabledSection && line.startsWith('- ')) {
      const toolName = line.substring(2).trim();
      if (toolName) {
        selected.push(toolName);
      }
    }
    if (inEnabledSection && line.startsWith('##') && !line.includes(enabledToolsTitle)) {
      inEnabledSection = false;
    }
  }

  return selected;
}

export function formatEnabledTools(selected: string[]): string {
  if (selected.length === 0) return '';
  return `# 工具配置\n\n${enabledToolsHeading}\n\n${selected.map((name) => `- ${name}`).join('\n')}`;
}
