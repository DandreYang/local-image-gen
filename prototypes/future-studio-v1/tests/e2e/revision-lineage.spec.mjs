import { test as base, expect } from '@playwright/test';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createServer } from 'node:net';
import { mkdir, mkdtemp, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';

// Opt in with a private QA root. This suite owns its fixture server and never
// connects to an existing preview or asks a real provider to generate anything.
const sandbox = process.env.STUDIO_LINEAGE_SANDBOX;
const repo = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../..');
// Owned-child cleanup helpers also support a local stubborn-child fault probe.
function ownedChildExited(child) {
  return !child?.pid || child.exitCode !== null || child.signalCode !== null;
}

function signalOwnedChildAndWait(child, signal, timeoutMs) {
  if (ownedChildExited(child)) return Promise.resolve(true);
  return new Promise((resolve, reject) => {
    let timer;
    function finish(exited, error) {
      clearTimeout(timer);
      child.off('exit', onExit); child.off('error', onError);
      if (error) reject(error); else resolve(exited);
    }
    function onExit() { finish(true); }
    function onError(error) { finish(false, error); }
    child.once('exit', onExit); child.once('error', onError);
    timer = setTimeout(() => finish(false), timeoutMs);
    try {
      if (!child.kill(signal) && ownedChildExited(child)) finish(true);
    } catch (error) { finish(false, error); }
  });
}

async function stopOwnedChild(child, {graceMs = 10000, killMs = 5000} = {}) {
  if (ownedChildExited(child)) return;
  let interruptError;
  try {
    if (await signalOwnedChildAndWait(child, 'SIGINT', graceMs)) return;
  } catch (error) { interruptError = error; }
  let killError;
  try { await signalOwnedChildAndWait(child, 'SIGKILL', killMs); }
  catch (error) { killError = error; }
  const reaped = ownedChildExited(child);
  const error = new Error(`Owned fixture PID ${child.pid} did not stop after SIGINT (${graceMs} ms); SIGKILL ${reaped ? 'reaped the child' : `did not reap the child within ${killMs} ms`}`, {cause: killError || interruptError});
  error.cleanup = {pid:child.pid, forced:true, reaped};
  throw error;
}

async function finishOwnedFixture(stop, saveEvidence, evidence) {
  let cleanupError;
  try { await stop(); }
  catch (error) {
    cleanupError = error;
    evidence.cleanup_error = {message:error.message, ...error.cleanup};
  } finally {
    try { await saveEvidence(); }
    catch (error) {
      if (cleanupError) throw new AggregateError([cleanupError,error], 'Fixture cleanup and evidence persistence failed');
      throw error;
    }
  }
  if (cleanupError) throw cleanupError;
}

const test = base.extend({
  lineage: async ({}, use, testInfo) => {
    if (!sandbox || !path.isAbsolute(sandbox) || !/^\/(?:private\/)?tmp\//.test(sandbox)) throw new Error('Set STUDIO_LINEAGE_SANDBOX to an isolated /private/tmp/... directory.');
    await mkdir(sandbox, {recursive:true});
    const root = await mkdtemp(path.join(sandbox, 'lineage-'));
    const outputs = path.join(root, 'outputs');
    for (const dir of ['outputs','share','browser-profile']) await mkdir(path.join(root,dir));
    const probe = createServer(); probe.listen(0,'127.0.0.1'); await once(probe,'listening');
    const port = probe.address().port; await new Promise(resolve=>probe.close(resolve));
    const url = `http://127.0.0.1:${port}`;
    let processHandle, log = '';
    const evidence = {title:testInfo.title, url, outputs, requests:[], receipts:[], blocked_external:[]};
    async function start() {
      processHandle = spawn(process.env.STUDIO_LINEAGE_PYTHON || 'python3', ['studio/server.py','--fixture','--host','127.0.0.1','--port',String(port),'--no-open'], {
        cwd:repo, env:{PATH:process.env.PATH, LANG:'en_US.UTF-8', PYTHONDONTWRITEBYTECODE:'1', PYTHONUNBUFFERED:'1', HOME:process.env.HOME, USERPROFILE:process.env.USERPROFILE, XAI_API_KEY:'', OPENAI_API_KEY:'', GEMINI_API_KEY:'', GOOGLE_API_KEY:'', NANOBANANA_API_KEY:'', LOCAL_IMAGE_GEN_HOME:path.join(root,'share'), LOCAL_IMAGE_GEN_STUDIO_OUTPUTS:outputs, LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK:'1'}, stdio:['ignore','pipe','pipe'],
      });
      processHandle.stdout.on('data',chunk=>{log+=chunk;});processHandle.stderr.on('data',chunk=>{log+=chunk;});
      await expect.poll(async()=>{try{const response=await fetch(`${url}/api/doctor`);if(!response.ok)return false;const doctor=await response.json();evidence.doctor=doctor;return doctor.success===true && doctor.studio_runtime?.fixture===true && doctor.studio_runtime?.outputs_root===outputs;}catch{return false;}},{timeout:20000}).toBe(true);
      evidence.doctor_history=[...(evidence.doctor_history || []),evidence.doctor.studio_runtime];
    }
    async function stop() {
      try { await stopOwnedChild(processHandle); }
      catch (error) { evidence.cleanup_error = {message:error.message, ...error.cleanup}; throw error; }
    }
    try {
      const html=await readFile(path.join(repo,'studio/client/index.html'),'utf8');
      evidence.client={sha256:createHash('sha256').update(html).digest('hex'),assets:[...html.matchAll(/(?:src|href)="([^\"]*\/assets\/[^\"]+)"/g)].map(match=>match[1])};
      expect(evidence.client.assets.length).toBeGreaterThan(0);expect(html).not.toContain('/src/main.jsx');
      await start();await use({root,outputs,url,evidence,restart:async()=>{await stop();await start();}});
    } finally {
      await finishOwnedFixture(stop, async () => {
        const saved = await Promise.allSettled([
          writeFile(path.join(root,'server.log'),log),
          writeFile(path.join(root,'evidence.json'),JSON.stringify(evidence,null,2)),
        ]);
        const errors = saved.filter(result => result.status === 'rejected').map(result => result.reason);
        if (saved[1].status === 'fulfilled') {
          try { await testInfo.attach('lineage-evidence',{path:path.join(root,'evidence.json'),contentType:'application/json'}); }
          catch (error) { errors.push(error); }
        }
        if (errors.length) throw new AggregateError(errors, 'Fixture evidence persistence failed');
      }, evidence);
    }
  },
  context: async ({playwright,lineage}, use) => {
    const context=await playwright.chromium.launchPersistentContext(path.join(lineage.root,'browser-profile'),{headless:true,executablePath:process.env.STUDIO_LINEAGE_CHROME || undefined,baseURL:lineage.url,viewport:{width:1440,height:1024},serviceWorkers:'block'});
    await context.route('**/*',async route=>{
      const url=new URL(route.request().url());
      if (['http:','https:'].includes(url.protocol) && !['127.0.0.1','localhost','[::1]'].includes(url.hostname)) {lineage.evidence.blocked_external.push(url.origin);await route.abort('blockedbyclient');return;}
      await route.continue();
    });
    try {await use(context);}finally{await context.close();expect(lineage.evidence.blocked_external).toEqual([]);}
  },
});

test.skip(!sandbox,'Set STUDIO_LINEAGE_SANDBOX for isolated, zero-quota production-client QA.');
test.setTimeout(90000);

async function library(page) {const response=await page.request.get('/studio-api/api/library');expect(response.ok()).toBe(true);return (await response.json()).items;}
async function receipt(lineage,item) {
  const stored=JSON.parse(await readFile(path.join(lineage.outputs,item.id.replace(/\.[^.]+$/,'.json')),'utf8'));
  expect(stored).toMatchObject({provider:'fixture',auth:'fixture'});
  expect(stored).toEqual(item.receipt);lineage.evidence.receipts.push({id:item.id,...stored});return stored;
}
async function confirm(page,lineage,{parent,images,roles,version}={}) {
  const pending=page.waitForResponse(response=>response.url().endsWith('/api/confirm-generate') && response.request().method()==='POST');
  await page.getByRole('button',{name:'确认并生成',exact:true}).click();
  const response=await pending;expect(response.ok()).toBe(true);
  const body=response.request().postDataJSON(),batch=await response.json();
  lineage.evidence.requests.push({route:'confirm-generate',body,batch_id:batch.batch_id});
  if(version) {expect(body.parent).toBe(parent);expect(body.jobs).toHaveLength(1);expect(body.jobs[0]).toMatchObject({profile:'edit',images,reference_roles:roles});await expect(page.locator('.work-title')).toContainText(`V${version} · 共 ${version} 版`);}
  else {expect(body.jobs).toHaveLength(3);await expect(page.locator('.candidate-card')).toHaveCount(3);}
  const items=(await library(page)).filter(item=>item.batch_id===batch.batch_id);expect(items).toHaveLength(version?1:3);
  return {body,items};
}
async function submitPreparedRevision(page,lineage) {
  const pending=page.waitForResponse(response=>response.url().endsWith('/api/revise') && response.request().method()==='POST');
  await page.getByRole('button',{name:'生成下一版',exact:true}).click();
  const response=await pending;expect(response.ok()).toBe(true);const result=await response.json();
  lineage.evidence.requests.push({route:'revise',body:response.request().postDataJSON(),result});
  await expect(page.getByRole('dialog')).toBeVisible();return result;
}
async function prepareRevision(page,lineage,message) {
  await page.getByRole('textbox',{name:'改稿要求'}).fill(message);
  return submitPreparedRevision(page,lineage);
}

async function reloadAndPrepareRevision(page,lineage,message) {
  let count=0,release,held,heldRequest;
  const gate=new Promise(resolve=>{release=resolve;});
  const intercepted=new Promise(resolve=>{held=resolve;});
  const routeRecovery=async route=>{count+=1;if(count===2){heldRequest=route.request();held();await gate;}await route.continue();};
  await page.route('**/api/library',routeRecovery);
  try {
    await page.reload();await intercepted;
    await expect(page.getByText('FIXTURE 测试',{exact:true})).toBeVisible();
    await page.getByRole('textbox',{name:'改稿要求'}).fill(message);
    await expect.poll(()=>page.evaluate(()=>JSON.parse(sessionStorage.getItem('local-studio:active-session:v1')).instruction)).toBe(message);
    await expect(page.getByRole('button',{name:'生成下一版',exact:true})).toBeEnabled();
    const restored=page.waitForResponse(response=>response.request()===heldRequest);
    release();await (await restored).finished();await page.waitForLoadState('networkidle');
    lineage.evidence.recovery_input={message,after:await page.getByRole('textbox',{name:'改稿要求'}).inputValue(),stored:await page.evaluate(()=>JSON.parse(sessionStorage.getItem('local-studio:active-session:v1')).instruction)};
    await expect(page.getByRole('textbox',{name:'改稿要求'})).toHaveValue(message);
    expect(lineage.evidence.recovery_input.stored).toBe(message);
    await expect(page.getByRole('button',{name:'生成下一版',exact:true})).toBeEnabled();
  } finally {release();await page.unroute('**/api/library',routeRecovery);}
  return submitPreparedRevision(page,lineage);
}

async function begin(page,lineage,style=false) {
  await page.goto(lineage.url);await expect(page.getByText('FIXTURE 测试',{exact:true})).toBeVisible();
  if(style) {
    const bytes=await page.evaluate(()=>{const canvas=document.createElement('canvas');canvas.width=16;canvas.height=16;const context=canvas.getContext('2d');context.fillStyle='#2784a0';context.fillRect(0,0,16,16);return canvas.toDataURL('image/png').split(',')[1];});
    await page.locator('input[type=file]').setInputFiles({name:'style-reference.png',mimeType:'image/png',buffer:Buffer.from(bytes,'base64')});
    await page.getByRole('combobox',{name:/参考 1 用途/}).click();await page.getByRole('option',{name:'视觉风格',exact:true}).click();
  }
  await page.getByRole('textbox',{name:'画面描述'}).fill('QA 城市建筑海报，三张候选，不要人物，保留右上留白');
  await page.getByRole('button',{name:'开始生成',exact:true}).click();await expect(page.getByRole('dialog')).toBeVisible();
  const initial=await confirm(page,lineage);
  await page.getByRole('button',{name:'选择 02',exact:true}).click();
  const selectedSrc=await page.locator('.art-canvas img').getAttribute('src');
  const selected=initial.items.find(item=>selectedSrc.endsWith(item.id));expect(selected).toBeTruthy();
  return {selected,styleId:initial.body.jobs[0].images[0]};
}

// Existing studio.spec covers one edit and export preview. This adds persisted
// lineage across two real confirmations, a process restart, and actual export.
test('two edits survive refresh and server restart; restart removes old bases and export is recoverable',async({page,lineage})=>{
  const {selected}=await begin(page,lineage);const original=selected.id;
  await prepareRevision(page,lineage,'天空改为暖金色，保留右上留白');
  const first=(await confirm(page,lineage,{parent:original,images:[original],roles:['auto'],version:2})).items[0];
  const r1=await receipt(lineage,first);expect(r1).toMatchObject({parent:original,edit_base:original,reference_images:[original],reference_roles:['auto'],user_reference_images:[],user_reference_roles:[]});
  await page.reload();await expect(page.locator('.work-title')).toContainText('V2 · 共 2 版');
  const secondDraft=await prepareRevision(page,lineage,'背景换成深蓝色，标题保留红色');
  expect(secondDraft.images).toEqual([first.id]);expect(secondDraft.draft).toContain('天空改为暖金色');
  await lineage.restart();await page.reload();await expect(page.getByRole('dialog')).toBeVisible();
  await expect(page.getByRole('textbox',{name:'真正发送给模型的画面说明'})).toHaveValue(secondDraft.draft);
  await expect(page.getByText('FIXTURE 测试',{exact:true})).toBeVisible();
  await page.screenshot({path:path.join(lineage.root,'round-two-restored-confirm.png'),fullPage:true});
  const second=(await confirm(page,lineage,{parent:first.id,images:[first.id],roles:['auto'],version:3})).items[0];
  const r2=await receipt(lineage,second);expect(r2).toMatchObject({parent:first.id,edit_base:first.id,reference_images:[first.id],reference_roles:['auto'],user_reference_images:[],user_reference_roles:[],session_id:r1.session_id});expect(r2.reference_images).not.toContain(original);
  const restart=await prepareRevision(page,lineage,'从头重做城市海报，继续保留右上留白');
  expect(restart.images).toEqual([]);expect(restart.reference_roles).toEqual([]);expect(restart.draft).toContain('天空改为暖金色');expect(restart.draft).toContain('标题保留红色');
  const restarted=(await confirm(page,lineage,{parent:second.id,images:[],roles:[],version:4})).items[0];
  expect(await receipt(lineage,restarted)).toMatchObject({parent:second.id,edit_base:null,reference_images:[],user_reference_images:[]});
  await page.getByRole('button',{name:'导出',exact:true}).click();await page.getByRole('button',{name:'自定义尺寸',exact:true}).click();
  await page.getByRole('spinbutton',{name:'宽度（像素）'}).fill('641');await page.getByRole('spinbutton',{name:'高度（像素）'}).fill('853');
  const exportResponse=page.waitForResponse(response=>response.url().endsWith('/api/export'));
  await page.getByRole('button',{name:'导出 641 × 853 · PNG',exact:true}).click();
  const response=await exportResponse;expect(response.ok()).toBe(true);const exported=await response.json();
  expect(exported).toMatchObject({success:true,model_calls:0,item:{actual_width:641,actual_height:853,actual_mime:'image/png'}});
  lineage.evidence.requests.push({route:'export',body:response.request().postDataJSON(),result:exported});
  await page.getByRole('button',{name:'素材库',exact:true}).click();await page.locator(`.library-grid img[src*="${exported.item.name}"]`).waitFor();
  await lineage.restart();await page.reload();
  expect((await library(page)).find(item=>item.id===exported.item.id)).toMatchObject({actual_width:641,actual_height:853,actual_mime:'image/png'});
  const derived=JSON.parse(await readFile(path.join(lineage.outputs,exported.item.id.replace(/\.[^.]+$/,'.json')),'utf8'));expect(derived.model_calls).toBe(0);expect(derived.derived_from).toBeTruthy();
  const png=await readFile(path.join(lineage.outputs,exported.item.id));expect(png.subarray(0,8)).toEqual(Buffer.from([137,80,78,71,13,10,26,10]));expect(png.readUInt32BE(16)).toBe(641);expect(png.readUInt32BE(20)).toBe(853);expect(derived.sha256).toBe(createHash('sha256').update(png).digest('hex'));
  lineage.evidence.exported={id:exported.item.id,receipt:derived,actual_png:{width:png.readUInt32BE(16),height:png.readUInt32BE(20),sha256:derived.sha256}};
  await expect(page.getByText('FIXTURE 测试',{exact:true})).toBeVisible();
  await page.locator(`.library-grid img[src*="${exported.item.name}"]`).waitFor();
  await page.screenshot({path:path.join(lineage.root,'lineage-export-library.png'),fullPage:true});
});

test('a user style reference stays across edits until explicitly removed, then never resurrects',async({page,lineage})=>{
  const {selected,styleId}=await begin(page,lineage,true);expect(styleId).toBeTruthy();
  const original=await receipt(lineage,selected);expect(original).toMatchObject({reference_images:[styleId],reference_roles:['style'],user_reference_images:[styleId],user_reference_roles:['style']});
  await prepareRevision(page,lineage,'改成暖金色，保留构图');
  const first=(await confirm(page,lineage,{parent:selected.id,images:[selected.id,styleId],roles:['auto','style'],version:2})).items[0];
  expect(await receipt(lineage,first)).toMatchObject({edit_base:selected.id,user_reference_images:[styleId],user_reference_roles:['style']});
  const restartWithStyle=await prepareRevision(page,lineage,'从头重做，保留原始风格参考和构图');expect(restartWithStyle.images).toEqual([styleId]);expect(restartWithStyle.reference_roles).toEqual(['style']);expect(restartWithStyle.draft).toContain('改成暖金色');
  const freshWithStyle=(await confirm(page,lineage,{parent:first.id,images:[styleId],roles:['style'],version:3})).items[0];
  expect(await receipt(lineage,freshWithStyle)).toMatchObject({edit_base:null,reference_images:[styleId],reference_roles:['style'],user_reference_images:[styleId],user_reference_roles:['style']});
  const retained=await prepareRevision(page,lineage,'文字保持红色');expect(retained.images).toEqual([freshWithStyle.id,styleId]);expect(retained.reference_roles).toEqual(['auto','style']);
  await page.getByRole('button',{name:'移除参考图 2',exact:true}).click();
  const second=(await confirm(page,lineage,{parent:freshWithStyle.id,images:[freshWithStyle.id],roles:['auto'],version:4})).items[0];
  expect(await receipt(lineage,second)).toMatchObject({edit_base:freshWithStyle.id,reference_images:[freshWithStyle.id],user_reference_images:[],user_reference_roles:[]});
  const restart=await reloadAndPrepareRevision(page,lineage,'从头重做，继续保留构图和红色文字');expect(restart.images).toEqual([]);expect(restart.draft).toContain('改成暖金色');expect(restart.draft).toContain('文字保持红色');
  const restarted=(await confirm(page,lineage,{parent:second.id,images:[],roles:[],version:5})).items[0];expect(await receipt(lineage,restarted)).toMatchObject({edit_base:null,reference_images:[],user_reference_images:[]});
  await page.screenshot({path:path.join(lineage.root,'style-reference-removed.png'),fullPage:true});
});
