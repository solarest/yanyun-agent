const baseColors = [
  '#6366f1', '#8b5cf6', '#ec4899', '#f43f5e',
  '#f97316', '#eab308', '#22c55e', '#06b6d4',
] as const;
const blue = '#3b82f6';
const teal = '#14b8a6';

const managementColors = {
  agent: [...baseColors, blue, '#a855f7', teal, '#f59e0b'],
  team: baseColors,
};
export const AVATAR_COLOR_OPTIONS = [...baseColors, blue, teal] as const;

type NameAvatarProps =
  | { name: string; entity: keyof typeof managementColors }
  | { name: string; previewColor: string };

function colorForName(name: string, palette: readonly string[]) {
  const hash = name.split('').reduce((total, char) => total + char.charCodeAt(0), 0);
  return palette[hash % palette.length];
}

export function NameAvatar(props: NameAvatarProps) {
  const preview = 'previewColor' in props;
  const color = preview ? props.previewColor : colorForName(props.name, managementColors[props.entity]);
  const size = preview ? 'mb-4 h-20 w-20 text-2xl' : 'h-12 w-12 shrink-0 text-lg';
  return (
    <div className={`flex items-center justify-center rounded-full font-bold text-white ${size}`} style={{ backgroundColor: color }}>
      {props.name.charAt(0).toUpperCase() || (preview ? '?' : '')}
    </div>
  );
}
