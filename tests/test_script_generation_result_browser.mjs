// Follow one already-created script-only job; never allocate a new model job.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {fileURLToPath, pathToFileURL} from 'node:url';

const project = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const runtime = process.env.SCRIPT_BROWSER_RUNTIME_ROOT || path.resolve(project, '../HY-Motion-1.0');
const origin = process.env.SCRIPT_BROWSER_ORIGIN || 'http://127.0.0.1:5001';
assert.ok(['127.0.0.1', 'localhost', '[::1]'].includes(new URL(origin).hostname));
const job_id = process.argv[2];
assert.match(job_id || '', /^[a-zA-Z0-9_-]{1,80}$/);
const params = JSON.parse(await fs.readFile(path.join(project, 'backend/outputs/.jobs', job_id, 'request.json'), 'utf8'));
assert.equal(params.generation_stage, 'script');
const artifactDir = await fs.mkdtemp(path.join(os.tmpdir(), 'script-result-browser-'));
const {chromium} = await import(pathToFileURL(path.join(runtime, '.tools/avatar-preview/node_modules/playwright/index.mjs')));
const browser = await chromium.launch({
    executablePath:path.join(runtime, '.tools/avatar-preview/browser-manual/chrome-linux/chrome'),
    env:{...process.env,LD_LIBRARY_PATH:path.join(runtime, '.tools/avatar-preview/browser-libs')},
    headless:true,args:['--no-sandbox']
});
const context = await browser.newContext({viewport:{width:1280,height:900},serviceWorkers:'block'});
const page = await context.newPage();
const errors = [];
page.on('pageerror', error => errors.push(error.message));
await page.addInitScript(pending => {
    window.SCRIPT_AGENT_API_BASE_URL = location.origin;
    localStorage.setItem('scriptGenerationJob', JSON.stringify(pending));
}, {job_id,params});
await page.route('**/api/generation_jobs', async route => {
    assert.deepEqual(route.request().postDataJSON(), {job_id,params}, 'Reattach only the exact existing job');
    await route.continue();
});
try {
    await page.goto(origin + '/script/', {waitUntil:'domcontentloaded'});
    await page.waitForFunction(() => !APP_STATE.generationBusy && !localStorage.getItem('scriptGenerationJob'), null, {timeout:360000});
    const state = await (await fetch(`${origin}/api/generation_jobs/${job_id}`)).json();
    assert.equal(state.state, 'completed', state.error);
    await page.waitForFunction(count => APP_STATE.currentScriptData?.length === count, params.act_count);
    assert.equal(await page.locator('#errorPanel').isVisible(), false);
    assert.equal(await page.locator('#downloadScriptJsonBtn').isVisible(), true);
    assert.equal(await page.locator('#downloadCameraScriptBtn').isVisible(), false);
    assert.equal(await page.locator('#downloadPositionPlanBtn').isVisible(), false);
    const response = await fetch(`${origin}/api/download/${state.result.filename}`);
    assert.equal(response.status, 200);
    const script = await response.json();
    assert.equal(script.length, params.act_count);
    assert.ok(script.every(act => act.scene.every(event => event.shot_description?.trim())));
    const actors = await fetch(`${origin}/api/download/${state.result.actors_profile_filename}`);
    assert.equal(actors.status, 200);
    assert.deepEqual(errors, []);
    await page.screenshot({path:path.join(artifactDir,'script-result.png'),fullPage:true});
    console.log(JSON.stringify({checks:{real_script_result_restored:true,script_download:true,
        actors_download:true,no_unrequested_camera_or_positions:true,no_javascript_errors:true,
        no_new_paid_job:true},job_id,title:state.result.title,filename:state.result.filename,
        act_count:script.length,event_count:script.reduce((count,act)=>count+act.scene.length,0),artifact_directory:artifactDir},null,2));
} finally {
    await context.unrouteAll({behavior:'ignoreErrors'});
    await browser.close();
}
