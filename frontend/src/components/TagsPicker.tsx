import React, { useMemo, useState } from "react";
import { Tag } from "./ui/Tag";
import { UiIcon } from "./ui/UiIcon";

export interface TagsPickerProps {
  knownTags: string[];
  value: string[];
  onChange: (tags: string[]) => void;
}

export const TagsPicker: React.FC<TagsPickerProps> = ({
  knownTags,
  value,
  onChange,
}) => {
  const [customTag, setCustomTag] = useState("");

  const displayTags = useMemo(() => {
    const set = new Set<string>([...knownTags, ...value]);
    return Array.from(set);
  }, [knownTags, value]);

  const toggleTag = (tag: string) => {
    const clean = tag.trim().toLowerCase();
    if (!clean) return;
    if (value.includes(clean)) {
      onChange(value.filter((t) => t !== clean));
    } else {
      onChange([...value, clean]);
    }
  };

  const addCustomTag = () => {
    const clean = customTag.trim().toLowerCase();
    if (!clean) return;
    if (!value.includes(clean)) {
      onChange([...value, clean]);
    }
    setCustomTag("");
  };

  return (
    <div className="space-y-2.5">
      <div className="flex flex-wrap gap-1.5">
        {displayTags.map((tag) => {
          const active = value.includes(tag);
          return (
            <button
              key={tag}
              type="button"
              onClick={() => toggleTag(tag)}
              aria-pressed={active}
              className="focus:outline-none"
            >
              <Tag
                label={tag}
                tone={active ? "indigo" : "neutral"}
                size="sm"
                icon={active ? "check" : undefined}
              />
            </button>
          );
        })}
      </div>

      <div className="flex items-center gap-2">
        <input
          type="text"
          value={customTag}
          onChange={(e) => setCustomTag(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              addCustomTag();
            }
          }}
          placeholder="输入自定义新标签..."
          className="flex-1 rounded-lg border border-zinc-200 bg-white px-3 py-1.5 text-xs text-zinc-900 placeholder:text-zinc-400 focus:border-indigo-500 focus:outline-none dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
        />
        <button
          type="button"
          onClick={addCustomTag}
          className="inline-flex items-center gap-1 rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs font-medium text-zinc-700 hover:bg-zinc-50 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200 dark:hover:bg-zinc-800"
        >
          <UiIcon name="plus" size={13} />
          <span>添加标签</span>
        </button>
      </div>
    </div>
  );
};
