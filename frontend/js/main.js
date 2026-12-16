// 主程序逻辑
document.addEventListener('DOMContentLoaded', init);

async function init() {
    await Promise.all([loadScenes(), loadCharacters(), loadActions(), loadShotTypes()]);
    setupEventListeners();
    LocalProjects.init();
    loadHistory();
    const pending = localStorage.getItem('scriptGenerationJob');
    if (pending) {
        APP_STATE.generationBusy = true;
        checkFormComplete();
        document.getElementById('logPanel').style.display = 'block';
        UI.addLog('info', '正在恢复上次生成任务的进度…');
        try {
            const saved = JSON.parse(pending);
            if (saved.params?.generation_stage === 'characters') restoreCharacterForm(saved.params);
            await API.followGeneration(saved, handleStreamData);
        }
        catch (error) { UI.showGenerationError(error.message); }
        finally { APP_STATE.generationBusy = false; checkFormComplete(); }
    }
}

function restoreCharacterForm(params) {
    const pool = params.scene_pool?.length ? params.scene_pool : [params.scene_id];
    APP_STATE.scenePool = pool.filter(id => APP_STATE.scenes.some(scene => scene.id === id));
    APP_STATE.selectedScene = APP_STATE.scenePool[0] || null;
    UI.renderScenes(APP_STATE.scenes);
    UI.showSceneInfo(APP_STATE.scenes.filter(scene => APP_STATE.scenePool.includes(scene.id)));
    if (APP_STATE.scenePool.length) UI.enableStep('step2');
    document.getElementById('creativeIdea').value = params.creative_idea || '';
    updateCount(params.character_count || 2);
    APP_STATE.castSlots = (params.partial_characters || []).map(character => ({
        mode:'custom', customName:character.name, customPersonality:character.description || ''
    }));
    document.getElementById('enableCharacterModule').checked = true;
    document.getElementById('generationStage').value = 'full';
    updateGenerationStage();
    UI.renderActSceneMap(APP_STATE.scenePool, APP_STATE.actCount);
}

const GENERATION_STAGE_LABELS = {full:'完整生成',script:'只生成剧本',positions:'生成点位',camera:'生成镜头'};

function updateGenerationStage() {
    const stage = document.getElementById('generationStage').value;
    APP_STATE.generationStage = stage;
    const downstream = ['positions','camera'].includes(stage);
    const hints = {
        full:'开拍后生成主剧本、空间解、镜头脚本和演员档案四份 JSON。',
        script:'生成剧本 JSON 与角色档案；之后可使用该剧本单独生成点位或镜头。',
        positions:'粘贴或导入已有剧本，生成站位、坐标和注视 JSON，不运行镜头规划。JSON 按原幕数处理。',
        camera:'输入已有剧本生成镜头 JSON；有点位记录时可直接复用，没有则先补齐所需点位。'
    };
    document.getElementById('generationStageHint').textContent = hints[stage];
    document.getElementById('cameraSourceSection').hidden = stage !== 'camera';
    document.getElementById('step2').hidden = downstream;
    document.querySelector('#castGenerateBtn').parentElement.hidden = downstream;
    document.getElementById('castPreviewPanel').hidden = downstream;
    document.getElementById('generateBtn').hidden = downstream;
    document.querySelector('#generateBtn .btn-text').textContent = stage === 'full' ? '开拍！' : GENERATION_STAGE_LABELS[stage];
    document.getElementById('directorWordBtn').hidden = stage !== 'full';
    document.querySelector('#step3 .step-title').textContent = downstream ? '输入已有剧本' : '创作灵感 / 已有剧本';
    document.querySelector('#directGenerateBtn .btn-text').textContent = downstream ? GENERATION_STAGE_LABELS[stage] : '直接生成';
    document.querySelector('#directGenerateBtn .btn-subtitle').textContent = downstream ? '使用输入剧本，生成所需 JSON' : '结构化已有剧本';
    UI.enableStep('step3');
    checkFormComplete();
}

function refreshStageSources() {
    const select = document.getElementById('cameraSourceSession');
    const previous = select.value;
    select.replaceChildren(new Option('从输入剧本开始，先补齐所需点位',''));
    for (const record of APP_STATE.historySessions || []) {
        if (record.status === 'success' && record.position_reusable) {
            select.add(new Option(`${record.label || '未命名'} · ${record.created_at || record.session_id}`,record.session_id));
        }
    }
    if ([...select.options].some(option => option.value === previous)) select.value = previous;
}

async function useHistoryForStage(sessionId, stage) {
    if (APP_STATE.generationBusy) return;
    try {
        let record = (APP_STATE.historySessions || []).find(item => item.session_id === sessionId);
        if (!record) {
            await loadHistory();
            record = (APP_STATE.historySessions || []).find(item => item.session_id === sessionId);
        }
        if (!record?.files?.script) throw Error('请先生成或打开剧本。');
        const result = await API.getSessionScript(record.session_id, true);
        if (!result.success) throw Error(result.error || '剧本加载失败');
        document.getElementById('generationStage').value = stage;
        document.getElementById('creativeIdea').value = JSON.stringify(result.data,null,2);
        document.getElementById('cameraSourceSession').value = stage === 'camera' && record.position_reusable ? sessionId : '';
        const ids = String(record.scene_id || '').split(',');
        APP_STATE.scenePool = ids.filter(id => APP_STATE.scenes.some(scene => scene.id === id));
        APP_STATE.selectedScene = APP_STATE.scenePool[0] || null;
        APP_STATE.actScenes = result.data.map(act => act['scene information']?.where || APP_STATE.selectedScene);
        updateActCount(result.data.length);
        UI.renderScenes(APP_STATE.scenes);
        updateGenerationStage();
        if (APP_STATE.historyPanelOpen) toggleHistoryPanel();
        document.getElementById('generationStage').scrollIntoView({behavior:'smooth'});
    } catch (error) { UI.showError(error.message); }
}

async function loadActions() {
    try {
        const result = await API.getActions();
        if (result.success) APP_STATE.availableActions = result.data;
    } catch (e) {
        console.error('加载动作库失败:', e);
    }
}

async function loadShotTypes() {
    try {
        const result = await API.getShotTypes();
        if (result.success) {
            APP_STATE.shotTypes  = result.shot_types;
            APP_STATE.shotBlends = result.shot_blends;
        }
    } catch (e) {
        console.error('加载拍摄手法失败:', e);
    }
}

// 加载场景列表
async function loadScenes() {
    try {
        const result = await API.getScenes();
        if (result.success) {
            APP_STATE.scenes = result.data;
            UI.renderScenes(result.data);
        }
    } catch (error) {
        console.error('加载场景失败:', error);
        const list = document.getElementById('scenePoolList');
        if (list) {
            list.innerHTML = '<div class="scene-pool-error">场景池加载失败，请确认后端服务已启动。</div>';
        }
        UI.showError('加载场景失败: ' + error.message);
    }
}

// 加载角色库
async function loadCharacters() {
    try {
        const result = await API.getCharacters();
        if (result.success) {
            APP_STATE.characters = result.data;
        }
    } catch (error) {
        console.error('加载角色库失败:', error);
    }
}


// 检查表单完整性
function checkFormComplete() {
    const castGenBtn = document.getElementById('castGenerateBtn');
    const hasScene = APP_STATE.scenePool.length > 0;
    const hasIdea = !!document.getElementById('creativeIdea').value.trim();
    APP_STATE.enableCharacterModule = document.getElementById('enableCharacterModule').checked;
    if (APP_STATE.generationBusy || localStorage.getItem('scriptGenerationJob')) {
        for (const id of ['generateBtn','directGenerateBtn','directorWordBtn','castGenerateBtn','generationStage','cameraSourceSession','useCurrentScriptBtn']) document.getElementById(id).disabled = true;
        return;
    }
    for (const id of ['generationStage','cameraSourceSession','useCurrentScriptBtn']) document.getElementById(id).disabled = false;
    const stage = APP_STATE.generationStage;
    if (['positions','camera'].includes(stage)) {
        const reuse = stage === 'camera' && !!document.getElementById('cameraSourceSession').value;
        document.getElementById('directGenerateBtn').disabled = !((hasScene && hasIdea) || reuse);
        UI.enableStep('step3');
        return;
    }
    if (hasScene) {
        UI.enableStep('step3');
        castGenBtn.disabled = !APP_STATE.enableCharacterModule;
    } else {
        castGenBtn.disabled = true;
        UI.disableGenerateBtn();
        UI.disableDirectGenerateBtn();
    }
    if (hasScene && hasIdea) {
        UI.enableDirectGenerateBtn();
        UI.enableDirectorWordBtn();
    } else {
        UI.disableDirectGenerateBtn();
        UI.disableDirectorWordBtn();
    }
    // 人物模块关闭时无需先生成角色档案；开启时沿用原有前置条件。
    if (hasScene && (!APP_STATE.enableCharacterModule || APP_STATE.generatedCharacters)) {
        UI.enableGenerateBtn();
    } else {
        UI.disableGenerateBtn();
    }
}

function getScriptStyleLabel(styleId = APP_STATE.scriptStyleId) {
    const labels = {
        douyin_short: '抖音短视频',
        vertical_drama: '竖屏短剧',
        film: '电影',
        standup: '脱口秀'
    };
    return labels[styleId] || '未选择';
}

function selectScriptStyle(styleId) {
    APP_STATE.scriptStyleId = APP_STATE.scriptStyleId === styleId ? '' : (styleId || '');
    document.querySelectorAll('.script-style-option').forEach(btn => {
        btn.classList.toggle('selected', btn.dataset.styleId === APP_STATE.scriptStyleId);
    });
}

function getScriptToneLabel(toneId = APP_STATE.scriptToneId) {
    const labels = {
        warm: '温情',
        melancholy: '伤感',
        comedy: '喜剧'
    };
    return labels[toneId] || '未选择';
}

function selectScriptTone(toneId) {
    APP_STATE.scriptToneId = APP_STATE.scriptToneId === toneId ? '' : (toneId || '');
    document.querySelectorAll('.script-tone-option').forEach(btn => {
        btn.classList.toggle('selected', btn.dataset.toneId === APP_STATE.scriptToneId);
    });
}

// 生成角色档案
async function generateCast() {
    if (APP_STATE.generationBusy) return;
    const castGenBtn = document.getElementById('castGenerateBtn');
    APP_STATE.generationBusy = true;
    checkFormComplete();
    castGenBtn.querySelector('.btn-text').textContent = '正在生成角色…';
    UI.hideResults();
    UI.clearLog();
    document.getElementById('logPanel').style.display = 'block';
    UI.addLog('info','角色生成任务已启动，完成的批次会保存在服务器，刷新后可恢复进度。');

    // 收集部分指定角色（作为 AI 创作提示）
    const partialChars = (APP_STATE.castSlots || [])
        .filter(s => (s.customName || s.selectedName || '').trim())
        .map(s => ({
            name: (s.customName || s.selectedName || '').trim(),
            description: (s.customPersonality || s.customBackground || '').trim()
        }));

    try {
        const result = await API.generateCharacters({
            scene_id: APP_STATE.selectedScene,
            scene_pool: APP_STATE.scenePool,
            character_count: APP_STATE.requiredCharacterCount || 2,
            creative_idea: document.getElementById('creativeIdea').value.trim(),
            partial_characters: partialChars
        }, handleStreamData);

        if (result.success) {
            APP_STATE.generatedCharacters = result.data;
            APP_STATE.currentCharactersFilename = result.filename;
            UI.renderCastPreview(result.data);
            UI.enableGenerateBtn();
        }
    } catch (e) {
        UI.showGenerationError(e.message);
    } finally {
        castGenBtn.querySelector('.btn-text').textContent = '生成角色';
        APP_STATE.generationBusy = false;
        checkFormComplete();
    }
}


// 生成剧本
async function generateScript(directMode = false) {
    if (APP_STATE.generationBusy) return;
    const stage = APP_STATE.generationStage;
    const downstream = ['positions','camera'].includes(stage);
    if (downstream) directMode = true;
    const enableCharacterModule = !directMode && APP_STATE.enableCharacterModule;
    const selectedCharacters = (directMode || enableCharacterModule)
        ? (APP_STATE.generatedCharacters || [])
        : [];

    if (directMode && !document.getElementById('creativeIdea').value.trim() && !(stage === 'camera' && document.getElementById('cameraSourceSession').value)) {
        alert('请先在创作灵感输入框中粘贴你的完整剧本（JSON、Markdown 分镜表或纯文本）。');
        return;
    }

    APP_STATE.generationBusy = true;
    checkFormComplete();

    UI.hideResults();
    UI.clearLog();
    document.getElementById('logPanel').style.display = 'block';

    // 开始日志
    UI.addLog('info', `${GENERATION_STAGE_LABELS[stage]}：${directMode ? '使用已有剧本' : '开始创作'}…`);
    if (selectedCharacters.length > 0) {
        UI.addLog('info', `角色: ${selectedCharacters.map(c => c.name).join(', ')}`);
    }
    if (!directMode) UI.addLog('info', enableCharacterModule
        ? '人物与台词模块：已启用'
        : '人物与台词模块：未启用（8 Agent 核心流程）');
    const poolNames = (APP_STATE.scenePool || [])
        .map(id => APP_STATE.scenes.find(s => s.id === id)?.name || id)
        .join(' / ');
    UI.addLog('info', `场景: ${poolNames || APP_STATE.selectedScene}`);
    UI.addLog('info', APP_STATE.scriptStyleId
        ? `剧本风格: ${getScriptStyleLabel()}（按钮锁定）`
        : '剧本风格: 未选择（Agent 将从 idea 自动识别）'
    );
    if (APP_STATE.scriptToneId) {
        UI.addLog('info', `剧情倾向: ${getScriptToneLabel()}（按钮锁定）`);
    }

    try {
        UI.addLog('info', '📡 正在连接 AI 服务...');

        await API.generateScript({
            custom_characters: selectedCharacters,
            scene_id: APP_STATE.selectedScene,
            scene_pool: APP_STATE.scenePool,
            act_scenes: APP_STATE.actScenes,
            creative_idea: document.getElementById('creativeIdea').value.trim(),
            script_style_id: APP_STATE.scriptStyleId || 'auto',
            script_tone_id: APP_STATE.scriptToneId || '',
            dialogue_language: document.getElementById('dialogueLanguage').value,
            shot_style_reference: document.getElementById('shotStyleReference').value.trim(),
            required_character_count: APP_STATE.requiredCharacterCount,
            act_count: APP_STATE.actCount,
            enable_character_module: enableCharacterModule,
            direct_mode: directMode,
            generation_stage: stage,
            source_session_id: stage === 'camera' ? document.getElementById('cameraSourceSession').value || null : null
        }, handleStreamData);

    } catch (error) {
        UI.showGenerationError(error.message);
    } finally {
        APP_STATE.generationBusy = false;
        checkFormComplete();
    }
}

// 只调用导演 Agent 生成 Word 分镜
async function generateDirectorWord() {
    const btn = document.getElementById('directorWordBtn');
    const idea = document.getElementById('creativeIdea').value.trim();

    if (!APP_STATE.selectedScene || APP_STATE.scenePool.length === 0) {
        alert('请先选择至少一个场景。');
        return;
    }
    if (!idea) {
        alert('请先输入剧本构想，或导入一个文本类构想文档。');
        return;
    }

    btn.disabled = true;
    UI.hideResults();
    UI.clearLog();
    document.getElementById('logPanel').style.display = 'block';
    UI.addLog('info', '📄 导演 Word 模式：只调用 DirectorAgent 生成可读分镜...');
    UI.addLog('info', APP_STATE.scriptStyleId
        ? `剧本风格: ${getScriptStyleLabel()}（按钮锁定）`
        : '剧本风格: 未选择（Agent 将从 idea 自动识别）'
    );
    if (APP_STATE.scriptToneId) {
        UI.addLog('info', `剧情倾向: ${getScriptToneLabel()}（按钮锁定）`);
    }

    let succeeded = false;
    try {
        await API.generateDirectorWord({
            custom_characters: APP_STATE.generatedCharacters || [],
            scene_id: APP_STATE.selectedScene,
            scene_pool: APP_STATE.scenePool,
            act_scenes: APP_STATE.actScenes,
            creative_idea: idea,
            script_style_id: APP_STATE.scriptStyleId || 'auto',
            script_tone_id: APP_STATE.scriptToneId || '',
            required_character_count: APP_STATE.requiredCharacterCount,
            act_count: APP_STATE.actCount
        }, (data) => {
            if (data.type === 'success') succeeded = true;
            handleStreamData(data);
            if (data.type === 'success' && data.word_filename) {
                UI.addLog('success', `📄 Word 分镜: ${data.word_filename}`);
            }
        });
    } catch (error) {
        UI.showGenerationError(error.message);
    } finally {
        if (!succeeded) btn.disabled = false;
    }
}

// 处理流式数据
function handleStreamData(data) {
    if (data.type === 'log') {
        if (data.level === 'output') {
            UI.addOutputBlock(data);
            return;
        }
        UI.addLog(data.level || 'info', data.message, { stage: data.stage, phase: data.phase });
    } else if (data.type === 'thinking') {
        UI.addLog('thinking', '💭 ' + data.message);
    } else if (data.type === 'thinking_chunk') {
        UI.appendThinkingChunk(data.text);
    } else if (data.type === 'thinking_done') {
        UI.endThinkingStream();
        UI.addLog('thinking', '✅ 思考完成，开始生成剧本...');
    } else if (data.type === 'partial_result') {
        const act = data.act || '?';
        const batch = data.batch || '?';
        const batchTotal = data.batch_total || '?';
        UI.addLog(
            'success',
            `✅ 第 ${act} 幕，第 ${batch}/${batchTotal} 批完成，已处理 ${data.completed_shots || 0}/${data.total_shots || 0} 镜。`,
            { stage: 'director_word', phase: 'partial_result' }
        );
        UI.addOutputBlock({
            format: 'script',
            agent: `第 ${act} 幕 · 第 ${batch}/${batchTotal} 批预览`,
            data: data.latest_scenes || data.scenes || [],
        });
    } else if (data.type === 'success') {
        if (data.generation_stage === 'characters') {
            APP_STATE.generatedCharacters = data.data;
            APP_STATE.currentCharactersFilename = data.filename;
            UI.renderCastPreview(data.data);
            document.getElementById('downloadCastBtn').style.display = '';
            UI.addLog('success',`角色档案已生成并校验：${data.data.length} 位角色。`);
            loadHistory();
            return;
        }
        if (data.delivery) {
            showStandardResult(data);
            UI.addLog('success', '✅ 开拍完成，四份 JSON 已生成。');
            for (const warning of data.warnings || []) {
                UI.addLog('warning', warning.message || warning.code);
            }
            loadHistory();
            return;
        }
        if (data.standard_bundle_filename) {
            loadHistory().then(() => {
                const record = (APP_STATE.historySessions || []).find(item => item.session_id === data.session_id);
                if (record?.delivery) showStandardResult({ ...data, delivery: record.delivery });
                else UI.showGenerationError('未找到这次任务的四文件交付包。');
            });
            return;
        }
        const needsReview = (data.warnings || []).some(warning => warning.code === 'AUTHORED_DISTANCE_MISMATCH');
        const stageLabel = GENERATION_STAGE_LABELS[data.generation_stage || 'full'];
        UI.addLog(needsReview ? 'warning' : 'success', needsReview ? '剧本与走位已生成，但距离要求有偏差，请查看检查报告。' : `✅ ${stageLabel}完成！`);
        UI.addLog('success', `📁 剧本文件: ${data.filename}`);
        if (data.mode === 'director_word') {
            APP_STATE.currentSessionId = data.session_id || null;
            APP_STATE.currentScriptTitle = data.title || null;
            if (data.title) UI.addLog('success', `🎬 片名：《${data.title}》`);
            UI.showSuccess({ filename: data.filename, title: data.title });
            UI.showVersionLabelSection(false);
            loadScriptEditor(data.filename);
            loadHistory();
            const btn = document.getElementById('directorWordBtn');
            if (btn) btn.disabled = false;
            return;
        }
        if (data.actors_profile_filename) {
            UI.addLog('success', `👥 演员档案: ${data.actors_profile_filename}`);
        }
        if (data.position_plan_filename) {
            UI.addLog('success', `📍 位置规划: ${data.position_plan_filename}`);
        }
        if (data.position_detail_filename) {
            UI.addLog('success', `📋 位置详情: ${data.position_detail_filename}`);
        }

        APP_STATE.currentSessionId = data.session_id || null;
        APP_STATE.currentScriptTitle = data.title || null;
        if (data.title) UI.addLog('success', `🎬 片名：《${data.title}》`);
        if (data.camera_script_filename) {
            UI.addLog('success', `🎥 镜头脚本: ${data.camera_script_filename}`);
        }
        UI.showSuccess(data);
        document.querySelector('#resultPanel .result-title').textContent = data.position_mode === 'ground-preview'
            ? `${stageLabel}完成，点位待验收` : `${stageLabel}完成！`;
        UI.showPositionDelivery(data.position_files || {}, data.position_mode, data.warnings || []);
        for (const warning of data.warnings || []) {
            UI.addLog('warning', warning.code === 'unity_pending'
                ? '走位文件已生成，真实场景的碰撞、路径和动画执行仍需在 Unity 中验收。'
                : warning.message || String(warning));
        }
        UI.showVersionLabelSection(true);
        loadScriptEditor(data.filename);
        loadHistory();
    } else if (data.type === 'error') {
        UI.showGenerationError(data.message, data.details);
        loadHistory();
    }
}

function showStandardResult(data) {
    APP_STATE.currentSessionId = data.session_id;
    APP_STATE.currentScriptTitle = data.title || null;
    UI.showSuccess(data);
    document.querySelector('#resultPanel .result-title').textContent = data.delivery.preview ? '开拍完成，点位待验收' : '开拍完成！';
    UI.showPositionDelivery({}, null);
    UI.showVersionLabelSection(true);
    loadScriptEditor(null, data.session_id);
}

function openHistoryDelivery(sessionId) {
    const record = (APP_STATE.historySessions || []).find(item => item.session_id === sessionId);
    if (!record?.delivery) return;
    if (APP_STATE.historyPanelOpen) toggleHistoryPanel();
    showStandardResult({ session_id: sessionId, title: record.label, delivery: record.delivery });
    document.getElementById('resultPanel').scrollIntoView({ behavior: 'smooth' });
}

// 设置事件监听
function setupEventListeners() {
    document.getElementById('generationStage').addEventListener('change', updateGenerationStage);
    document.getElementById('cameraSourceSession').addEventListener('change', async event => {
        if (event.target.value) await useHistoryForStage(event.target.value, 'camera');
        checkFormComplete();
    });
    document.getElementById('useCurrentScriptBtn').addEventListener('click', () => {
        if (APP_STATE.currentDelivery && APP_STATE.currentSessionId) {
            return useHistoryForStage(APP_STATE.currentSessionId, APP_STATE.generationStage);
        }
        if (!Array.isArray(APP_STATE.currentScriptData) || !APP_STATE.currentScriptData.length) {
            UI.showError('请先打开本地剧本或从生成记录中加载剧本。'); return;
        }
        document.getElementById('creativeIdea').value = JSON.stringify(APP_STATE.currentScriptData,null,2);
        document.getElementById('cameraSourceSession').value = '';
        const ids = [...new Set(APP_STATE.currentScriptData.map(act => act['scene information']?.where))]
            .filter(id => APP_STATE.scenes.some(scene => scene.id === id));
        if (!APP_STATE.scenePool.length && ids.length) {
            APP_STATE.scenePool = ids;
            APP_STATE.selectedScene = ids[0];
            UI.renderScenes(APP_STATE.scenes);
        }
        updateActCount(APP_STATE.currentScriptData.length);
        checkFormComplete();
    });
    document.getElementById('downloadScriptJsonBtn').addEventListener('click', () => {
        if (APP_STATE.currentFilename) API.downloadFile(APP_STATE.currentFilename);
    });
    document.getElementById('nextPositionsBtn').addEventListener('click', () => useHistoryForStage(APP_STATE.currentSessionId,'positions'));
    document.getElementById('nextCameraBtn').addEventListener('click', () => useHistoryForStage(APP_STATE.currentSessionId,'camera'));
    document.getElementById('showUnavailableScenes').addEventListener('change', (e) => {
        APP_STATE.showUnavailableScenes = e.target.checked;
        UI.renderScenes(APP_STATE.scenes);
    });

    // 场景池多选（复选框）
    document.getElementById('scenePoolList').addEventListener('change', (e) => {
        const cb = e.target.closest('.scene-pool-checkbox');
        if (!cb) return;

        const checked = Array.from(document.querySelectorAll('.scene-pool-checkbox:checked'))
            .map(el => el.value);
        APP_STATE.scenePool = checked;
        APP_STATE.selectedScene = checked[0] || null;

        if (checked.length > 0) {
            // 展示所有已勾选场景的信息（多场景逐个分块）
            const selectedScenes = checked
                .map(id => APP_STATE.scenes.find(s => s.id === id))
                .filter(Boolean);
            UI.showSceneInfo(selectedScenes);

            UI.enableStep('step2');
            const count = parseInt(document.getElementById('characterCount').value) || 2;
            APP_STATE.requiredCharacterCount = count;
            UI.updateCharacterCount(count);
        } else {
            document.getElementById('sceneInfo').style.display = 'none';
        }

        UI.renderActSceneMap(APP_STATE.scenePool, APP_STATE.actCount);
        checkFormComplete();
    });

    // 每幕 → 场景 分配下拉
    document.getElementById('actSceneList').addEventListener('change', (e) => {
        const sel = e.target.closest('.act-scene-select');
        if (!sel) return;
        const idx = parseInt(sel.dataset.actIndex);
        if (!isNaN(idx)) APP_STATE.actScenes[idx] = sel.value;
    });

    // 角色数量 - 减少
    document.getElementById('decreaseBtn').addEventListener('click', () => {
        const input = document.getElementById('characterCount');
        const value = parseInt(input.value) || 2;
        if (value > 1) {
            updateCount(value - 1);
        }
    });

    // 角色数量 - 增加
    document.getElementById('increaseBtn').addEventListener('click', () => {
        const input = document.getElementById('characterCount');
        const value = parseInt(input.value) || 2;
        if (value < 10) {
            updateCount(value + 1);
        }
    });

    // 角色数量 - 直接输入
    document.getElementById('characterCount').addEventListener('input', (e) => {
        const count = parseInt(e.target.value) || 0;
        updateCount(count);
    });

    // 创作想法输入
    document.getElementById('creativeIdea').addEventListener('input', checkFormComplete);

    document.querySelectorAll('.script-style-option').forEach(btn => {
        btn.addEventListener('click', () => selectScriptStyle(btn.dataset.styleId));
    });
    document.querySelectorAll('.script-tone-option').forEach(btn => {
        btn.addEventListener('click', () => selectScriptTone(btn.dataset.toneId));
    });
    document.getElementById('enableCharacterModule').addEventListener('change', checkFormComplete);

    // 生成角色按钮
    document.getElementById('castGenerateBtn').addEventListener('click', generateCast);

    // 生成按钮
    document.getElementById('generateBtn').addEventListener('click', () => generateScript(false));

    // 直接生成按钮
    document.getElementById('directGenerateBtn').addEventListener('click', () => generateScript(true));

    // 导演 Word 模式按钮
    document.getElementById('directorWordBtn').addEventListener('click', generateDirectorWord);

    // 导入构想文档（文本类文件）
    document.getElementById('ideaFileBtn').addEventListener('click', () => {
        document.getElementById('ideaFileInput').click();
    });
    const ideaInput = document.getElementById('ideaFileInput');
    const ideaDropzone = document.getElementById('ideaFileDropzone');
    const importIdeaFile = (file) => {
        if (!file) return;
        if (!/\.(txt|md|json|csv)$/i.test(file.name)) {
            alert('请选择 txt、md、json 或 csv 文本文件。');
            return;
        }
        const reader = new FileReader();
        reader.onload = () => {
            document.getElementById('creativeIdea').value = String(reader.result || '');
            UI.addLog('info', `📄 已导入构想文档：${file.name}`);
            checkFormComplete();
        };
        reader.onerror = () => alert('读取文档失败，请确认文件是文本格式。');
        reader.readAsText(file, 'utf-8');
    };
    ideaInput.addEventListener('change', (e) => {
        importIdeaFile(e.target.files && e.target.files[0]);
        e.target.value = '';
    });
    ideaDropzone.addEventListener('dragover', (e) => {
        e.preventDefault();
        ideaDropzone.classList.add('drag-over');
    });
    ideaDropzone.addEventListener('dragleave', () => ideaDropzone.classList.remove('drag-over'));
    ideaDropzone.addEventListener('drop', (e) => {
        e.preventDefault();
        ideaDropzone.classList.remove('drag-over');
        importIdeaFile(e.dataTransfer.files && e.dataTransfer.files[0]);
    });

    // 下载按钮 - 角色档案（始终下载当前编辑后的内容）
    document.getElementById('downloadCastBtn').addEventListener('click', () => {
        if (!APP_STATE.generatedCharacters) return;
        const blob = new Blob(
            [JSON.stringify(APP_STATE.generatedCharacters, null, 2)],
            { type: 'application/json' }
        );
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = APP_STATE.currentCharactersFilename || 'characters.json';
        a.click();
        URL.revokeObjectURL(url);
    });

    // 下载按钮 - 位置规划
    document.getElementById('downloadPositionPlanBtn').addEventListener('click', () => {
        if (APP_STATE.currentPositionPlanFilename) {
            API.downloadFile(APP_STATE.currentPositionPlanFilename);
        }
    });

    // 下载按钮 - 位置详情
    document.getElementById('downloadPositionDetailBtn').addEventListener('click', () => {
        if (APP_STATE.currentPositionDetailFilename) {
            API.downloadFile(APP_STATE.currentPositionDetailFilename);
        }
    });

    // 下载按钮 - 镜头脚本
    document.getElementById('downloadCameraScriptBtn').addEventListener('click', () => {
        if (APP_STATE.currentCameraScriptFilename) {
            API.downloadFile(APP_STATE.currentCameraScriptFilename);
        }
    });

    // 清空日志按钮
    document.getElementById('clearLogBtn').addEventListener('click', UI.clearLog);

    // 下载修改后的剧本（从 APP_STATE.currentScriptData 序列化）
    document.getElementById('downloadScriptEditedBtn').addEventListener('click', async () => {
        if (!APP_STATE.currentScriptData) return;
        try {
            const response = await fetch(`${API_CONFIG.BASE_URL}/api/validate_script`, {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ script: APP_STATE.currentScriptData }),
            });
            const result = await response.json();
            if (!response.ok || !result.valid) {
                alert(UI.formatValidationErrors(result.errors) || UI.formatGenerationError(result.error || '剧本校验失败。'));
                return;
            }
            APP_STATE.currentScriptData = result.data;
            if (result.warnings.length) alert(result.warnings.map(w => `${w.code}: ${w.message}`).join('\n'));
        } catch (error) {
            alert(`剧本校验失败：${UI.formatGenerationError(error.message)}`);
            return;
        }
        const blob = new Blob(
            [JSON.stringify(APP_STATE.currentScriptData, null, 2)],
            { type: 'application/json' }
        );
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = APP_STATE.currentScriptFilename || 'script_edited.json';
        a.click();
        URL.revokeObjectURL(url);
    });

    // ── 角色表 JSON 拖放导入 ──
    const dropzone   = document.getElementById('castDropzone');
    const fileInput  = document.getElementById('castFileInput');
    const selectBtn  = document.getElementById('castDropzoneBtn');

    selectBtn.addEventListener('click', () => fileInput.click());
    fileInput.addEventListener('change', () => {
        if (fileInput.files[0]) importCastJSON(fileInput.files[0]);
        fileInput.value = '';
    });

    dropzone.addEventListener('dragover', (e) => {
        e.preventDefault();
        dropzone.classList.add('drag-over');
    });
    dropzone.addEventListener('dragleave', () => dropzone.classList.remove('drag-over'));
    dropzone.addEventListener('drop', (e) => {
        e.preventDefault();
        dropzone.classList.remove('drag-over');
        const file = e.dataTransfer.files[0];
        if (file) importCastJSON(file);
    });

    // 幕数控件
    document.getElementById('decreaseActBtn').addEventListener('click', () => {
        if (APP_STATE.actCount > 1) updateActCount(APP_STATE.actCount - 1);
    });
    document.getElementById('increaseActBtn').addEventListener('click', () => {
        if (APP_STATE.actCount < 10) updateActCount(APP_STATE.actCount + 1);
    });
    document.getElementById('actCountInput').addEventListener('input', (e) => {
        const v = parseInt(e.target.value) || 3;
        updateActCount(Math.max(1, Math.min(10, v)));
    });

    // 下载 Word 版剧本
    document.getElementById('downloadWordBtn').addEventListener('click', () => {
        if (APP_STATE.currentFilename) API.downloadWord(APP_STATE.currentFilename);
    });

    // 打包下载当前会话所有文件
    document.getElementById('downloadSessionZipBtn').addEventListener('click', () => {
        if (APP_STATE.currentSessionId) API.downloadSessionZip(APP_STATE.currentSessionId);
    });

    // 历史面板
    document.getElementById('historyBtn').addEventListener('click', toggleHistoryPanel);
    document.getElementById('historyCloseBtn').addEventListener('click', toggleHistoryPanel);

    // 保存版本名称
    document.getElementById('saveVersionLabelBtn').addEventListener('click', saveVersionLabel);
}

// 导入角色表 JSON 文件
function importCastJSON(file) {
    const feedback = document.getElementById('castImportFeedback');
    if (!file.name.endsWith('.json')) {
        feedback.className = 'cast-import-feedback error';
        feedback.textContent = '请选择 .json 格式文件';
        return;
    }
    const reader = new FileReader();
    reader.onload = (e) => {
        try {
            const data = JSON.parse(e.target.result);
            if (!Array.isArray(data) || data.length === 0) {
                throw new Error('文件内容必须是非空 JSON 数组');
            }
            if (!data.every(c => typeof c === 'object' && c !== null && (c.name || '').trim())) {
                throw new Error('每个角色对象必须包含 name 字段');
            }
            APP_STATE.generatedCharacters = data;
            UI.renderCastPreview(data);
            UI.enableGenerateBtn();
            feedback.className = 'cast-import-feedback success';
            feedback.textContent = `✓ 已导入 ${data.length} 位角色（${file.name}）`;
        } catch (err) {
            feedback.className = 'cast-import-feedback error';
            feedback.textContent = `解析失败：${err.message}`;
        }
    };
    reader.readAsText(file, 'utf-8');
}

// 更新角色数量
function updateCount(count) {
    if (count < 1 || count > 10) return;

    UI.updateCharacterCount(count);
    checkFormComplete();
}

// 更新幕数
function updateActCount(count) {
    APP_STATE.actCount = count;
    document.getElementById('actCountInput').value = count;
    const warning = document.getElementById('actCountWarning');
    if (warning) warning.style.display = count > 5 ? 'inline' : 'none';
    // 幕数变化时重渲「每幕 → 场景」分配
    UI.renderActSceneMap(APP_STATE.scenePool, count);
}

// 加载历史记录
async function loadHistory() {
    try {
        const result = await API.getHistory();
        if (result.success) {
            APP_STATE.historySessions = result.data || [];
            UI.renderHistoryPanel(APP_STATE.historySessions);
            refreshStageSources();
        }
    } catch (e) {
        console.error('加载历史记录失败:', e);
    }
}

// 将某次成功生成时保存的表单快照恢复到当前页面
function refillHistoryForm(sessionId) {
    const session = (APP_STATE.historySessions || []).find(item => item.session_id === sessionId);
    const data = session && session.form_data;
    if (!data) {
        alert('这条旧记录没有保存输入快照，无法完整复填。');
        return;
    }

    document.getElementById('creativeIdea').value = data.creative_idea || '';
    document.getElementById('generationStage').value = data.generation_stage === 'characters' ? 'full' : data.generation_stage || 'full';
    document.getElementById('cameraSourceSession').value = data.source_session_id || '';
    updateGenerationStage();
    document.getElementById('shotStyleReference').value = data.shot_style_reference || '';
    APP_STATE.enableCharacterModule = data.enable_character_module === true || data.generation_stage === 'characters';
    document.getElementById('enableCharacterModule').checked = APP_STATE.enableCharacterModule;

    const language = data.dialogue_language || 'mandarin';
    const languageInput = document.getElementById('dialogueLanguage');
    if (Array.from(languageInput.options).some(option => option.value === language)) {
        languageInput.value = language;
    }

    APP_STATE.scriptStyleId = '';
    selectScriptStyle(data.script_style_id === 'auto' ? '' : data.script_style_id);
    APP_STATE.scriptToneId = '';
    selectScriptTone(data.script_tone_id || '');

    const availableSceneIds = new Set(
        (APP_STATE.scenes || []).filter(scene => scene.regions?.length).map(scene => scene.id)
    );
    const savedPool = Array.isArray(data.scene_pool) && data.scene_pool.length
        ? data.scene_pool
        : String(data.scene_id || session.scene_id || '').split(',');
    APP_STATE.scenePool = savedPool.filter(id => availableSceneIds.has(id));
    APP_STATE.selectedScene = APP_STATE.scenePool[0] || null;
    UI.renderScenes(APP_STATE.scenes);
    UI.showSceneInfo(APP_STATE.scenePool.map(id => APP_STATE.scenes.find(scene => scene.id === id)).filter(Boolean));

    const characterCount = Math.min(10, Math.max(1, Number(data.character_count || data.required_character_count) || 2));
    updateCount(characterCount);
    const characters = Array.isArray(data.custom_characters) ? data.custom_characters : [];
    APP_STATE.generatedCharacters = characters.length ? characters.map(character => ({...character})) : null;
    UI.renderCastPreview(characters);
    document.getElementById('downloadCastBtn').style.display = characters.length ? '' : 'none';

    const actCount = Math.min(10, Math.max(1, Number(data.act_count) || Number(session.act_count) || 3));
    const savedActScenes = Array.isArray(data.act_scenes) ? data.act_scenes : [];
    APP_STATE.actScenes = Array.from({length: actCount}, (_, index) =>
        APP_STATE.scenePool.includes(savedActScenes[index])
            ? savedActScenes[index]
            : (APP_STATE.scenePool.length ? APP_STATE.scenePool[index % APP_STATE.scenePool.length] : null)
    );
    updateActCount(actCount);
    checkFormComplete();

    if (APP_STATE.historyPanelOpen) toggleHistoryPanel();
    document.getElementById('step1').scrollIntoView({ behavior: 'smooth' });
    alert(`已复填“${session.label || '未命名记录'}”的输入和选项。`);
}

// 切换历史面板
function toggleHistoryPanel() {
    const panel = document.getElementById('historyPanel');
    APP_STATE.historyPanelOpen = !APP_STATE.historyPanelOpen;
    panel.classList.toggle('open', APP_STATE.historyPanelOpen);
}

// 保存版本名称
async function saveVersionLabel() {
    if (!APP_STATE.currentSessionId) return;
    const input = document.getElementById('versionLabelInput');
    const label = (input.value || '').trim();
    if (!label) return;
    try {
        await API.updateHistoryLabel(APP_STATE.currentSessionId, label);
        loadHistory();
        input.value = '';
        document.getElementById('versionLabelSection').style.display = 'none';
    } catch (e) {
        console.error('保存版本名称失败:', e);
    }
}

// 加载剧本内容到可读编辑器
async function loadScriptEditor(filename, deliverySessionId = null) {
    const panel = document.getElementById('scriptEditorPanel');
    const viewer = document.getElementById('scriptViewer');

    panel.style.display = 'block';
    viewer.innerHTML = '<p style="padding:20px;color:rgba(224,224,224,0.5)">加载中…</p>';

    try {
        const result = deliverySessionId ? await API.getSessionScript(deliverySessionId) : await API.getScriptContent(filename);
        if (result.success) {
            APP_STATE.currentScriptFilename = deliverySessionId ? 'script.json' : filename;

            // 同时加载 position_plan，构建 Position N → 锚点名 映射
            if (APP_STATE.currentSessionId && !deliverySessionId) {
                try {
                    const pp = await API.getPositionPlan(APP_STATE.currentSessionId);
                    if (pp.success) {
                        APP_STATE.positionPlanMap = buildPositionMap(pp.data);
                    } else {
                        APP_STATE.positionPlanMap = {};
                    }
                } catch (e) {
                    APP_STATE.positionPlanMap = {};
                }
            } else {
                APP_STATE.positionPlanMap = {};
            }

            const native = result.data.some(act => (act.scene || []).some(event => event.blocking_state_id));
            APP_STATE.nativePositionScript = native || !!deliverySessionId;
            panel.querySelector('.script-editor-title').textContent = APP_STATE.nativePositionScript ? '剧本预览' : '✏️ 剧本编辑器';
            if (APP_STATE.nativePositionScript) {
                APP_STATE.currentScriptData = result.data;
                viewer.replaceChildren();
                for (const act of result.data) {
                    for (const event of act.scene || []) {
                        const row = document.createElement('p');
                        const content = typeof event.content === 'string' ? event.content : event.content?.[event.language_track];
                        row.textContent = `${event.speaker || '画面'}：${content || event.shot_description || ''}`;
                        viewer.appendChild(row);
                    }
                }
                if (!deliverySessionId) {
                    const download = document.createElement('button');
                    download.textContent = '下载已验证剧本';
                    download.onclick = () => API.downloadFile(filename);
                    viewer.appendChild(download);
                }
            } else {
                UI.renderScriptViewer(result.data);
            }
            const edited = document.getElementById('downloadScriptEditedBtn');
            edited.disabled = APP_STATE.nativePositionScript;
            edited.style.display = deliverySessionId ? 'none' : '';
        } else {
            viewer.innerHTML = `<p style="padding:20px;color:#f44336">加载失败：${result.error}</p>`;
        }
    } catch (e) {
        viewer.innerHTML = `<p style="padding:20px;color:#f44336">网络错误：${e.message}</p>`;
    }
}

// 从 position_plan 构建 { "Position 1": "中央锚点" } 这样的映射
function buildPositionMap(plan) {
    const map = {};
    // singles: [{position_id, character, region, ...}]
    (plan.singles || []).forEach(s => {
        if (s.position_id && s.region) {
            map[s.position_id] = s.region; // region 即锚点/区域名
        }
    });
    // groups: position_id 嵌在 positions[] 里，region 在 group 顶层；多个角色共享同一 region
    (plan.groups || []).forEach(g => {
        if (!g.region) return;
        (g.positions || []).forEach(p => {
            if (p.position_id) {
                map[p.position_id] = g.region;
            }
        });
    });
    return map;
}

// 从历史记录加载剧本
async function loadHistoryScript(filename) {
    toggleHistoryPanel();
    APP_STATE.currentDelivery = null;
    await loadScriptEditor(filename);
    APP_STATE.currentFilename = filename;
    const panel = document.getElementById('scriptEditorPanel');
    if (panel) panel.scrollIntoView({ behavior: 'smooth' });
}

// 历史记录标签内联编辑保存
async function saveHistoryLabel(el) {
    const sid = el.dataset.sid;
    const label = el.textContent.trim();
    if (!sid) return;
    try {
        await API.updateHistoryLabel(sid, label);
    } catch (e) {
        console.error('保存标签失败:', e);
    }
}
