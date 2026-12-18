import { useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, CheckCircle2, ChevronDown, ChevronRight, Clock3, FileUp, LoaderCircle, RefreshCw, UploadCloud, X } from 'lucide-react'
import { getResults, submitJob } from './api'
import { isReviewReady } from './types'
import type { AuditResult, WorkflowProps } from './types'

function formatDate(value: string) {
  if (!value) return '—'
  return new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }).format(new Date(value))
}

function formatSize(bytes: number) {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function statusLabel(status: string) {
  return ({ queued: '排队中', processing: '处理中', review: '待核对', completed: '已完成', partial: '部分完成', failed: '失败' } as Record<string, string>)[status] || status
}

function severityLabel(severity: string) {
  return ({ normal: '正常', review: '需核对', exception: '异常' } as Record<string, string>)[severity] || severity
}

export default function ColonyWorkflow({ token, jobs, selectedId, selectedJob, onRefresh, onSelectJob, onJobCreated, queueSize }: WorkflowProps & { queueSize?: number }) {
  const [files, setFiles] = useState<File[]>([])
  const [dragging, setDragging] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const fileInput = useRef<HTMLInputElement>(null)

  function appendFiles(incoming: FileList | File[]) {
    const accepted = Array.from(incoming).filter((file) => /\.(jpe?g|png|pdf)$/i.test(file.name))
    const rejected = incoming.length - accepted.length
    setFiles((current) => [...current, ...accepted])
    setError(rejected ? `${rejected} 个文件类型不支持，请选择 JPG、PNG 或 PDF。` : '')
  }

  async function startJob() {
    if (busy || !files.length) return
    setBusy(true)
    setError('')
    try {
      const created = await submitJob(token, files, 'colony')
      setFiles((current) => current.filter((file) => !files.includes(file)))
      onJobCreated(created.job_id)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '提交失败')
    } finally {
      setBusy(false)
    }
  }

  return <>
      {error && <section className="notice error" role="alert"><AlertTriangle size={17} /><span>{error}</span><button aria-label="关闭" onClick={() => setError('')}><X size={15} /></button></section>}
      <section className="panel upload-panel">
        <div className="section-heading"><div><span className="eyebrow">新建批次</span><h1>上传扫描件</h1></div><span className="format-pill">JPG · PNG · PDF</span></div>
        <div
          className={`dropzone ${dragging ? 'dragging' : ''} ${files.length ? 'has-files' : ''}`}
          onDragOver={(event) => { event.preventDefault(); setDragging(true) }}
          onDragLeave={() => setDragging(false)}
          onDrop={(event) => { event.preventDefault(); setDragging(false); appendFiles(event.dataTransfer.files) }}
        >
          <div className="upload-icon"><UploadCloud size={22} /></div>
          <strong>{files.length ? `已选择 ${files.length} 个文件` : '拖放扫描件到这里'}</strong>
          <span>支持多张图片和多页 PDF，不设单批文件上限</span>
          <button className="browse-button" onClick={() => fileInput.current?.click()}><FileUp size={15} />选择文件</button>
          <input ref={fileInput} hidden type="file" multiple accept=".jpg,.jpeg,.png,.pdf" onChange={(event) => { if (event.target.files) appendFiles(event.target.files); event.target.value = '' }} />
        </div>
        {files.length > 0 && <div className="selected-files">{files.map((file, index) => <div className="selected-file" key={`${file.name}-${index}`}><span className="file-type">{file.name.split('.').pop()?.toUpperCase()}</span><span className="file-name" title={file.name}>{file.name}</span><span className="file-size">{formatSize(file.size)}</span><button onClick={() => setFiles((items) => items.filter((_, i) => i !== index))} aria-label="移除文件"><X size={14} /></button></div>)}</div>}
        <div className="upload-footnote"><span>识别整页后按「单号＋样品序号」匹配</span><span>结果写入两个 OCR 字段</span></div>
        <button className="primary-button" disabled={!files.length || busy} onClick={startJob}>
          {busy ? <LoaderCircle className="spin" size={17} /> : <FileUp size={17} />}
          {busy ? '正在提交…' : '加入识别队列'}
        </button>
      </section>

      <section className="panel progress-panel">
        <div className="section-heading compact"><div><span className="eyebrow">任务中心</span><h2>批次进度</h2></div>{queueSize !== undefined && <span className="queue-label"><span className="queue-dot" />排队 {queueSize}</span>}</div>
        {selectedJob ? <div className="active-job">
          <div className="active-job-top"><span className={`status-pill ${selectedJob.status}`}><span className="status-dot" />{statusLabel(selectedJob.status)}</span><span className="timestamp">{formatDate(selectedJob.created_at)}</span></div>
          <strong className="job-message">{selectedJob.message || statusLabel(selectedJob.status)}</strong>
          {selectedJob.status === 'queued' && <div className="queue-position"><Clock3 size={14} />前方还有 {Math.max(0, selectedJob.queue_position - 1)} 个批次</div>}
          {selectedJob.status === 'processing' && <div className="progress-track"><span style={{ width: `${selectedJob.progress_total ? Math.max(8, (selectedJob.progress_done / selectedJob.progress_total) * 100) : 8}%` }} /></div>}
          <div className="job-stats"><span><b>{selectedJob.progress_done}/{selectedJob.progress_total}</b> 文件</span><span><b>{selectedJob.written_count}</b> 条已回写</span><span><b>{selectedJob.exception_count}</b> 条异常</span></div>
          {selectedJob.error && <div className="job-error">{selectedJob.error}</div>}
        </div> : <div className="empty-state"><Clock3 size={20} /><span>上传扫描件后，这里会显示排队和识别进度。</span></div>}
      </section>

      <section className="panel history-panel">
        <div className="section-heading compact"><div><span className="eyebrow">最近 90 天</span><h2>最近批次</h2></div><button className="icon-button" title="刷新" onClick={onRefresh}><RefreshCw size={15} /></button></div>
        {jobs.length ? <div className="history-list">{jobs.map((job) => <button className={`history-item ${selectedId === job.id ? 'selected' : ''}`} key={job.id} onClick={() => onSelectJob(job.id)}>
          <span className={`history-indicator ${job.status}`} />
          <span className="history-main"><strong>{formatDate(job.created_at)} · {statusLabel(job.status)}</strong><small>{job.progress_total} 个文件 · 已回写 {job.written_count} 条</small></span>
          {selectedId === job.id ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
        </button>)}</div> : <div className="empty-state small"><span>暂无批次记录。</span></div>}
      </section>
      {selectedJob && isReviewReady(selectedJob) && <ColonyResults key={selectedJob.id} token={token} jobId={selectedJob.id} />}
  </>
}

function ColonyResults({ token, jobId }: { token: string; jobId: string }) {
  const [results, setResults] = useState<AuditResult[]>([])
  const [nextCursor, setNextCursor] = useState<number | null>(null)
  const [filter, setFilter] = useState<'all' | 'review' | 'exception'>('all')
  const [expanded, setExpanded] = useState<number | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const visibleResults = useMemo(() => results.filter((item) => filter === 'all' || item.severity === filter), [results, filter])

  useEffect(() => {
    const controller = new AbortController()
    getResults(token, jobId, 0, controller.signal).then((page) => {
      if (controller.signal.aborted) return
      setResults(page.items)
      setNextCursor(page.next_cursor)
    }).catch((cause) => {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : '无法读取核对结果')
    })
    return () => controller.abort()
  }, [token, jobId])

  async function loadMore() {
    if (loading || nextCursor === null) return
    setLoading(true)
    setError('')
    try {
      const page = await getResults(token, jobId, nextCursor)
      setResults((current) => [...current, ...page.items])
      setNextCursor(page.next_cursor)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '无法继续读取核对结果')
    } finally {
      setLoading(false)
    }
  }

  if (!results.length) return error ? <p className="notice error" role="alert">{error}</p> : null
  return (
      <section className="panel result-panel">
        <div className="section-heading compact result-heading"><div><span className="eyebrow">核对结果</span><h2>识别明细 <span className="result-total">{results.length}{nextCursor !== null ? '+' : ''}</span></h2></div></div>
        <div className="filters"><button className={filter === 'all' ? 'active' : ''} onClick={() => setFilter('all')}>全部</button><button className={filter === 'review' ? 'active' : ''} onClick={() => setFilter('review')}>需核对</button><button className={filter === 'exception' ? 'active' : ''} onClick={() => setFilter('exception')}>异常</button></div>
        <div className="result-list">{visibleResults.map((item, index) => <article className={`result-card ${item.severity}`} key={`${item.record_id}-${index}`}>
          <button className="result-summary" onClick={() => setExpanded(expanded === index ? null : index)}>
            <span className={`severity-mark ${item.severity}`}>{item.severity === 'normal' ? <CheckCircle2 size={15} /> : <AlertTriangle size={15} />}</span>
            <span className="result-identity"><strong>{String(item['单号(OCR)'] || '未识别单号')} · {String(item['样品序号(OCR)'] || '—')}</strong><small>{item['样品名称(总表)'] || item['样品名称(OCR)'] || item.来源图片}</small></span>
            <span className={`severity-text ${item.severity}`}>{severityLabel(item.severity)}</span>
            {expanded === index ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          </button>
          <div className="value-pair"><span>细菌 <b>{String(item['新细菌总数'] || '—')}</b></span><span>真菌 <b>{String(item['新真菌总数'] || '—')}</b></span></div>
          {expanded === index && <div className="result-detail"><p>{item['处理状态']}</p>{item['复查结论'] && <p>{item['复查结论']}</p>}{item['写入错误'] && <p className="job-error">{item['写入错误']}</p>}<small>{item.来源图片}</small></div>}
        </article>)}</div>
        {nextCursor !== null && <button className="load-more" disabled={loading} onClick={loadMore}>加载更多核对项</button>}
        {error && <p className="job-error" role="alert">{error}</p>}
        <p className="review-hint">绿色和黄色结果仅写入 OCR 字段；红色异常需重新上传核对。</p>
      </section>
  )
}
