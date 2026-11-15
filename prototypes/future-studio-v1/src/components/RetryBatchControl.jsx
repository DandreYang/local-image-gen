import { useState } from 'react';

export function RetryBatchControl({ batch, onRetry, disabled }) {
  const [allowUncertain, setAllowUncertain] = useState(false);
  if (!batch || !['partial','failed','interrupted'].includes(batch.status)) return null;
  const incomplete = (batch.jobs || []).filter((job) => job.status !== 'done');
  const uncertain = Boolean(batch.uncertain || incomplete.some((job) => job.status === 'interrupted' && job.retry_safe !== true));
  return <div className="retry-batch-control">
    <p>已保留 {batch.done || (batch.jobs || []).filter((job) => job.status === 'done').length} 张成功结果。{incomplete.length} 项未完成。</p>
    <ul>{incomplete.map((job) => <li key={job.id}>任务 {job.id}：{job.error || (job.status === 'interrupted' ? '中断，结果未知' : '未完成')}</li>)}</ul>
    {uncertain && <label className="uncertain-consent"><input type="checkbox" checked={allowUncertain} onChange={(event) => setAllowUncertain(event.target.checked)} disabled={disabled} />上次调用结果未知，可能已消耗额度。我确认重新调用这些未完成项。</label>}
    <button type="button" className="secondary-action" disabled={disabled || (uncertain && !allowUncertain)} onClick={() => onRetry(uncertain && allowUncertain)}>仅重试未完成项</button>
  </div>;
}
