import { MediaCard } from "@/components/MediaCard/MediaCard";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { ChevronUp, ChevronDown, X } from "lucide-react";
import type { PreviewPost, PostType } from "@/pages/CreatePost/types";
import { POST_TYPES, TYPE_LABELS, TYPE_BG, PAW_LINE_PATTERN } from "@/pages/CreatePost/types";

interface PostCardProps {
  post: PreviewPost;
  index: number;
  total: number;
  onUpdate: (id: string, changes: Record<string, unknown>) => void;
  onRemove: (id: string) => void;
  onMoveUp: (id: string) => void;
  onMoveDown: (id: string) => void;
  onTypeChange: (id: string, type: PostType) => void;
  // Блокирует все элементы карточки на время пересборки текстов и публикации
  disabled?: boolean;
}

function PostCard({ post, index, total, onUpdate, onRemove, onMoveUp, onMoveDown, onTypeChange, disabled }: PostCardProps) {
  const dt = post.scheduled_at ? new Date(post.scheduled_at) : null;
  const isKnownType = (POST_TYPES as string[]).includes(post.post_type);
  const columns = post.platform === "both" ? ["vk", "tg"] : post.platform === "tg" ? ["tg"] : ["vk"];

  return (
    <div className="bg-card border border-border rounded-lg p-4 space-y-3">
      {/* Шапка переносится: на узких экранах элементы не должны вылезать за карточку */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 min-w-0">
          {isKnownType ? (
            <Select
              value={post.post_type}
              onValueChange={(v) => onTypeChange(post.id, v as PostType)}
              disabled={disabled}
            >
              <SelectTrigger
                className={`${TYPE_BG[post.post_type]} text-white border-transparent text-xs font-medium h-7 w-auto px-3`}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {POST_TYPES.map((t) => (
                  <SelectItem key={t} value={t}>{TYPE_LABELS[t]}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          ) : (
            <Badge variant="default">{post.post_type}</Badge>
          )}
          <Badge variant="outline" className="text-[10px] whitespace-nowrap">
            {post.platform === "both" ? "VK + TG" : post.platform === "tg" ? "Telegram" : "VK"}
          </Badge>
          {dt && (
            <span className="text-sm text-muted-foreground whitespace-nowrap">
              {dt.toLocaleDateString("ru-RU")} {dt.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" })}
            </span>
          )}
          <span className="text-xs text-muted-foreground whitespace-nowrap">
            ({post.media_items.filter((m) => m.selected).length} медиа)
          </span>
        </div>
        <div className="flex items-center gap-1 flex-shrink-0">
          <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => onMoveUp(post.id)} disabled={disabled || index === 0}>
            <ChevronUp className="w-4 h-4" />
          </Button>
          <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => onMoveDown(post.id)} disabled={disabled || index === total - 1}>
            <ChevronDown className="w-4 h-4" />
          </Button>
          <Button variant="ghost" size="icon" className="h-7 w-7 text-red-400 hover:text-red-300" onClick={() => onRemove(post.id)} disabled={disabled}>
            <X className="w-4 h-4" />
          </Button>
        </div>
      </div>

      <div className="flex flex-wrap gap-2">
        {post.media_items.map((m) => (
          <MediaCard
            key={m.id}
            item={m}
            compact
            onToggle={(id) => {
              const updated = post.media_items.map((mi) =>
                mi.id === id ? { ...mi, selected: !mi.selected } : mi
              );
              onUpdate(post.id, { media_items: updated });
            }}
          />
        ))}
      </div>

      <div className={`grid grid-cols-1 ${columns.length === 2 ? "sm:grid-cols-2" : ""} gap-3`}>
        {columns.map((col) =>
          col === "vk" ? (
            <div key="vk" className="space-y-1">
              <p className="text-xs font-medium text-muted-foreground">VK</p>
              <Textarea
                value={post.vk_text}
                onChange={(e) => onUpdate(post.id, { vk_text: e.target.value })}
                rows={3}
                className="text-sm"
                disabled={disabled}
              />
            </div>
          ) : (
            <div key="tg" className="space-y-1">
              <p className="text-xs font-medium text-muted-foreground">Telegram</p>
              <Textarea
                value={post.tg_text}
                onChange={(e) => onUpdate(post.id, { tg_text: e.target.value })}
                rows={3}
                className="text-sm"
                disabled={disabled}
              />
              {post.tg_link_url &&
                (PAW_LINE_PATTERN.test(post.tg_text) ? (
                  <a
                    href={post.tg_link_url}
                    target="_blank"
                    rel="noopener"
                    className="text-xs text-accent hover:underline break-all"
                  >
                    🔗 строка «🐾 … 🐾» станет ссылкой на пост автора
                  </a>
                ) : (
                  <p className="text-xs text-muted-foreground">
                    🔗 строка «🐾 … 🐾» удалена — ссылка добавлена не будет
                  </p>
                ))}
            </div>
          )
        )}
      </div>
    </div>
  );
}

export { PostCard };
