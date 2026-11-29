/**
 * 表现层 - 实时预览面板
 */
import React from 'react';
import { VIBE_LABELS } from '@application/services/useAgentGenerator';
import { NameAvatar } from '@presentation/components/NameAvatar';
import type { GeneratedContent } from '@application/services/useAgentGenerator';

interface LivePreviewProps {
  name: string;
  description: string;
  vibes: string[];
  generated: GeneratedContent | null;
  avatarColor: string;
}

/** 从 SOUL.md 内容中提取座右铭 */
function extractQuote(soulMd: string): string {
  const match = soulMd.match(/"([^"]+)"/);
  return match ? match[1] : '';
}

export const LivePreview: React.FC<LivePreviewProps> = ({
  name,
  description,
  vibes,
  generated,
  avatarColor,
}) => {
  const quote = generated ? extractQuote(generated.soul_md) : '';

  return (
    <div className="rounded-xl border bg-card p-6">
      <h3 className="mb-4 text-sm font-medium text-muted-foreground">
        Live Preview
      </h3>

      <div className="flex flex-col items-center text-center">
        {/* 头像 */}
        <NameAvatar name={name} previewColor={avatarColor} />

        {/* 名称 */}
        <h4 className="mb-2 text-lg font-semibold">
          {name || '未命名 Agent'}
        </h4>

        {/* Vibe 标签 */}
        {vibes.length > 0 && (
          <div className="mb-3 flex flex-wrap justify-center gap-1.5">
            {vibes.map((v) => (
              <span
                key={v}
                className="rounded-full bg-primary/10 px-2.5 py-0.5 text-xs font-medium text-primary"
              >
                {VIBE_LABELS[v] ?? v}
              </span>
            ))}
          </div>
        )}

        {/* 座右铭 */}
        {quote && (
          <p className="mb-3 text-sm italic text-muted-foreground">
            "{quote}"
          </p>
        )}

        {/* 描述 */}
        {description && (
          <p className="text-sm text-muted-foreground">{description}</p>
        )}
      </div>
    </div>
  );
};
