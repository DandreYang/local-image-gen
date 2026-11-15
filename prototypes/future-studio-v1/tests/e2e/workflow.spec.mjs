import { test, expect } from '@playwright/test';

const kept = {id:'images/contract-kept.png',name:'contract-kept.png',batch_id:'original',url:'/media/images/contract-kept.png',actual_width:64,actual_height:64,aspect_ratio:'1:1',model_requested:'fixture',model_reported:null};
const fresh = {...kept,id:'images/contract-new.png',name:'contract-new.png',url:'/media/images/contract-new.png',batch_id:'retry-batch'};
const json = (route, body) => route.fulfill({contentType:'application/json',body:JSON.stringify(body)});
async function mockLibrary(page) {
  await page.route('**/api/library', route => json(route,{success:true,items:[kept,fresh]}));
  await page.route('**/media/images/contract-*.png', route => route.fulfill({contentType:'image/png',body:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aVRsAAAAASUVORK5CYII=','base64')}));
}
async function prepare(page, prompt='城市海报，两个候选') {
  await page.goto('/');
  await page.getByRole('textbox',{name:'画面描述'}).fill(prompt);
  await page.getByRole('button',{name:'开始生成',exact:true}).click();
  await expect(page.getByRole('dialog')).toBeVisible();
}

test('different drafts and a late AI rewrite remain within their own brief', async ({page}) => {
  let release;
  const gate = new Promise(resolve => {release=resolve;});
  await page.route('**/api/optimize-draft', async route => {await gate;await json(route,{success:true,draft:'STALE REWRITE',calls:null,backend:{provider:'fixture'}});});
  await prepare(page,'城市海报，三种风格');
  const draft=page.getByRole('textbox',{name:'真正发送给模型的画面说明'});
  await draft.fill('第一稿手改');
  await page.getByRole('button',{name:/第 2 稿/}).click();
  await expect(draft).not.toHaveValue('第一稿手改');
  const second=await draft.inputValue();
  const request=page.waitForRequest(r=>r.url().endsWith('/api/optimize-draft'));
  await page.getByRole('button',{name:'用 AI 改写终稿'}).click();await request;
  await page.getByRole('button',{name:'返回修改',exact:true}).click();
  await page.getByRole('button',{name:'开始生成',exact:true}).click();
  await expect(page.getByRole('dialog')).toBeVisible();
  release();
  await expect(page.getByRole('button',{name:'用 AI 改写终稿'})).toBeEnabled();
  await expect(draft).not.toHaveValue('STALE REWRITE');
  await page.getByRole('button',{name:/第 2 稿/}).click();
  await expect(draft).toHaveValue(second);
});

test('partial results survive and unknown interrupted work needs explicit retry consent', async ({page}) => {
  await mockLibrary(page);
  const partial={success:true,batch_id:'partial-batch',status:'partial',done:1,total:2,uncertain:true,retryable:true,jobs:[{id:'1',status:'done'},{id:'2',status:'interrupted',retry_safe:false,error:'调用结果未知'}],results:[{success:true,image:kept.id}]};
  await page.route('**/api/confirm-generate',route=>json(route,partial));
  let retryBody;
  await page.route('**/api/retry-batch',async route=>{retryBody=route.request().postDataJSON();await json(route,{...partial,batch_id:'retry-batch',retry_of:'partial-batch',status:'done',done:2,uncertain:false,jobs:[{id:'1',status:'done'},{id:'2',status:'done'}],results:[{success:true,image:kept.id},{success:true,image:fresh.id}]});});
  await prepare(page);await page.getByRole('button',{name:'确认并生成'}).click();
  await expect(page.locator('.candidate-card')).toHaveCount(1);
  const retry=page.getByRole('button',{name:'仅重试未完成项'});
  await expect(retry).toBeDisabled();
  await page.getByRole('checkbox',{name:/上次调用结果未知/}).check();await retry.click();
  await expect(page.locator('.candidate-card')).toHaveCount(2);
  expect(retryBody.batch_id).toBe('partial-batch');expect(retryBody.allow_uncertain).toBe(true);expect(retryBody.request_id).toMatch(/^retry-/);
});

test('lost confirmation stays recoverable through library navigation and refresh without another generation',async({page})=>{
  await mockLibrary(page);let submitted=0,requestId,offline=true;
  await page.route('**/api/confirm-generate',async route=>{submitted++;requestId=route.request().postDataJSON().request_id;await route.abort('failed');});
  await page.route('**/api/batch?request_id=*',async route=>{if(offline){await route.abort('failed');return;}expect(new URL(route.request().url()).searchParams.get('request_id')).toBe(requestId);await json(route,{success:true,batch_id:'recovered-batch',status:'done',done:1,total:1,jobs:[{id:'1',status:'done'}],results:[{success:true,image:kept.id}]});});
  await prepare(page);await page.getByRole('button',{name:'确认并生成'}).click();
  await expect(page.getByRole('button',{name:'重新连接 / 查询原任务'})).toBeVisible();
  await page.getByRole('button',{name:'素材库',exact:true}).click();
  await page.reload();await page.getByRole('button',{name:'恢复任务连接'}).click();
  offline=false;
  await page.getByRole('button',{name:'重新连接 / 查询原任务'}).click();
  await expect(page.locator('.candidate-card')).toHaveCount(1);
  expect(submitted).toBe(1);
});
