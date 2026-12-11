import type { AuditResult, Health, Job } from './types'

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message)
  }
}

async function request<T>(path: string, token?: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers)
  if (token) headers.set('Authorization', `Bearer ${token}`)
  const response = await fetch(path, { ...init, headers })
  const data = await response.json().catch(() => ({})) as Record<string, unknown>
  if (!response.ok) {
    throw new ApiError(String(data.detail || `请求失败（${response.status}）`), response.status)
  }
  return data as T
}

export const getHealth = () => request<Health>('/api/health')

export const getLoginUrl = () => request<{ url: string }>('/api/auth/login')

export const getMe = (token: string) => request<{ open_id: string; name: string }>('/api/auth/me', token)

export const getJobs = (token: string) => request<{ items: Job[] }>('/api/jobs?limit=20', token)

export const getJob = (token: string, id: string) => request<Job>(`/api/jobs/${encodeURIComponent(id)}`, token)

export const getResults = (token: string, id: string, cursor = 0) =>
  request<{ items: AuditResult[]; total: number; next_cursor: number | null }>(
    `/api/jobs/${encodeURIComponent(id)}/results?cursor=${cursor}&limit=100`, token,
  )

export async function submitJob(token: string, files: File[]): Promise<{ job_id: string; status: string; queue_position: number }> {
  const body = new FormData()
  for (const file of files) body.append('files', file, file.name)
  return request('/api/jobs', token, { method: 'POST', body })
}
