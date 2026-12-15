# ScriptsGenerateAgent — 项目规则

> 维护交接：`docs/HANDOFF.md` 为当前生产分支的安装、启动、使用和故障处理入口。
> 2026-11-04 已按用户要求合并线上交接与 main；保留两种规划链路、摄影模块拆分及可选人物模块。
> 站位私有引擎和素材不发布到本公开仓库；Git 合并不等于线上部署。

> 仅放本项目专属约定。通用规则（语言、协作态度、编码风格、提交格式）见全局 `~/.Codex/AGENTS.md`，此处不重复。

## 项目概述

- **是什么**：多 Agent 驱动的剧本生成系统。用户给定场景/角色/创作灵感/幕数，经多个 LLM Agent 协作（创意会议 → 分场大纲 → 导演起草 → 文学审查 → 摄影指导），产出供下游 Unity 使用的结构化资产：剧本 JSON、镜头脚本、角色档案、站位与坐标。
- **两种模式**：正常生成（AI 从头脑风暴创作）/ 直接生成 `direct_mode`（用户粘剧本，只结构化不创作）。
- **核心流程**：`backend/src/autogen_pipeline.py: run_autogen_pipeline` 编排全程，经 NDJSON 流回传；摄影后处理在 `backend/src/cinematography/`（逐幕三阶段，算出角色坐标），摄影完成后由 `backend/src/performance/` 的动作/表情专项 Agent 按最终画面描述选择资源。
- **Agent 模块边界**：每个 AutoGen Agent 均位于 `backend/src/agents/<agent_name>/`，包内拥有自身提示词和创建入口；`autogen_agents.py` 只保留模型路由、工具/资源注入与 PositionAgent 旧接口兼容，Pipeline 的阶段顺序、重试和最终合同仍归总体框架。
- **可选人物模块**：请求字段 `enable_character_module` 只有显式 JSON `true` 才启用，前端默认关闭。关闭时跳过 CharacterVoiceAgent、CriticAgent、DialogueAgent、RevisionAgent，只运行 8 Agent 核心流程；开启时须先生成或导入人物档案。
- 技术栈：Flask API 后端 + 原生 JS 静态前端（无框架）。
- 后端入口：`backend/app.py`，跑 `uv run python backend/app.py`，服务在 `:5001`；提供 `/api/*`，也可在 `/script/*` 下托管前端静态文件，debug 热重载。
- 前端：`frontend/`（`index.html` + `js/{api,config,main,ui}.js` + `css/style.css`），无构建步骤；本地用静态服务打开，例如在 `frontend/` 下跑 `python3 -m http.server 8080`。
- git：远程 `LiNnnNl/ScriptsGenerateAgent`；实际功能分支与上游关系以 `git status -sb` / `git branch -vv` 为准。

> **完整架构 / 数据流 / 模块职责 / 多场景改造计划见 [`PROJECT_OVERVIEW.md`](./PROJECT_OVERVIEW.md)**（给人看的详细概述）。改了架构后两份文档都要同步更新。

## 验证命令（改完必跑）

- 前端 JS：`node --check frontend/js/<file>.js`
- 后端 Python：`python3 -m py_compile backend/src/<file>.py`
- 配置 JSON：`python3 -m json.tool <file>.json > /dev/null`

## 关键架构事实（动代码前必须记住）

- **摄影包边界**：`backend/src/cinematography/positioning/` 独立拥有点位 Stage2、坐标逻辑及 `rules/`；`backend/src/cinematography/camera/` 独立拥有镜头 Stage1/3 及 `rules/`。`cinematography/__init__.py` 只保留阶段编排、最终校验和发布，旧模块路径只作兼容导入。
- **表演包边界**：`backend/src/performance/action/` 与 `expression/` 分别拥有动作、表情的输入裁剪、提示词、资源校验和安全回填；上层 `performance/__init__.py` 只编排顺序。动作 Agent 只接收动作字段与自然语言剧情/画面描述，表情 Agent 只接收表情字段与相同依据；两者不得修改对白、镜头、站位或事件结构。
- **新版默认链路（2026-11-02）**：`backend/position_agent.json` 启用 native-v2。`src/position_integration.py` 调用独立环境中的 `agent_runner`，当前配置绑定 MinNan 和 LotusTown 两套 ScenePackage。不得回退旧坐标求解或将旧 Position 编号当成新坐标；`script.json`、`blocking_plan.json`、`spatial_solution.json`、`attention_plan.json` 为不可修改的正式四文件。旧版位置合同仍用于上游编辑稿校验，发布前按新版合同再次校验，下载为新版剧本。
- **新版镜头与模型**：镜头 `target_position` 引用本幕 `placement_id`，取事件执行 `before_event` 转换之后的人物状态；身体旋转是 `body_facing_world`，补偿 0。模型配置从数据盘私密文件加载，GLM 5.3 必须启用思考并指定 `reasoning_effort=low`，不得沿用豆包的关闭思考参数。
- **旋转必填**：所有新生成空间解（含兼容和地面预览）的每个点位必须有 `root_rotation_space="body_facing_world"` 和三个有限数值组成的 `rotation`，不得为 `null`。兼容朝向由 `cinematography/positioning/facing.py` 根据最终坐标和规划目标、移动方向确定，缺少依据时沿用该人物已有朝向或默认世界 +Z，并记录 `rotation_source`；模型补偿为 0。原生批准文件不追加改写，缺失或无效字段时拒绝发布。
- **2026-11-04 数值距离升级**：距离升级基线为 `20261103-api-checked-linux-epsilon`。当前部署的 `20261201-lotustown-corridor` 继承该基线，并修正了将“走廊”识别为移动的规则。明确人物间距贯穿原文证据、分状态硬约束、求解与正式交付；约数容差 0.3 米、精确数 0.05 米，统一 1e-6 米浮点比较余量，不自动放宽业务容差。仅无对白移动可按紧邻下一事件的 `before_event` 完成，检查报告显式记录边界映射，其他未授权移动仍拒绝。历史任务继续绑定原快照，不能原地改审批哈希。详见 `docs/position_agent_v2_1.md`。
- **后台生成**：页面使用 `POST/GET /api/generation_jobs`，稳定 job_id 防重复提交；独立进程生成，状态和事件存于 `backend/outputs/.jobs`。刷新/断线后恢复查询，不自动重试状态不明的模型调用。Web 工作进程重启不终止后台任务。详细操作、限制和验收见 `docs/position_agent_v2.md`。
- **角色生成与输入识别（2026-11-12）**：角色按钮使用同一后台任务入口，内部 `generation_stage=characters`，由 `character_generation.py` 每批最多 2 人、每批最多 3 次已完成响应尝试；严格校验完整 JSON、人数、指定姓名和真实模型映射，全通过才发布。结果不明的模型网络请求不自动重提。检查点仅保存在可信任务目录。`主题/情节/氛围` 等创意标签不能作为固定对白；已选完整角色表时，Story IR 冻结前必须检查 speaker/move_characters，不能把集体称呼锁定成新增角色。详见 `docs/generation_reliability.md`。
- **已注册角色模型绑定**：生成角色时，姓名精确匹配 `characters_resource.json` 的已有角色须由程序绑定该角色自己的 `gameobject_name`，不能仅检查模型在库中就接受其他人物或机器人的模型；自由创作姓名保留模型选择。资源、预览图和前端图片名单的更新须同步到实际运行的网站实例并核对接口。
- **独立阶段（2026-11-12）**：`generation_stage=full|script|positions|camera`，由 `src/generation_stages.py` 统一校验和分发。`script` 在原创作/直接结构化后停止，不生成点位/镜头；`positions` / `camera` 使用 `src/asset_stage_pipeline.py`，从已有剧本开始。镜头可用 `source_session_id` 复用历史已校验 native 点位包；原剧本必须一致，变更须重规划。仅有剧本时镜头任务先补齐必要站位。原四文件保持不变，沿用原引用/哈希门禁；位置任务不运行镜头模型。见 `docs/independent_stages.md`。
- **独立剧本描述**：导演精简稿省略 shot_description 时，映射阶段从已冻结 Story IR 的 intent 保留叙事描述；导入精简 JSON 也在清理 intent 前保留原文。移动缺少真实描述仍拒绝，不以 Position 编号冒充。Story IR 与审查后草稿写入后台 checkpoint 事件，供排错留存，不意味着已发布或自动续跑。

- **位置与物体镜头权威数据源**：新版读取配置绑定的原始 ScenePackage（grid/navigation/affordances/camera_targets），读取时构建镜头上下文，不覆盖原始导出。以下旧版说明仅适用于关闭 native-v2 的兼容路径：`backend/resources/cinematography/scene_info/*.json` 的 anchors/scene_markers 为旧锚点源。`scenes_resource.json` 的 `valid_positions`（Position 1~N）是无坐标的编辑稿逻辑槽。
- **坐标全部由程序求解**：新版用导出网格、导航和人物尺寸求解并做视觉审查；旧版兼容 Stage2 使用 `CoordinateSkill`。Position N 本身不带坐标。
- **NavMesh 落地**：兼容链路中的锚点和编队偏移只提供 XZ 选点偏好，人物 XYZ 必须来自同版 ScenePackage 中已验证可站立的 `nav_position`，同时保留真实 `region_id`、`cell_id` 和楼层。场景包从配置绑定路径或 `backend/resources/scene_exports/<scene_id>/` 只读加载；缺失时拒绝坐标生成，不沿用物体锚点 Y。新原生任务交付后检查网格归属和地面高度，异常停止发布，不改写原生审批文件。标准导出保留原生地面模式、朝向约定和 Unity 验证绑定。
- **direct_mode（直接生成）**：用户粘已写好的剧本时，跳过头脑风暴/对白补写，由 `DirectorAgent_Direct` 做"结构化不创作"——对白逐字保留、保留每个镜头、按用户「位置」分配 Position N。实现在 `autogen_pipeline.py` 的 `_build_direct_draft` 与 `autogen_agents.py` 的 `build_director_system_message(..., direct_mode=True)`。
- **无说话人协议**：无 move 且 `speaker=""`；content 保留原文，`duration` 为正数秒默认 5。无台词人物保留动作和人物镜头，环境空镜才使用 `actions=[]` 与场景机位。统一识别见 scene_segments.py。
- **缺支撑的走位预览**：坐姿或跪姿缺少场景支持时，可用同一 ScenePackage 的可站立地面导航点预览，空间解不可执行，原情节与表演描述保留。普通动作的兼容替换发生在正式站位审批前。
- **最终合同**：`backend/src/script_contract.py` 强制字段、动作前 state、资源候选及跨文件引用。规则见 `docs/script_contract.md`。先暂存于 outputs/.pending，通过后才发布；空库名称留空并报 RESOURCE_LIBRARY_EMPTY，禁止假造资源。camera_script 使用 shot_index，多幕位置文件使用 scenes 数组。
- **开拍交付**。完整生成以 `script.json`、`spatial_solution.json`、`camera_script.json` 和 `actors_profile.json` 全部通过校验为完成条件。结果页和历史记录使用同一个四文件 ZIP。旧站位规划与详情只作为摄影中间数据，原生审批件用于后续复用。
- 1 幕 = 输出 JSON 数组的 1 个 scene_obj（`autogen_pipeline.py` 数组长度严格 = act_count）；`scene_pool` + `act_scenes` 支持逐幕场景，缺省时兼容单 `scene_id`。
- **导演精简中间稿**：Director 不输出 `event_index`、全员 `current position`、情绪置信度/理由、语言副本和空 `shot_description`；这些字段由 `_normalize_direct_scene` / `normalize_script` 确定性补齐。最终合同和非导演资源库不再注入 Director prompt。
- **Story IR 与有界生成**：正常模式先冻结带稳定 `event_id` 的精简 Story IR；编号分镜由代码冻结镜头边界和对白原文，再由 StoryIRAgent 识别同镜头内的对白/动作/移动组合；自由创作由 StoryIRAgent 按预分配 ID 分批生成。Director 每次只接收最多 8 个已冻结事件，输出必须与 ID 一一对应，合并后由代码移除临时 ID 并补运行时字段。TitleAgent、MeetingSummaryAgent、StoryIRAgent 和 ShotPlanAgent 使用 `SIMPLE_MODEL`；其余 Agent 使用 `MODEL`。方舟上的结构化 JSON Agent 默认 `thinking.type=disabled`（可用 `STRUCTURED_MODEL_THINKING` 覆盖）；每次调用清空上下文，文学返修最多返回 6 个内容补丁，合同返修只发送错误事件/幕元数据。
- **导演异常恢复**：正文为空但 reasoning channel 整体就是合法 JSON 时，将其作为候选结果继续同一套严格校验；`finish_reason=length` 前缀续写最多 3 次并严格解析拼接，禁止补括号冒充完整结果。两者都不是长剧本正常主流程。

## auto-mode / 改动风险三级约定

本项目统一遵守以下风险分级：

- 🟢 **可放手改（前端展示层）**：`frontend/**` 的 js/css/html。可逆、影响面小。
- 🟡 **改前先说清、git 写要确认（后端核心）**：`backend/**`（pipeline、cinematography 坐标逻辑、`backend/app.py`）；`git add/commit/push`、装依赖、`mv`/`rm` —— 一律先讲清改动再动手，提交/推送等用户确认。
- 🔴 **绝不自动改（不可再生的权威资源）**：`backend/resources/cinematography/**` —— 尤其 `scene_info/*.json`（真实坐标锚点）、`LayoutLib.json`、`CameraLib.json`。这些是离线产出、位置系统的命根子，**任何修改必须显式获得用户同意**。破坏性 git（`push --force`、`reset --hard`、`git clean`）一律禁止；推送 main 须先说明并获得用户明确授权。

## 已知约束 / 陷阱

- 合并兼容边界：动作/表情专项后处理仅用于旧版链路；native 已批准四文件不可追加改写或无效重选，页面须明确提示跳过。GLM 参数必须配置在共享 `llm_json_client.py`，旧 cinematography/client.py 仅为兼容导入。

- 场景是否可进入摄影流程以对应 `scene_info/*.json` 是否存在为准；新增场景必须同时提供并人工确认权威锚点，不要硬编码可用场景数量。
- 直接模式里用户的「位置」是自由文本，可能对不上场景锚点 —— 约定当**偏好提示**喂摄影，摄影只从已有锚点挑、对不上优雅降级，不硬塞。
- 动作资源 `backend/resources/actions_resource.json` 每条只有 `description` + FBX 文件名，**无 gif/mp4/图片预览素材**；动作可视化预览类需求当前素材做不了，属素材生产问题。
