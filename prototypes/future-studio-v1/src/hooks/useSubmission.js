import { useRef, useState } from 'react';
import { getBatch, submitOrReconnect } from '../studio-api.js';
import { newRequestId } from '../studio-state.js';

/** Own the stable confirmation/retry request while its network outcome is unknown. */
export function useSubmission({ recovered, assertRuntimeSafe, onStart, onSnapshot, onError }) {
  const [pendingRequest, setPendingRequest] = useState(recovered.pendingRequest || null);
  const [connectionError, setConnectionError] = useState(recovered.pendingRequest ? '连接结果尚未确认，请重新连接查询任务。' : '');
  const [connecting, setConnecting] = useState(false);
  const [pollEpoch, setPollEpoch] = useState(0);
  const lock = useRef(false);
  async function send(pending, lookupFirst = false) {
    if (lock.current || (!lookupFirst && !assertRuntimeSafe())) return;
    lock.current = true; setConnecting(true); setConnectionError('');
    setPendingRequest(pending); onStart();
    try {
      const snapshot = await submitOrReconnect(pending.body, {kind: pending.kind, lookupFirst, beforeResubmit: assertRuntimeSafe});
      onSnapshot(snapshot); setPendingRequest(null); setPollEpoch((n) => n + 1);
    } catch (cause) {
      if (cause.connectionUnknown) setConnectionError(`连接中断，任务结果未知：${cause.message}。重新连接只会查询原任务。`);
      else { setPendingRequest(null); onError(cause); }
    } finally { lock.current = false; setConnecting(false); }
  }
  function submit(body) {
    const pending = pendingRequest || { kind: 'confirm', body: {...body, request_id: body.request_id || newRequestId()} };
    return send(pending, Boolean(pendingRequest));
  }
  function retry(batch, allowUncertain = false) {
    const pending = pendingRequest || {kind:'retry',body:{batch_id:batch.batch_id,request_id:newRequestId('retry'),allow_uncertain:allowUncertain}};
    return send(pending, Boolean(pendingRequest));
  }
  async function reconnect(batch) {
    if (pendingRequest) return send(pendingRequest, true);
    if (!batch?.batch_id || lock.current) return;
    lock.current = true; setConnecting(true);
    try { onSnapshot(await getBatch(batch.batch_id)); setConnectionError(''); setPollEpoch((n) => n + 1); }
    catch (cause) { setConnectionError(`连接尚未恢复：${cause.message}。服务端任务状态保持未知。`); }
    finally { lock.current = false; setConnecting(false); }
  }
  return { pendingRequest, connectionError, connecting, pollEpoch, submit, retry, reconnect,
    onDisconnect: (cause) => setConnectionError(`连接中断：${cause.message}。任务仍可能在后台运行，请重新连接查询。`) };
}
