const base = (import.meta.env.VITE_API_URL || 'http://localhost:8001').replace(/\/$/, '');

export function getToken(): string | null {
  return sessionStorage.getItem('fts_access_token');
}

export function setToken(token: string | null): void {
  if (token) sessionStorage.setItem('fts_access_token', token);
  else sessionStorage.removeItem('fts_access_token');
}

function headersFor(body?: BodyInit | null): Headers {
  const headers = new Headers();
  const token = getToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  if (body && !(body instanceof FormData)) headers.set('Content-Type', 'application/json');
  return headers;
}

function errorMessage(payload: unknown, fallback: string): string {
  if (!payload || typeof payload !== 'object') return fallback;

  const error = payload as { detail?: unknown; message?: unknown };
  if (typeof error.detail === 'string') return error.detail;

  if (Array.isArray(error.detail)) {
    const firstError = error.detail[0] as { msg?: unknown } | undefined;
    if (typeof firstError?.msg === 'string') return firstError.msg;
  }

  if (error.detail && typeof error.detail === 'object') {
    const detail = error.detail as { message?: unknown };
    if (typeof detail.message === 'string') return detail.message;
  }

  return typeof error.message === 'string' ? error.message : fallback;
}

export async function request<T>(path: string, method = 'GET', body?: BodyInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(base + path, { method, body, headers: headersFor(body) });
  } catch {
    throw new Error('Нет соединения с сервером');
  }
  if (response.status === 401 && getToken()) {
    setToken(null);
    window.dispatchEvent(new Event('fts:unauthorized'));
  }
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    throw new Error(errorMessage(error, 'Не удалось выполнить запрос'));
  }
  return await response.json() as T;
}

export async function downloadFile(id: string, filename: string): Promise<void> {
  let response: Response;
  try {
    response = await fetch(base + `/api/documents/${id}/download`, {
      headers: headersFor(),
    });
  } catch {
    throw new Error('Нет соединения с сервером');
  }
  if (response.status === 401) {
    setToken(null);
    window.dispatchEvent(new Event('fts:unauthorized'));
  }
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    throw new Error(errorMessage(error, 'Не удалось скачать файл'));
  }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
