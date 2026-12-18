import type { AuditResult, Health, Job, Workflow } from './types'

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

export const getHealth = (signal?: AbortSignal) => request<Health>('/api/health', undefined, { signal })

export const getLoginUrl = () => request<{ url: string }>('/api/auth/login')

export const getMe = (token: string) => request<{ open_id: string; name: string }>('/api/auth/me', token)

export const getDefaultWorkflow = (token: string, tableId: string, signal: AbortSignal) =>
  request<{ workflow: Workflow | null }>(`/api/workflows/default?table_id=${encodeURIComponent(tableId)}`, token, { signal })

export const getJobs = (token: string, workflow: Workflow, signal: AbortSignal) =>
  request<{ items: Job[] }>(`/api/jobs?limit=20&workflow=${workflow}`, token, { signal })

export const getJob = (token: string, id: string, signal: AbortSignal) =>
  request<Job>(`/api/jobs/${encodeURIComponent(id)}`, token, { signal })

export const getResults = (token: string, id: string, cursor = 0, signal?: AbortSignal) =>
  request<{ items: AuditResult[]; total: number; next_cursor: number | null }>(
    `/api/jobs/${encodeURIComponent(id)}/results?cursor=${cursor}&limit=100`, token, { signal },
  )

export async function submitJob(token: string, files: File[], workflow: Workflow): Promise<{ job_id: string; status: string; queue_position: number }> {
  const body = new FormData()
  for (const file of files) body.append('files', file, file.name)
  body.append('workflow', workflow)
  return request('/api/jobs', token, { method: 'POST', body })
}

export interface DevelopmentPage {
  id: number
  file_id: number
  page_number: number
  source_name: string
  status: string
  starts_new_record: boolean | null
  suggested_group: number
  fields: Record<string, string | string[]>
  warnings: string[]
  unreadable_fields: string[]
  error: string
  raw_text: string
}

export interface DevelopmentDraft {
  id: string
  position: number
  page_ids: number[]
  payload: {
    fields: Record<string, string>
    warnings: string[]
    operator_names: string[]
    participant_names: string[]
    operator_id: string
    participant_ids: string[]
  }
  status: string
  record_id: string
  record_url: string
  error: string
}

export interface FeishuUser {
  open_id: string
  name: string
  email?: string
  employee_no?: string
}

export const getDevelopmentPages = (token: string, jobId: string) =>
  request<{ items: DevelopmentPage[] }>(`/api/jobs/${encodeURIComponent(jobId)}/development/pages`, token)

export const confirmDevelopmentGroups = (token: string, jobId: string, groups: number[][]) =>
  request<{ items: DevelopmentDraft[] }>(`/api/jobs/${encodeURIComponent(jobId)}/development/groups`, token, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ groups }),
  })

export const getDevelopmentDrafts = (token: string, jobId: string) =>
  request<{ items: DevelopmentDraft[] }>(`/api/jobs/${encodeURIComponent(jobId)}/development/drafts`, token)

export const saveDevelopmentDraft = (token: string, jobId: string, draftId: string, values: Partial<DevelopmentDraft['payload']>) =>
  request<DevelopmentDraft>(`/api/jobs/${encodeURIComponent(jobId)}/development/drafts/${encodeURIComponent(draftId)}`, token, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(values),
  })

export const submitDevelopmentDrafts = (token: string, jobId: string, draftIds: string[]) =>
  request<{ items: Array<{ draft_id: string; status: string; error?: string; record_id?: string; record_url?: string }> }>(
    `/api/jobs/${encodeURIComponent(jobId)}/development/submit`, token, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ draft_ids: draftIds }),
    },
  )

export const getDevelopmentSchema = (token: string) =>
  request<{ places: string[] }>('/api/development/schema', token)

export const getDevelopmentUsers = (token: string) =>
  request<{ items: FeishuUser[] }>('/api/development/users', token)

export async function getDevelopmentPageImage(token: string, jobId: string, pageId: number): Promise<string> {
  const response = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/development/pages/${pageId}/image`, {
    headers: { Authorization: `Bearer ${token}` },
  })
  if (!response.ok) throw new ApiError('无法加载扫描页', response.status)
  return URL.createObjectURL(await response.blob())
}
