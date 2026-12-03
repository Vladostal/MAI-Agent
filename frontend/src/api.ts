// Минимальное API MAI Agent: только сессии агента. Без токенов и JWT.

export class ApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

export const MAX_IMAGE_SIZE_BYTES = 10 * 1024 * 1024;

const apiFetch = async (path: string, init?: RequestInit): Promise<Response> => {
  const headers = new Headers(init?.headers);
  if (!(init?.body instanceof FormData)) {
    headers.set("Content-Type", "application/json");
  }
  let response: Response;
  try {
    response = await fetch(path, {
      ...init,
      headers
    });
  } catch {
    throw new ApiError("Backend недоступен. Попробуйте позже.", 0);
  }
  if (!response.ok) {
    // Nginx may reject a large chat request before the backend can return JSON.
    // Keep the user-facing cause clear for both proxy and backend 413 responses.
    if (response.status === 413) {
      throw new ApiError("Изображение слишком большое. Выберите файл меньшего размера.", 413);
    }
    const body = await response.json().catch(() => ({}));
    const detail: unknown = body.detail;
    if (typeof detail === "string") {
      throw new ApiError(localizeImageError(detail), response.status);
    }
    if (Array.isArray(detail)) {
      const imageFieldError = detail.find((item) =>
        item && Array.isArray(item.loc) && item.loc.includes("image")
      );
      if (imageFieldError && typeof imageFieldError.msg === "string") {
        const message = imageFieldError.msg;
        const localized = /at most|greater than|max_length/i.test(message)
          ? "Изображение слишком большое. Выберите файл меньшего размера."
          : /at least|too_short|min_length/i.test(message)
            ? "Файл изображения пустой. Выберите изображение и попробуйте снова."
            : "Не удалось прочитать данные изображения. Выберите файл ещё раз.";
        throw new ApiError(localized, response.status);
      }
      const errors = detail.flatMap((item) => {
        if (!item || typeof item.msg !== "string") return [];
        const field = Array.isArray(item.loc) ? item.loc.slice(1).join(".") : "";
        return [field ? `${field}: ${item.msg}` : item.msg];
      });
      if (errors.length) throw new ApiError(errors.join(". "), response.status);
    }
    throw new ApiError(`Ошибка запроса (HTTP ${response.status})`, response.status);
  }
  return response;
};

const localizeImageError = (message: string): string => {
  const translations: Record<string, string> = {
    "Image is too large": "Изображение слишком большое. Выберите файл меньшего размера.",
    "Image data is not valid base64": "Не удалось прочитать изображение. Проверьте файл и попробуйте снова.",
    "Unsupported or mismatched image format": "Формат изображения не поддерживается или не совпадает с содержимым файла.",
    "Image dimensions exceed the limit": "Изображение превышает ограничение в 25 мегапикселей.",
    "Image has too many frames": "В GIF или WebP слишком много кадров. Допускается не больше 10.",
    "Image data is invalid": "Не удалось прочитать изображение: файл повреждён или имеет неверный формат.",
    "Unsupported image type": "Этот формат изображения не поддерживается.",
  };
  return translations[message] ?? message;
};

const apiRequest = async <T>(path: string, init?: RequestInit): Promise<T> =>
  (await apiFetch(path, init)).json() as Promise<T>;

export type WebSession = {
  id: string;
  source: string;
  created_at: string;
  updated_at: string;
};

export type ChatMessage = {
  role: "user" | "assistant";
  content: string;
};

export type ImagePayload = {
  data: string;
  mime_type: string;
};

export const createChatSession = (): Promise<WebSession> =>
  apiRequest<WebSession>("/chat/sessions", {
    method: "POST",
    body: JSON.stringify({})
  });

export const getChatMessages = (id: string): Promise<ChatMessage[]> =>
  apiRequest<ChatMessage[]>(`/chat/sessions/${id}/messages`);

export const sendChatMessage = (
  id: string,
  content: string,
  image?: ImagePayload
): Promise<ChatMessage> =>
  apiRequest<ChatMessage>(`/chat/sessions/${id}/messages`, {
    method: "POST",
    body: JSON.stringify({ content, image })
  });

export const deleteChatSession = (id: string): Promise<void> =>
  apiRequest<void>(`/chat/sessions/${id}`, { method: "DELETE" });

export function requestErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof Error) return error.message;
  return fallback;
}
