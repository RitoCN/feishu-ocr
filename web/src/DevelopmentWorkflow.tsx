import { useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, CheckCircle2, Clock3, FileUp, LoaderCircle, RefreshCw, Save, Send, X } from 'lucide-react'
import {
  confirmDevelopmentGroups, getDevelopmentDrafts, getDevelopmentPageImage, getDevelopmentPages,
  getDevelopmentSchema, getDevelopmentUsers, saveDevelopmentDraft, submitJob, submitDevelopmentDrafts,
} from './api'
import type { DevelopmentDraft, DevelopmentPage, FeishuUser } from './api'
import { isReviewReady } from './types'
import type { WorkflowProps } from './types'

const textFields: Array<[string, string]> = [
  ['name', '名称'], ['date', '日期'], ['weather', '天气'], ['temperature', '温度'],
  ['air_circulation', '空气流通状况'], ['relative_humidity', '相对湿度'], ['location', '地点'],
  ['purpose', '试验目的'], ['conditions', '实验条件'], ['process', '实验过程'],
  ['conclusion', '实验结论'], ['notes', '备注'],
]

function statusText(status: string) {
  return ({ queued: '排队中', processing: '识别中', review: '待核对', completed: '已提交', partial: '部分提交', failed: '失败' } as Record<string, string>)[status] || status
}

function PageImage({ token, jobId, page }: { token: string; jobId: string; page: DevelopmentPage }) {
  const [source, setSource] = useState('')
  useEffect(() => {
    let objectUrl = ''
    let alive = true
    getDevelopmentPageImage(token, jobId, page.id).then((url) => {
      objectUrl = url
      if (alive) setSource(url)
      else URL.revokeObjectURL(url)
    }).catch(() => { if (alive) setSource('') })
    return () => {
      alive = false
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [token, jobId, page.id])
  return source ? <a className="scan-image-link" href={source} target="_blank" rel="noreferrer" title="打开原始扫描页"><img className="scan-preview" src={source} alt={page.source_name} /></a> : <div className="scan-preview placeholder">扫描页暂不可用</div>
}

export default function DevelopmentWorkflow({ token, jobs, selectedId, selectedJob: job, onRefresh, onSelectJob, onJobCreated }: WorkflowProps) {
  const [files, setFiles] = useState<File[]>([])
  const [places, setPlaces] = useState<string[]>([])
  const [users, setUsers] = useState<FeishuUser[]>([])
  const [lookupError, setLookupError] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [dragging, setDragging] = useState(false)
  const fileInput = useRef<HTMLInputElement>(null)

  useEffect(() => {
    let alive = true
    Promise.allSettled([getDevelopmentSchema(token), getDevelopmentUsers(token)]).then(([schema, roster]) => {
      if (!alive) return
      if (schema.status === 'fulfilled') setPlaces(schema.value.places)
      if (roster.status === 'fulfilled') setUsers(roster.value.items)
      const failures = [schema, roster].filter((item): item is PromiseRejectedResult => item.status === 'rejected')
      if (failures.length) setLookupError(failures.map((item) => item.reason instanceof Error ? item.reason.message : '无法读取飞书字段或通讯录').join('；'))
    })
    return () => { alive = false }
  }, [token])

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
      const result = await submitJob(token, files, 'development')
      setFiles((current) => current.filter((file) => !files.includes(file)))
      onJobCreated(result.job_id)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '提交失败')
    } finally {
      setBusy(false)
    }
  }

  return <>
    <section className="panel upload-panel">
      <div className="section-heading"><div><span className="eyebrow">开发原始记录</span><h1>上传手写扫描件</h1></div><span className="format-pill">JPG · PNG · PDF</span></div>
      <div className={`dropzone ${dragging ? 'dragging' : ''} ${files.length ? 'has-files' : ''}`}
        onDragOver={(event) => { event.preventDefault(); setDragging(true) }}
        onDragLeave={() => setDragging(false)}
        onDrop={(event) => { event.preventDefault(); setDragging(false); appendFiles(event.dataTransfer.files) }}>
        <strong>{files.length ? `已选择 ${files.length} 个文件` : '拖放扫描件到这里'}</strong>
        <span>支持批量图片和多页 PDF，OCR 后可调整实验分页</span>
        <button className="browse-button" onClick={() => fileInput.current?.click()}><FileUp size={15} />选择文件</button>
        <input ref={fileInput} hidden type="file" multiple accept=".jpg,.jpeg,.png,.pdf" onChange={(event) => { if (event.target.files) appendFiles(event.target.files); event.target.value = '' }} />
      </div>
      {files.map((file, index) => <div className="selected-file" key={`${file.name}-${index}`}><span className="file-name">{file.name}</span><button onClick={() => setFiles((items) => items.filter((_, i) => i !== index))} aria-label="移除文件"><X size={14} /></button></div>)}
      {error && <div className="notice error"><AlertTriangle size={16} /><span>{error}</span><button aria-label="关闭" onClick={() => setError('')}><X size={14} /></button></div>}
      {lookupError && <div className="notice warning"><AlertTriangle size={16} /><span>{lookupError}</span></div>}
      <button className="primary-button" disabled={!files.length || busy} onClick={startJob}>
        {busy ? <LoaderCircle className="spin" size={17} /> : <FileUp size={17} />}{busy ? '正在提交…' : '开始识别'}
      </button>
    </section>

    <section className="panel progress-panel">
      <div className="section-heading compact"><h2>批次进度</h2></div>
      {job ? <div className="active-job">
        <span className={`status-pill ${job.status}`}>{statusText(job.status)}</span>
        <strong className="job-message">{job.message}</strong>
        {job.status === 'queued' && <div className="queue-position"><Clock3 size={14} />前方还有 {Math.max(0, job.queue_position - 1)} 个批次</div>}
        {job.status === 'processing' && <div className="progress-track"><span style={{ width: `${job.progress_total ? Math.max(8, job.progress_done / job.progress_total * 100) : 8}%` }} /></div>}
        {job.error && <div className="job-error">{job.error}</div>}
      </div> : <div className="empty-state"><Clock3 size={20} /><span>上传扫描件后，这里会显示排队和识别进度。</span></div>}
    </section>

    <section className="panel history-panel">
      <div className="section-heading compact"><h2>最近批次</h2><button className="icon-button" aria-label="刷新" onClick={onRefresh}><RefreshCw size={15} /></button></div>
      {jobs.length ? <div className="history-list">{jobs.map((item) => <button className={`history-item ${selectedId === item.id ? 'selected' : ''}`} key={item.id} onClick={() => onSelectJob(item.id)}>
        <span className={`history-indicator ${item.status}`} /><span className="history-main"><strong>{statusText(item.status)}</strong><small>{item.progress_total} 个文件 · {item.message}</small></span>
      </button>)}</div> : <div className="empty-state small">暂无开发记录批次。</div>}
    </section>

    {job && isReviewReady(job) && <DevelopmentReview key={job.id} token={token} jobId={job.id} places={places} users={users} onRefresh={onRefresh} />}
  </>
}

interface ReviewProps {
  token: string
  jobId: string
  places: string[]
  users: FeishuUser[]
  onRefresh: () => void
}

function DevelopmentReview({ token, jobId, places, users, onRefresh }: ReviewProps) {
  const [pages, setPages] = useState<DevelopmentPage[]>([])
  const [drafts, setDrafts] = useState<DevelopmentDraft[]>([])
  const [pageGroups, setPageGroups] = useState<Record<number, number>>({})
  const [error, setError] = useState('')
  const [editingGroups, setEditingGroups] = useState(false)
  const [busy, setBusy] = useState(false)
  const [savingId, setSavingId] = useState('')
  const [submitting, setSubmitting] = useState(false)

  const groupKeys = [...new Set(pages.map((page) => pageGroups[page.id] || page.suggested_group || 1))]
  const userNameCounts = useMemo(() => users.reduce<Record<string, number>>((counts, user) => {
    counts[user.name] = (counts[user.name] || 0) + 1
    return counts
  }, {}), [users])

  useEffect(() => {
    let alive = true
    Promise.all([getDevelopmentPages(token, jobId), getDevelopmentDrafts(token, jobId)]).then(([pageResult, draftResult]) => {
      if (!alive) return
      setPages(pageResult.items)
      setDrafts(draftResult.items)
      const groups = draftResult.items.length
        ? draftResult.items.flatMap((draft) => draft.page_ids.map((pageId) => [pageId, draft.position]))
        : pageResult.items.map((page) => [page.id, page.suggested_group || 1])
      setPageGroups(Object.fromEntries(groups))
    }).catch((cause) => {
      if (alive) setError(cause instanceof Error ? cause.message : '无法加载核对草稿')
    })
    return () => { alive = false }
  }, [token, jobId])

  function userLabel(user: FeishuUser) {
    if (userNameCounts[user.name] < 2) return user.name
    const account = user.email || user.employee_no || user.open_id.slice(-6)
    return `${user.name} · ${account}`
  }

  async function confirmGroups() {
    setBusy(true)
    setError('')
    try {
      const groups = groupKeys.map((key) => pages.filter((page) => (pageGroups[page.id] || page.suggested_group || 1) === key).map((page) => page.id))
      const result = await confirmDevelopmentGroups(token, jobId, groups)
      setDrafts(result.items)
      setEditingGroups(false)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '分页确认失败')
    } finally {
      setBusy(false)
    }
  }

  function updateDraft(draftId: string, update: (draft: DevelopmentDraft) => DevelopmentDraft) {
    setDrafts((items) => items.map((item) => item.id === draftId ? update(item) : item))
  }

  function setField(draftId: string, field: string, value: string) {
    updateDraft(draftId, (draft) => ({ ...draft, payload: { ...draft.payload, fields: { ...draft.payload.fields, [field]: value } } }))
  }

  async function persistDraft(draft: DevelopmentDraft) {
    const saved = await saveDevelopmentDraft(token, jobId, draft.id, {
      fields: draft.payload.fields,
      operator_id: draft.payload.operator_id,
      participant_ids: draft.payload.participant_ids,
    })
    updateDraft(saved.id, (current) => current.payload === draft.payload ? saved : { ...saved, payload: current.payload })
  }

  async function saveDraft(draft: DevelopmentDraft) {
    setSavingId(draft.id)
    setError('')
    try {
      await persistDraft(draft)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '草稿保存失败')
    } finally {
      setSavingId('')
    }
  }

  async function submitDrafts(ids: string[]) {
    if (!ids.length) return
    setSubmitting(true)
    setError('')
    try {
      for (const draft of drafts.filter((item) => ids.includes(item.id))) {
        if (draft.status === 'draft' || draft.status === 'failed') await persistDraft(draft)
      }
      const result = await submitDevelopmentDrafts(token, jobId, ids)
      for (const item of result.items) {
        updateDraft(item.draft_id, (draft) => ({
          ...draft, status: item.status, error: item.error || '',
          record_id: item.record_id || '', record_url: item.record_url || '',
        }))
      }
      onRefresh()
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '提交记录失败')
      // A lost response can leave Feishu's submission complete. Recover its status without replacing edits.
      try {
        const latest = await getDevelopmentDrafts(token, jobId)
        for (const item of latest.items) {
          if (ids.includes(item.id) && ['submitted', 'submitting', 'retry'].includes(item.status)) {
            updateDraft(item.id, (draft) => ({ ...item, payload: draft.payload }))
          }
        }
      } catch {
        // Keep the current edits and let the user retry.
      }
      onRefresh()
    } finally {
      setSubmitting(false)
    }
  }

  function assignUnclearText(draft: DevelopmentDraft, field: string) {
    const current = draft.payload.fields[field] || ''
    const unclear = draft.payload.fields.unassigned_text || ''
    if (!unclear.trim()) return
    setField(draft.id, field, current ? `${current}\n${unclear}` : unclear)
    setField(draft.id, 'unassigned_text', '')
  }

  return <>
    {error && <div className="notice error" role="alert"><AlertTriangle size={16} /><span>{error}</span><button aria-label="关闭" onClick={() => setError('')}><X size={14} /></button></div>}
    {pages.length > 0 && (!drafts.length || editingGroups) && <section className="panel development-review">
      <div className="section-heading compact"><div><span className="eyebrow">逐页核对</span><h2>确认实验分页</h2></div><span className="result-total">{pages.length} 页</span></div>
      <p className="review-hint">根据页眉建议的分组可在下方调整。每个实验应包含首页和全部续页。</p>
      {pages.map((page) => <article className="development-page" key={page.id}>
        <PageImage token={token} jobId={jobId} page={page} />
        <div className="development-page-copy"><strong>{page.source_name}</strong>
          {page.status === 'failed' ? <p className="job-error">识别失败：{page.error}</p> : <>
            {page.warnings.map((warning, index) => <p className="review-warning" key={index}>{warning}</p>)}
            {page.unreadable_fields.length > 0 && <p className="review-warning">看不清：{page.unreadable_fields.join('、')}</p>}
            <small>{String(page.fields.name || '')} {String(page.fields.date || '')} {String(page.fields.location || '')}</small>
            <details className="ocr-raw"><summary>查看原始识别文本</summary><pre>{page.raw_text || '无识别文本'}</pre></details>
          </>}
          <label className="field-label">所属实验
            <select value={pageGroups[page.id] || page.suggested_group || 1} onChange={(event) => {
              const value = event.target.value
              const next = value === 'new' ? Math.max(0, ...Object.values(pageGroups)) + 1 : Number(value)
              setPageGroups((current) => ({ ...current, [page.id]: next }))
            }}>
              {groupKeys.map((key) => <option value={key} key={key}>实验 {key}</option>)}
              <option value="new">设为新实验首页</option>
            </select>
          </label>
        </div>
      </article>)}
      <div className="draft-actions">{drafts.length > 0 && <button className="secondary-button" disabled={busy} onClick={() => setEditingGroups(false)}>返回草稿</button>}<button className="primary-button" disabled={busy} onClick={confirmGroups}>{busy ? <LoaderCircle className="spin" size={17} /> : <CheckCircle2 size={17} />}确认分页并生成草稿</button></div>
    </section>}

    {drafts.length > 0 && !editingGroups && <section className="panel development-review">
      <div className="section-heading compact"><div><span className="eyebrow">草稿核对</span><h2>实验记录</h2></div><div className="draft-heading-actions">{!drafts.some((draft) => ['submitted', 'submitting', 'retry'].includes(draft.status)) && <button className="secondary-button" disabled={submitting || Boolean(savingId)} onClick={() => setEditingGroups(true)}>调整分页</button>}<button className="secondary-button" disabled={submitting || Boolean(savingId) || drafts.every((draft) => draft.status === 'submitted')} onClick={() => void submitDrafts(drafts.filter((draft) => draft.status !== 'submitted').map((draft) => draft.id))}><Send size={15} />批量提交未提交项</button></div></div>
      {drafts.map((draft) => <article className="development-draft" key={draft.id}>
        <div className="draft-heading"><div><span className="eyebrow">实验 {draft.position} · {draft.page_ids.length} 页</span><h3>{draft.payload.fields.name || '未识别名称'}</h3></div><span className={`status-pill ${draft.status === 'submitted' ? 'completed' : draft.status === 'failed' ? 'failed' : draft.status === 'submitting' ? 'processing' : draft.status === 'retry' ? 'partial' : 'review'}`}>{draft.status === 'submitted' ? '已提交' : draft.status === 'failed' ? '需修改' : draft.status === 'submitting' ? '提交中' : draft.status === 'retry' ? '待重试' : '草稿'}</span></div>
        <div className="draft-pages">{draft.page_ids.map((pageId) => {
          const page = pages.find((item) => item.id === pageId)
          return page ? <div className="draft-page" key={pageId}><PageImage token={token} jobId={jobId} page={page} /><small>{page.source_name}</small></div> : null
        })}</div>
        {draft.payload.warnings.map((warning, index) => <div className="review-warning" key={index}><AlertTriangle size={14} />{warning}</div>)}
        {draft.error && <div className="job-error">{draft.error}</div>}
        {draft.status === 'submitted' && draft.record_url && <a className="record-link" href={draft.record_url} target="_blank" rel="noreferrer">打开飞书记录 {draft.record_id}</a>}
        {(draft.status === 'draft' || draft.status === 'failed') && <fieldset className="draft-editor" disabled={submitting}>
          <div className="development-fields">
            {textFields.map(([key, label]) => <label className={`field-label ${['purpose', 'conditions', 'process', 'conclusion', 'notes'].includes(key) ? 'wide' : ''}`} key={key}>{label}
              {key === 'location' ? <select value={draft.payload.fields.location || ''} onChange={(event) => setField(draft.id, key, event.target.value)}><option value="">请选择地点</option>{draft.payload.fields.location && !places.includes(draft.payload.fields.location) && <option value={draft.payload.fields.location}>{draft.payload.fields.location}（OCR）</option>}{places.map((place) => <option value={place} key={place}>{place}</option>)}</select>
                : ['purpose', 'conditions', 'process', 'conclusion', 'notes'].includes(key) || key === 'unassigned_text' ? <textarea rows={key === 'process' ? 5 : 3} value={draft.payload.fields[key] || ''} onChange={(event) => setField(draft.id, key, event.target.value)} />
                  : <input value={draft.payload.fields[key] || ''} onChange={(event) => setField(draft.id, key, event.target.value)} placeholder={key === 'date' ? 'YYYY-MM-DD' : ''} />}
            </label>)}
            <label className="field-label wide">无法归类的手写内容<textarea rows={3} value={draft.payload.fields.unassigned_text || ''} onChange={(event) => setField(draft.id, 'unassigned_text', event.target.value)} /></label>
          </div>
          {draft.payload.fields.unassigned_text?.trim() && <div className="assign-actions">{[['purpose', '试验目的'], ['conditions', '实验条件'], ['process', '实验过程'], ['conclusion', '实验结论'], ['notes', '备注']].map(([key, label]) => <button className="small-button" key={key} onClick={() => assignUnclearText(draft, key)}>归入{label}</button>)}</div>}
          <div className="person-pickers">
            <div><strong>操作员识别</strong><small>{draft.payload.operator_names.join('、') || '未识别姓名'}{draft.payload.operator_names.some((name) => userNameCounts[name] > 1) ? ' · 存在同名账号，可留空' : ''}</small><label className="field-label">飞书账号<select value={draft.payload.operator_id || ''} onChange={(event) => updateDraft(draft.id, (item) => ({ ...item, payload: { ...item.payload, operator_id: event.target.value } }))}><option value="">留空</option>{users.map((user) => <option value={user.open_id} key={user.open_id}>{userLabel(user)}</option>)}</select></label></div>
            <div><strong>参加人员识别</strong><small>{draft.payload.participant_names.join('、') || '未识别姓名'}{draft.payload.participant_names.some((name) => userNameCounts[name] > 1) ? ' · 存在同名账号，可留空' : ''}</small><label className="field-label">选择飞书账号，可多选<select multiple value={draft.payload.participant_ids || []} onChange={(event) => updateDraft(draft.id, (item) => ({ ...item, payload: { ...item.payload, participant_ids: Array.from(event.target.selectedOptions, (option) => option.value) } }))}>{users.map((user) => <option value={user.open_id} key={user.open_id}>{userLabel(user)}</option>)}</select></label></div>
          </div>
          <div className="draft-actions"><button className="secondary-button" disabled={Boolean(savingId)} onClick={() => void saveDraft(draft)}>{savingId === draft.id ? <LoaderCircle className="spin" size={15} /> : <Save size={15} />}保存草稿</button><button className="primary-button" disabled={Boolean(savingId)} onClick={() => void submitDrafts([draft.id])}><Send size={15} />提交此记录</button></div>
        </fieldset>}
        {draft.status === 'retry' && <button className="primary-button retry-button" disabled={submitting} onClick={() => void submitDrafts([draft.id])}><Send size={15} />使用相同内容重试</button>}
        {draft.status === 'submitting' && <button className="primary-button retry-button" disabled={submitting} onClick={() => void submitDrafts([draft.id])}><Send size={15} />恢复提交</button>}
      </article>)}
    </section>}
  </>
}
