import { invoke, isTauri } from '@tauri-apps/api/core';
import { untrack } from 'svelte';
export type Connection = { url: string; token: string };
export type Health = { status: 'ok' | 'data_incompatible' | 'data_newer'; data_folder: string; detail?: string | null };
export let connection: Connection;
/** Number of requests in flight; the activity bar reads it. */
export const activity = $state({ count: 0 });

export async function connect(): Promise<Health> {
  if (isTauri()) connection = await invoke<Connection>('connection');
  else {
    // Development: `?url=…&token=…` from the sidecar's first stdout line.
    const query = new URLSearchParams(location.search);
    if (query.has('url') && query.has('token')) {
      sessionStorage.setItem('echoroo-dev', JSON.stringify({ url: query.get('url'), token: query.get('token') }));
      history.replaceState(null, '', location.pathname + location.hash);
    }
    connection = JSON.parse(sessionStorage.getItem('echoroo-dev') || 'null');
    if (!connection || !/^http:\/\/127\.0\.0\.1:\d+$/.test(connection.url)) throw Error('disconnected');
  }
  return api<Health>('/health');
}
/** JSON by default; `binary` returns the response body as an ArrayBuffer. */
export async function api<T>(path: string, body?: unknown, method = body === undefined ? 'GET' : 'POST', binary = false): Promise<T> {
  untrack(() => activity.count++);
  try {
    let response: Response;
    try {
      response = await fetch(connection.url + path, {
        method,
        headers: { Authorization: `Bearer ${connection.token}`, 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch { throw Error('disconnected'); }
    if (!response.ok) throw Error((await response.json()).detail || 'unknown_error');
    return binary ? response.arrayBuffer() as Promise<T> : response.json();
  } finally { untrack(() => activity.count--); }
}
// Last payload per GET path fetched through `fresh`, so a page opened again shows it at once while it refreshes.
// Opt-in: spectrograms and other bulky GETs stay out of it.
const recent = new Map<string, unknown>();
export const cached = <T>(path: string) => recent.get(path) as T | undefined;
export const fresh = <T>(path: string) => api<T>(path).then(data => { recent.set(path, data); return data; });
export function audioURL(id: number) {
  return `${connection.url}/recordings/${id}/audio?token=${encodeURIComponent(connection.token)}`;
}
export function sourceAudioURL(kind: string, id: number) {
  return `${connection.url}/sources/${kind}/${id}/audio?token=${encodeURIComponent(connection.token)}`;
}
export function mediaURL(path: string) {
  return `${connection.url}${path}?token=${encodeURIComponent(connection.token)}`;
}
