export type JobStatus = 'queued' | 'processing' | 'review' | 'completed' | 'partial' | 'failed'
export type Severity = 'normal' | 'review' | 'exception'
export type Workflow = 'colony' | 'development'

export interface JobFile {
  id: number
  filename: string
  size_bytes: number
  status: string
  error: string
  page_count: number
  result_count: number
}

export interface Job {
  id: string
  workflow: Workflow
  table_id: string
  status: JobStatus
  created_at: string
  updated_at: string
  started_at: string
  finished_at: string
  progress_done: number
  progress_total: number
  message: string
  error: string
  normal_count: number
  review_count: number
  exception_count: number
  written_count: number
  queue_position: number
  files?: JobFile[]
}

export interface WorkflowProps {
  token: string
  jobs: Job[]
  selectedId: string
  selectedJob: Job | null
  onRefresh: () => void
  onSelectJob: (id: string) => void
  onJobCreated: (id: string) => void
}

export function isReviewReady(job: Job) {
  return job.status !== 'queued' && job.status !== 'processing'
}

export interface AuditResult {
  severity: Severity
  record_id: string
  来源图片: string
  '单号(OCR)': string | number
  '样品序号(OCR)': string | number
  '样品名称(OCR)': string
  '单号(总表)': string | number
  '样品序号(总表)': string | number
  '样品名称(总表)': string
  原细菌总数: string | number
  新细菌总数: string | number
  原真菌总数: string | number
  新真菌总数: string | number
  细菌整页原文: string
  细菌局部复查原文: string
  真菌整页原文: string
  真菌局部复查原文: string
  复查结论: string
  处理状态: string
  写入状态?: string
  写入错误?: string
}

export interface Health {
  ok: boolean
  configured: boolean
  missing_config: string[]
  queue_size: number
  active_job_id: string | null
  workflows?: Partial<Record<Workflow, { configured: boolean; missing_config: string[] }>>
}
