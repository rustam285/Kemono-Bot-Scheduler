import type { MediaItem } from "@/components/MediaCard/MediaCard";

export type PostType = "art" | "fursuit" | "video";

export const POST_TYPES: PostType[] = ["fursuit", "art", "video"];

export const TYPE_LABELS: Record<PostType, string> = {
  art: "Art",
  fursuit: "Fursuit",
  video: "Video",
};

// Заливка активной кнопки/триггера типа (bg-art / bg-fursuit / bg-video уже есть в tailwind.config.js)
export const TYPE_BG: Record<PostType, string> = {
  art: "bg-art",
  fursuit: "bg-fursuit",
  video: "bg-video",
};

export type Platform = "vk" | "tg" | "both";

export interface PreviewPost {
  id: string;
  post_type: PostType;
  scheduled_at: string;
  media_items: MediaItem[];
  post_text: string;
  vk_text: string;
  tg_text: string;
  tg_link_url: string | null;
  author_name?: string | null;
  source_urls: string[];
  platform: Platform;
}

// Строка-подпись «🐾 метка: имя 🐾» в тексте TG — на неё backend вешает ссылку на твит (tg_link_url).
// Тот же регэксп продублирован на бэке (PAW_LINE_PATTERN в backend/services/telegram_api.py) — менять вместе
export const PAW_LINE_PATTERN = /^🐾 .+: .+ 🐾[ \t]*$/m;

// Тело для /publish: post_text — единственный «основной» текст платформы (для совместимости)
export function toPublishPost(p: PreviewPost) {
  return { ...p, post_text: p.platform === "tg" ? p.tg_text : p.vk_text };
}
