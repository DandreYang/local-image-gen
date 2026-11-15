import test from 'node:test';
import assert from 'node:assert/strict';
import { updateJobDraft, matchBatchOutputs, validateBriefCapabilities, buildRevisionJob, parseStudioRecovery, removeJobReference } from '../src/studio-state.js';
import { submitOrReconnect, getBatchByRequest, retryBatch, exportArtifact } from '../src/studio-api.js';

const response = (body, status = 200) => ({ ok: status < 400, status, text: async () => JSON.stringify(body) });
test('different job drafts remain independent and candidate synchronization is explicit', () => {
  const brief = {mode:'variants',jobs:[{id:'1',draft:'a'},{id:'2',draft:'b'}]};
  assert.deepEqual(updateJobDraft(brief,'2','changed').jobs.map(x=>x.draft), ['a','changed']);
  assert.deepEqual(updateJobDraft({...brief, mode:'candidates'},'1','same',true).jobs.map(x=>x.draft), ['same','same']);
  assert.deepEqual(updateJobDraft(brief,'1','same',true).jobs.map(x=>x.draft), ['same','b']);
});
test('partial retry output matching includes successful images from the original batch', () => {
  const old={id:'images/a.png',name:'a.png',batch_id:'old'};
  const fresh={id:'images/b.png',name:'b.png',batch_id:'retry'};
  assert.deepEqual(matchBatchOutputs([old,fresh],{batch_id:'retry',results:[{image:'/tmp/a.png'},{image:'/tmp/b.png'}]}),[old,fresh]);
});

test('canonical result IDs select only those assets in result order and deduplicate', () => {
  const original = {id:'images/original/result.png',name:'result.png',batch_id:'old'};
  const retry = {id:'images/retry/result.png',name:'result.png',batch_id:'retry'};
  const extra = {id:'images/retry/extra.png',name:'extra.png',batch_id:'retry'};
  assert.deepEqual(matchBatchOutputs([extra,original,retry], {batch_id:'retry',results:[
    {image_id:retry.id,image:'/tmp/result.png'},
    {image_id:original.id},
    {image_id:retry.id},
  ]}), [retry,original]);
});

test('provided canonical IDs including null never fall back to paths or batch membership', () => {
  const item = {id:'images/original/result.png',name:'result.png',batch_id:'same'};
  for (const image_id of [null, '', 'images/missing/result.png']) {
    assert.deepEqual(matchBatchOutputs([item], {batch_id:'same',results:[{image_id,image:item.id}]}), []);
  }
});

test('legacy paths use normalized full IDs and the longest matching suffix', () => {
  const short = {id:'one/result.png',name:'result.png'};
  const long = {id:'images/one/result.png',name:'result.png'};
  const other = {id:'images/other/result.png',name:'result.png'};
  for (const image of ['images/one/result.png', './images/one/result.png', 'C:\\outputs\\images\\one\\result.png', '/tmp/output/images/one/result.png']) {
    assert.deepEqual(matchBatchOutputs([short,other,long], {results:[{image}]}), [long]);
  }
});

test('legacy matching rejects conflicting library paths and ambiguous basenames', () => {
  const one = {id:'images/one/result.png',name:'result.png',batch_id:'same'};
  const other = {id:'images/other/result.png',name:'result.png'};
  assert.deepEqual(matchBatchOutputs([one,other], {batch_id:'same',results:[{image:'result.png'}]}), []);
  for (const image of ['images/missing/result.png', '/tmp/output/images/missing/result.png']) {
    assert.deepEqual(matchBatchOutputs([one], {batch_id:'same',results:[{image}]}), []);
  }
  assert.deepEqual(matchBatchOutputs([one], {results:[{image:'result.png'}]}), [one]);
  assert.deepEqual(matchBatchOutputs([other,one], {batch_id:'same',results:[]}), [one]);
});

test('legacy relative paths cannot borrow a library ID from a nested suffix', () => {
  const item = {id:'images/one/result.png',name:'result.png'};
  for (const image of ['images/missing/images/one/result.png', 'archive/images/one/result.png', 'images\\missing\\images\\one\\result.png']) {
    assert.deepEqual(matchBatchOutputs([item], {results:[{image}]}), []);
  }
  assert.deepEqual(matchBatchOutputs([item], {results:[{image:'/tmp/archive/images/one/result.png'}]}), [item]);
});
test('capability validation counts the extra series reference and never truncates', () => {
  const models=[{provider:'grok',model:'m',max_reference_images:2,max_outputs_per_call:1}];
  const job={provider:'grok',model:'m',images:['a','b'],chain_prev:true};
  assert.match(validateBriefCapabilities({jobs:[job]},models),/参考.*3.*2/);
  assert.equal(validateBriefCapabilities({jobs:[{...job,chain_prev:false}]},models),'');
});
test('revision and recovery preserve ordered reference identities and roles', () => {
  const job=buildRevisionJob({result:{draft:'d',images:['selected','style'],reference_roles:['auto','style']},instruction:'x',workPrompt:'p',settings:{},selectedItem:{id:'selected'},provider:'grok',aspect:'1:1'});
  assert.deepEqual(job.images,['selected','style']);assert.deepEqual(job.reference_roles,['auto','style']);
  const recovered=parseStudioRecovery({referenceIds:['style'],referenceRoles:['style'],pendingRequest:{kind:'confirm',body:{request_id:'confirm-123'}}});
  assert.deepEqual(recovered.referenceIds,['style']);assert.deepEqual(recovered.referenceRoles,['style']);assert.equal(recovered.pendingRequest.body.request_id,'confirm-123');
});
test('lost confirmation response reconnects by the same request id without another generation',async()=>{
  const original=globalThis.fetch; const seen=[];
  globalThis.fetch=async(url)=>{seen.push(url);if(url.endsWith('confirm-generate'))throw new TypeError('offline');return response({success:true,batch_id:'found',status:'running'});};
  try{const result=await submitOrReconnect({request_id:'confirm-123',jobs:[{id:'1'}]});assert.equal(result.batch_id,'found');assert.equal(seen.length,2);assert.match(seen[1],/request_id=confirm-123/);}finally{globalThis.fetch=original;}
});
test('unknown connectivity does not resubmit; authoritative 404 permits one same-key resend',async()=>{
  const original=globalThis.fetch;let calls=0;
  globalThis.fetch=async()=>{calls++;throw new TypeError('offline');};
  try{await assert.rejects(submitOrReconnect({request_id:'confirm-123'}),/offline/);assert.equal(calls,2);
    calls=0;globalThis.fetch=async(url)=>{calls++;if(calls===1)throw new TypeError('lost');if(url.includes('request_id='))return response({error:'missing'},404);return response({success:true,batch_id:'resent'});};
    assert.equal((await submitOrReconnect({request_id:'confirm-123'})).batch_id,'resent');assert.equal(calls,3);
  }finally{globalThis.fetch=original;}
});
test('retry and export preserve explicit parameters and expose typed conflicts',async()=>{
  const original=globalThis.fetch;const seen=[];
  globalThis.fetch=async(url,options)=>{seen.push([url,JSON.parse(options.body)]);return response({success:true});};
  try{await retryBatch({batch_id:'b',request_id:'retry-123',allow_uncertain:true});await exportArtifact({image:'images/a.png',width:641,height:853,format:'webp',fit:'cover',background:'#ffffff',focus_x:0,focus_y:1});assert.equal(seen[0][1].allow_uncertain,true);assert.equal(seen[1][1].width,641);
    globalThis.fetch=async()=>response({error:'unknown',code:'UNKNOWN_ATTEMPT'},409);await assert.rejects(getBatchByRequest('retry-123'),e=>e.status===409&&e.code==='UNKNOWN_ATTEMPT');
  }finally{globalThis.fetch=original;}
});

test('removing a reference retains aligned IDs and roles and removes its old prompt instruction',async()=>{
 const {removeJobReference}=await import('../src/studio-state.js');
 const brief={jobs:[{id:'a',images:['selected','style','product'],reference_roles:['auto','style','product'],draft:'base 参考图 1：按画面描述使用参考，不自动将参考人物带入画面。 参考图 2：只参考视觉风格、色彩和质感，不要求参考人物入画。 参考图 3：参考产品外形与细节，不要求参考人物入画。\n修改要求：\n1. 更亮'},{id:'b',images:['other'],reference_roles:['layout'],draft:'other'}]};
 const updated=removeJobReference(brief,'a',1);
 assert.deepEqual(updated.jobs[0].images,['selected','product']);assert.deepEqual(updated.jobs[0].reference_roles,['auto','product']);assert.doesNotMatch(updated.jobs[0].draft,/参考图 3：|只参考视觉风格/);assert.match(updated.jobs[0].draft,/参考图 2：参考产品/);assert.match(updated.jobs[0].draft,/修改要求：\n1. 更亮/);assert.deepEqual(updated.jobs[1],brief.jobs[1]);
});


test('removing a reference preserves all user-authored additions after reference notes',async()=>{
 const {removeJobReference}=await import('../src/studio-state.js');
 for(const draft of ['画面：城市海报。 参考图 1：只参考风格。 参考图 2：只参考构图。 追加要求：标题必须是红色。','base 参考图 1：只参考视觉风格、色彩和质感，不要求参考人物入画。 追加要求：标题必须是红色。']){
  const result=removeJobReference({jobs:[{id:'a',images:['style','layout'],reference_roles:['style','layout'],draft}]},'a',0);
  assert.match(result.jobs[0].draft,/追加要求：标题必须是红色。/);
 }
});

test('removing a series user reference retains and renumbers the previous result reference', () => {
  const auto = '按画面描述使用参考，不自动将参考人物带入画面。';
  const style = '只参考视觉风格、色彩和质感，不要求参考人物入画。';
  const product = '参考产品外形与细节，不要求参考人物入画。';
  const brief = {jobs:[{id:'2',chain_prev:true,images:['style','product'],reference_roles:['style','product'],requirements:['保留杯子'],draft:`杯子套图。 参考图 1：${auto} 参考图 2：${style} 参考图 3：${product} 历史要求：保留杯子。 用户追加：蓝色背景。`}]};
  const updated = removeJobReference(brief,'2',0).jobs[0];
  assert.deepEqual(updated.images,['product']);
  assert.deepEqual(updated.reference_roles,['product']);
  assert.deepEqual(updated.requirements,['保留杯子']);
  assert.equal(updated.chain_prev,true);
  assert.match(updated.draft,new RegExp(`参考图 1：${auto}`));
  assert.match(updated.draft,new RegExp(`参考图 2：${product}`));
  assert.doesNotMatch(updated.draft,/只参考视觉风格|参考图 3：/);
  assert.match(updated.draft,/历史要求：保留杯子。 用户追加：蓝色背景。/);
  const last = removeJobReference({jobs:[updated]},'2',0).jobs[0];
  assert.deepEqual(last.images,[]);
  assert.match(last.draft,new RegExp(`参考图 1：${auto}`));
  assert.doesNotMatch(last.draft,/参考图 2：|参考产品外形/);
});

test('reference removal keeps historical no-person requirements ahead of identity and auto roles', () => {
  const style = '只参考视觉风格、色彩和质感，不要求参考人物入画。';
  for (const historical of [{draft:'历史要求：不要人物。'}, {draft:'保留产品。',requirements:['不要人物']}]) {
    const job = {id:'a',chain_prev:true,images:['style','identity'],reference_roles:['style','identity'],...historical};
    job.draft += ` 参考图 1：肖像要求：保持参考人物同一张脸和气质。 参考图 2：${style} 参考图 3：无人物要求优先，不将参考人物带入画面。 用户追加：更亮。`;
    const updated = removeJobReference({jobs:[job]},'a',0).jobs[0];
    assert.match(updated.draft,/参考图 1：按画面描述使用参考/);
    assert.match(updated.draft,/参考图 2：无人物要求优先，不将参考人物带入画面。/);
    assert.doesNotMatch(updated.draft,/肖像要求|只参考人物身份|参考图 3：/);
    assert.match(updated.draft,/用户追加：更亮。/);
    assert.deepEqual(updated.requirements,job.requirements);
  }
});

test('rebuilt reference notes stay before the intact revision requirements and user additions', () => {
  const block = '\n修改要求：\n1. 不要人物。\n2. 保留杯子。\n用户追加：背景更亮。';
  const oldNotes = '参考图 1：肖像要求：保持参考人物同一张脸和气质。 参考图 2：只参考视觉风格、色彩和质感，不要求参考人物入画。 参考图 3：无人物要求优先，不将参考人物带入画面。';
  for (const draft of [`咖啡产品。 ${oldNotes}${block}`, `咖啡产品。${block} ${oldNotes}`]) {
    const job = {id:'a',chain_prev:true,images:['style','identity'],reference_roles:['style','identity'],draft};
    const updated = removeJobReference({jobs:[job]},'a',0).jobs[0];
    const headerAt = updated.draft.indexOf('\n修改要求：\n');
    assert.notEqual(headerAt,-1);
    assert.equal(updated.draft.slice(headerAt),block);
    assert.match(updated.draft.slice(0,headerAt),/参考图 1：按画面描述使用参考/);
    assert.match(updated.draft.slice(0,headerAt),/参考图 2：无人物要求优先，不将参考人物带入画面。/);
    assert.doesNotMatch(updated.draft,/肖像要求|参考图 3：/);
  }
});

test('a superseded retry recovers the authoritative existing snapshot with one POST', async () => {
  const original = globalThis.fetch;
  const seen = [];
  const existing = {success:true,batch_id:'latest-retry',status:'queued',results:[],jobs:[{id:'1',status:'queued'}]};
  globalThis.fetch = async (url,options) => {
    seen.push({url,method:options?.method});
    return response({success:false,error:'already retried',code:'RETRY_SUPERSEDED',existing_batch:existing},409);
  };
  try {
    assert.deepEqual(await submitOrReconnect({batch_id:'original',request_id:'retry-new'}, {kind:'retry'}), existing);
    assert.deepEqual(seen,[{url:'/studio-api/api/retry-batch',method:'POST'}]);
  } finally { globalThis.fetch = original; }
});

test('only an explicit superseded retry conflict with a usable snapshot can recover', async () => {
  const original = globalThis.fetch;
  const existing = {success:true,batch_id:'latest-retry',status:'queued'};
  const conflicts = [
    {status:409,code:'UNKNOWN_ATTEMPT',existing_batch:existing},
    {status:409,code:'OTHER_CONFLICT',existing_batch:existing},
    {status:500,code:'RETRY_SUPERSEDED',existing_batch:existing},
    {status:409,code:'RETRY_SUPERSEDED',existing_batch:null},
    {status:409,code:'RETRY_SUPERSEDED',existing_batch:{}},
  ];
  try {
    for (const conflict of conflicts) {
      let calls = 0;
      globalThis.fetch = async () => { calls += 1; return response({success:false,error:'conflict',...conflict},conflict.status); };
      await assert.rejects(retryBatch({batch_id:'original',request_id:'retry-new'}), error => {
        assert.equal(error.status,conflict.status);
        assert.equal(error.code,conflict.code);
        assert.deepEqual(error.existing_batch,conflict.existing_batch);
        return true;
      });
      assert.equal(calls,1);
    }
    globalThis.fetch = async () => response({success:false,error:'conflict',code:'RETRY_SUPERSEDED',existing_batch:existing},409);
    await assert.rejects(getBatchByRequest('retry-new'), error => error.existing_batch.batch_id === existing.batch_id);
  } finally { globalThis.fetch = original; }
});

test('completion delivery preserves newer editing context while recovering undelivered results', async () => {
  const {completionDeliveryPlan} = await import('../src/studio-state.js');
  const snapshot={batch_id:'batch-new',status:'done'};
  const context={currentBatchId:'batch-new',view:'generating',deliveredBatchIds:[],selectedItem:{id:'old',batch_id:'batch-old'},versions:[],generatedItems:[]};
  assert.equal(completionDeliveryPlan(snapshot,context),'present');
  assert.equal(completionDeliveryPlan(snapshot,{...context,view:'refine',selectedItem:{id:'other-work',batch_id:'other'}}),'pending');
  assert.equal(completionDeliveryPlan(snapshot,{...context,view:'library'}),'pending');
  assert.equal(completionDeliveryPlan(snapshot,{...context,currentBatchId:'newer-batch'}),'stale');
  assert.equal(completionDeliveryPlan(snapshot,{...context,currentBatchId:null}),'stale');
  assert.equal(completionDeliveryPlan(snapshot,{...context,deliveredBatchIds:['batch-new'],view:'refine'}),'replay');
  // Legacy sessions had no delivery ledger; an already visible result is evidence.
  for (const visible of [{selectedItem:{id:'result',batch_id:'batch-new'}},{versions:[{id:'result',batch_id:'batch-new'}]},{generatedItems:[{id:'result',batch_id:'batch-new'}]}]) {
    assert.equal(completionDeliveryPlan(snapshot,{...context,...visible,view:'refine'}),'replay');
  }
  // Retried results may carry old successes, but a new retry batch still delivers.
  const retry={batch_id:'retry-new',status:'partial',results:[{image_id:'old-success'},{image_id:'new-success'}]};
  assert.equal(completionDeliveryPlan(retry,{...context,currentBatchId:'retry-new',deliveredBatchIds:['batch-old'],generatedItems:[{id:'old-success',batch_id:'batch-old'}]}),'present');
  assert.equal(completionDeliveryPlan(retry,{...context,currentBatchId:'retry-new',view:'library',deliveredBatchIds:['batch-old']}),'pending');
});

test('delivery identity survives recovery while legacy sessions remain valid', () => {
  const state=parseStudioRecovery({prompt:'p',deliveredBatchIds:['batch-old',null,7,'batch-new']});
  assert.deepEqual(state.deliveredBatchIds,['batch-old','batch-new']);
  assert.deepEqual(parseStudioRecovery({prompt:'legacy'}).deliveredBatchIds,[]);
});

test('a recovered revision keeps its parent chain from recovery and the actual fresh library response', async () => {
  const {completionVersionChain}=await import('../src/studio-state.js');
  const grand={id:'images/grand.png'},parent={id:'images/parent.png',parent:grand.id,title:'recovered'};
  const child={id:'images/child.png',parent:parent.id};
  assert.deepEqual(completionVersionChain({versions:[grand,parent],selectedItem:parent,libraryItems:[child],outputs:[child]},child).map(item=>item.id),[grand.id,parent.id,child.id]);
  const freshParent={id:'./images//parent.png',parent:'images/grand.png',title:'fresh'};
  const chain=completionVersionChain({versions:[grand,parent],selectedItem:parent,libraryItems:[freshParent,child],outputs:[child]},child);
  assert.deepEqual(chain.map(item=>item.id),[grand.id,parent.id,child.id]);assert.equal(chain[1].title,'fresh');
});

test('a stale failed or interrupted snapshot cannot enter a newer or pending confirmation', async () => {
  const {isCurrentBatchSnapshot}=await import('../src/studio-state.js');
  for(const status of ['failed','interrupted']) {
    const old={batch_id:'old',status};
    assert.equal(isCurrentBatchSnapshot(old,null),false);
    assert.equal(isCurrentBatchSnapshot(old,'new-retry'),false);
    assert.equal(isCurrentBatchSnapshot({...old,batch_id:'new-retry'},'new-retry'),true);
  }
  assert.equal(isCurrentBatchSnapshot(undefined,'new-retry'),false);
});
