// Run with an existing audited job ID; this test never starts a paid model job.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {fileURLToPath, pathToFileURL} from 'node:url';

const project = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const runtime = process.env.SCRIPT_BROWSER_RUNTIME_ROOT || path.resolve(project, '../HY-Motion-1.0');
const origin = process.env.SCRIPT_BROWSER_ORIGIN || 'http://127.0.0.1:5001';
assert.ok(['127.0.0.1', 'localhost', '[::1]'].includes(new URL(origin).hostname), 'Use a loopback test server');
const jobId = process.argv[2];
assert.match(jobId || '', /^[a-zA-Z0-9_-]{1,80}$/);
const state = await (await fetch(`${origin}/api/generation_jobs/${jobId}`)).json();
assert.equal(state.state, 'completed', 'Pass a previously completed real character job');
assert.equal(state.result?.generation_stage, 'characters');
const params = JSON.parse(await fs.readFile(path.join(project, 'backend/outputs/.jobs', jobId, 'request.json'), 'utf8'));
assert.equal(params.generation_stage, 'characters');
const artifactDir = await fs.mkdtemp(path.join(os.tmpdir(), 'script-cast-browser-'));
const {chromium} = await import(pathToFileURL(path.join(runtime, '.tools/avatar-preview/node_modules/playwright/index.mjs')));
const browser = await chromium.launch({
    executablePath:path.join(runtime, '.tools/avatar-preview/browser-manual/chrome-linux/chrome'),
    env:{...process.env, LD_LIBRARY_PATH:path.join(runtime, '.tools/avatar-preview/browser-libs')},
    headless:true, args:['--no-sandbox']
});
const context = await browser.newContext({viewport:{width:1280,height:900},serviceWorkers:'block'});
const page = await context.newPage();
const errors = [];
page.on('pageerror', error => errors.push(error.message));
page.on('dialog', dialog => dialog.dismiss());
await page.addInitScript(() => { window.SCRIPT_AGENT_API_BASE_URL = location.origin; });
try {
    await page.goto(origin + '/script/', {waitUntil:'domcontentloaded'});
    await page.waitForFunction(() => APP_STATE.scenes.length && APP_STATE.historySessions.length);
    await page.evaluate(pending => localStorage.setItem('scriptGenerationJob', JSON.stringify(pending)), {job_id:jobId, params});
    const posts = [];
    let firstLost;
    const lost = new Promise(resolve => {firstLost = resolve;});
    await page.route('**/api/generation_jobs', async route => {
        const request = route.request();
        if (request.method() !== 'POST') return route.continue();
        const body = request.postDataJSON();
        assert.equal(body.job_id, jobId, 'Only reattach the existing job');
        posts.push(body);
        if (posts.length === 1) {
            const accepted = await route.fetch();
            assert.equal(accepted.status(), 202);
            await route.abort('connectionclosed');
            firstLost();
        } else {
            await route.continue();
        }
    });
    await page.reload({waitUntil:'domcontentloaded'});
    await lost;
    assert.equal(await page.locator('#logPanel').isVisible(), true);
    assert.equal(await page.locator('#generateBtn').isDisabled(), true);
    await page.reload({waitUntil:'domcontentloaded'});
    await page.waitForFunction(() => !APP_STATE.generationBusy && !localStorage.getItem('scriptGenerationJob'));
    assert.equal(posts.length, 2, 'One lost response and one same-ID recovery');
    assert.deepEqual(posts[0], posts[1]);
    assert.equal(await page.locator('#castPreviewList .cast-card').count(), params.character_count);
    assert.equal(await page.locator('#characterCount').inputValue(), String(params.character_count));
    assert.equal(await page.locator('#creativeIdea').inputValue(), params.creative_idea);
    assert.equal(await page.locator('#generateBtn').isEnabled(), true);
    assert.equal(await page.locator('#downloadCastBtn').isVisible(), true);
    assert.equal(await page.evaluate(() => APP_STATE.currentScriptData), null, 'Do not load cast data as screenplay');
    const download = await (await fetch(`${origin}/api/download/${state.result.filename}`)).json();
    assert.deepEqual(download, state.result.data);
    await page.screenshot({path:path.join(artifactDir, 'cast-restored.png'), fullPage:true});
    await page.unroute('**/api/generation_jobs');

    // Exercise the actual Generate Characters button using an audited fixture.
    // Fulfil locally; no new job or model request reaches the server.
    let buttonSubmission;
    await page.route('**/api/generation_jobs', async route => {
        buttonSubmission = route.request().postDataJSON();
        assert.equal(buttonSubmission.params.generation_stage, 'characters');
        await route.fulfill({status:202,contentType:'application/json',body:JSON.stringify({
            ...state,job_id:buttonSubmission.job_id,events:[state.result],has_more:false
        })});
    });
    await page.locator('#castGenerateBtn').click();
    await page.waitForFunction(() => !APP_STATE.generationBusy && !localStorage.getItem('scriptGenerationJob'));
    assert.equal(buttonSubmission.params.character_count, params.character_count);
    assert.equal(await page.locator('#castPreviewList .cast-card').count(), params.character_count);
    assert.equal(await page.locator('#castGenerateBtn').isEnabled(), true);
    await page.unroute('**/api/generation_jobs');
    const source = await page.evaluate(() => APP_STATE.historySessions.find(item => item.status === 'success' && item.files?.position_bundle));
    assert.ok(source?.files?.script, 'A real audited position record is required for the stage regression');
    const stagePosts = [];
    await page.route('**/api/generation_jobs', async route => {
        const body = route.request().postDataJSON();
        stagePosts.push(body.params);
        const result = {type:'success',generation_stage:body.params.generation_stage,
            filename:source.files.script,session_id:source.session_id,title:'页面回归验收',
            position_mode:'native-v2',position_files:{position_bundle:source.files.position_bundle},
            position_plan_filename:source.files.position_plan,position_detail_filename:source.files.position_detail};
        await route.fulfill({status:202,contentType:'application/json',body:JSON.stringify({
            job_id:body.job_id,state:'completed',events:[result],result,cursor:1,has_more:false
        })});
    });
    await page.evaluate(source => useHistoryForStage(source.session_id, 'positions'), source);
    assert.equal(await page.locator('#castGenerateBtn').isVisible(), false);
    assert.equal(await page.locator('#directGenerateBtn').isEnabled(), true);
    await page.locator('#directGenerateBtn').click();
    await page.waitForFunction(() => !APP_STATE.generationBusy && !localStorage.getItem('scriptGenerationJob'));
    assert.equal(stagePosts.at(-1).generation_stage, 'positions');
    assert.equal(stagePosts.at(-1).source_session_id, null);
    await page.evaluate(source => useHistoryForStage(source.session_id, 'camera'), source);
    await page.locator('#directGenerateBtn').click();
    await page.waitForFunction(() => !APP_STATE.generationBusy && !localStorage.getItem('scriptGenerationJob'));
    assert.equal(stagePosts.at(-1).generation_stage, 'camera');
    assert.equal(stagePosts.at(-1).source_session_id, source.session_id);
    await page.selectOption('#generationStage', 'script');
    assert.equal(await page.locator('#generateBtn').isVisible(), true);
    await page.selectOption('#generationStage', 'full');
    assert.equal(await page.locator('#directorWordBtn').isVisible(), true);
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({checks:{real_result_restored:true,same_id_after_lost_response_and_refresh:true,
        restored_form:true,cast_button_uses_durable_stage:true,download_matches:true,
        independent_script_positions_camera_modes:true,no_javascript_errors:true,no_new_paid_job:true},artifact_directory:artifactDir},null,2));
} finally {
    await context.unrouteAll({behavior:'ignoreErrors'});
    await browser.close();
}
