# 最终剧本合同

规则依据：用户提供的飞书正文、`multilingual-script-json.md`、`pixar_emotion_curve_templates.json` 及本次明确选择。冲突优先级为用户选择 > 专项文档 > 飞书总览正文 > 示例 > 代码 > 旧提示词。本文描述最终导出，不把导演或摄影中间字段混入主剧本。实现：`backend/src/script_contract.py`；镜头结构：`backend/src/schema.py`。

## 字段与选择规则

完整示例见 [examples/script_all_fields.json](examples/script_all_fields.json)：以真实直接生成结果为基础补充事件级交互，覆盖全部主剧本字段。互斥事件字段分开放在不同事件，空库占位不是可执行交互资源；未替换为虚构动作或情绪。

顶层是非空数组，每项为一幕，数组长度等于请求 act_count。对象拒绝未知字段；可选意味着省略，不用 null 代替（camera 明确允许 null）。数字不接受布尔、NaN、Infinity。

| 路径 | 必需性 / 类型 | 内容与规则 |
|---|---|---|
| scene information | 必需 / 对象 | who、where、what、emotionLibrary 必需；language_config 可选 |
| └ who | 必需 / 字符串数组 | 本幕角色，不重复；跨幕汇总满足指定角色及总人数 |
| └ where | 必需 / 字符串 | scenes_resource.json 中真实场景 ID，由按幕场景分配写入 |
| └ what | 必需 / 非空字符串 | 本幕剧情概括 |
| └ emotionLibrary | 必需 / 字符串 | 空字符串表示禁用；启用时为 `pixar_cartoon`，名称/样式来自 `pixar_emotions_with_styles.json`，并检查适用角色 |
| └ language_config | 可选 / 对象 | 缺失时按旧版 speaker+content；启用后所有幕必须完全一致 |
| └ tracks[] | language_config 内必需 | 1~8 条；id 匹配 `^[a-z0-9][a-z0-9_-]{0,63}$` 且唯一；default_track 必须引用它 |
| └ tracks[].tts_prompt_suffix | 必需 / 1~80字符 | 仅简短语言/发音要求；禁止换行、URL、密钥、JSON、角色或系统指令 |
| position_metadata | 必需 / 对象 | 以 \`Position N\` 为键；必须覆盖初始位置、所有 current position 与 move.destination 引用 |
| └ 每个点位 | 必需 / 对象 | number 与 N 一致且不重复；name、description 为非空字符串；旧 position_descriptions 会在归一化时升级 |
| initial position[] | 必需 / 数组 | character、position、state；恰好覆盖 who，同一快照不重占 |
| scene | 必需 / 非空数组 | 每项为事件，见下表 |
| event_index | 必需 / 整数 | 每幕从 0 连续递增 |
| current position[] | 必需 / 数组 | character、position，恰好覆盖 who；是事件开始、移动前的全员快照 |
| emotion | 必需 | 情绪字符串或非空数组；数组项为 character、emotion、emotionStyle，角色在场且不重复 |
| confidence / reason | 必需 | 0~1 数字 / 非空字符串；补默认值不意味着模型真实置信度 |
| shot_description | 必需 / 字符串 | 中间稿可空，最终必须有非空画面描述 |
| speaker / content | 条件必需 / 字符串 | 说话人为 who 成员、台词非空；无说话人事件 speaker=""，content 保留原文或“无台词” |
| actions[] | 非移动事件必需 | 可空；每项 character、state、action 必需，motion_detail 可选字符串，then-interact 可选。动作资源待补时，可用空 action 和非空 motion_detail 保存表演说明 |
| move[] | 移动事件必需 | 非空；每项 character、destination，可选 then-interact；不与 actions 同时存在 |
| duration | 无说话人事件必需 | 正数秒，默认 5；旧输入 "3s" 可转换为 3 |
| language_track | 启用 language_config 后的说话事件必需 | 引用当前幕 tracks[].id；未启用语言配置时不得单独出现 |
| content_variants | 启用 language_config 后的说话事件必需 | 必须恰好覆盖全部 tracks.id 且译文非空；content 等于当前轨道译文 |
| then-interact | 可选 | 可在事件、actions[]、move[]；对象或非空对象数组 |

事件类型互斥：普通说话有 speaker/content/actions；纯移动只有 move（无 speaker/content/actions）；边走边说有 move/speaker/content（无 actions）；无说话人事件无 move，有空 speaker、字符串 content 和 duration。有角色表演时保留 actions 和人物镜头，明确的环境空镜使用 actions=[] 和场景机位。

## 固定集合及资源

| 字段 | 允许来源 | 当前情况 / 需要准备 |
|---|---|---|
| initial position[].state、actions[].state | standing / sitting / kneeling / squatting | 已具备；动作 state 表示执行前姿态 |
| actions[].action | actions_resource.json，且符合 compatible_states | 已具备，按用户要求不整理动画资源 |
| position、destination | `^Position [1-9][0-9]*$` | 逻辑槽，不当作坐标；摄影输出须覆盖初始位置和移动目的地 |
| who/character/speaker | 本次剧本角色引用 | 已具备，不能引入未声明角色 |
| actors_profile.gameobject_name | characters_resource.json | 已具备真实模型名称 |
| emotionLibrary / emotion / emotionStyle | `pixar_emotions_with_styles.json` | `pixar_cartoon`：78 个模板、8 个切换样式；旧 `emotion_libraries.json` 仅保留兼容角色范围 |
| then-interact.target/action/参数枚举 | interactions/<scene>.json | 目录已有，仅 .gitkeep；规划格式见下节 |
| camera_script.shot | character / scene / object | 已具备；三类字段按 Unity 合同分别校验 |
| shot_type / motion_preset | CameraLib.json 的景别及其 DefaultMotionPreset | 已有；关闭运镜固定 none，不输出 motion_sequence |
| camera_script.shot_blend / follow | cut / blend / easein；0 / 1 | 已有；摄影中间八种 blend 名称由程序归一化 |
| object 的 target/target_anchor | scene_info/<scene>.json 的 scene_markers.name；center/bounds_center/top/bottom | 已具备；object 不输出 target_position |
| region / neartarget | cinematography/scene_info/<where>.json | 已有场景的真实锚点；缺失场景问题按用户决定暂缓 |
| layout / lookat | LayoutLib.json；center/target 模式或目标引用 | 已有，检查人数范围、所属组/区域引用 |
| language_config.version | 1 | 已具备；轨道 ID 是自定义引用，不是全球固定库 |

动作按数组顺序推进姿态：Sit Down→sitting，Kneel Down→kneeling，Squat Down→squatting，Stand Up→standing；移动前必须 standing。移动结果写入下一事件快照，不覆盖本事件移动前快照。

选择 `pixar_cartoon` 后，情绪名必须使用 JSON 中的完整键，例如 `sad_soft:0.25, crying_strong:0.75`；每个 `emotion` 值最多 3 个情绪，`emotionStyle` 只能从 JSON 中的 8 个样式选择。权重在 [0,1] 且总和为 1。`pixar_emotion`、`sad`、`crying`、`build_to_second` 都不是该实际库的合法值。未启用表情库时 emotion 与 emotionStyle 使用空字符串。

新生成默认启用下列单轨普通话配置；旧剧本或直接输入可以完全省略多语言扩展：

```json
{"version":1,"default_track":"zh_hans_cmn","tracks":[{"id":"zh_hans_cmn","label":"中文-普通话","content_language":"zh-Hans","speech_language":"cmn-Hans-CN","tts_prompt_suffix":"普通话。"}]}
```

## 可交互对象库规划（不创建虚构资源）

每个场景一个文件 `backend/resources/interactions/<scene>.json`。对象 id 必须与 Unity 注册标识一致；动作 name 必须是对象实际支持的能力。参数目前支持 number/integer/boolean/string，可定义 required、min、max、enum。delay 为非负秒，不放进 parameters 再定义。

下面只是结构示例，不能直接作为生产资源；先核实对象和能力再注册：

```json
{"scene":"Auditorium","objects":[{"id":"EXAMPLE_DOOR","actions":[{"name":"open","parameters":{"speed":{"type":"number","required":false,"min":0.1,"max":2}}}]}]}
```

表情 Agent 使用 `backend/resources/pixar_emotions_context.md` 作为语义参考；代码使用 `backend/resources/pixar_emotions_with_styles.json` 审查名称、样式、权重和最多 3 个情绪。旧 `emotion_libraries.json` 仅作兼容回退。

没有需求就不生成交互、多语言、物体镜头。启用多语言后，每句必须一次性具备全部已发布轨道；生成失败不能发布半条轨道。空库时直接输入已有交互会保留结构，但 target/action 清空并警告；其他交互参数只能在真实库就绪后验证能力，不应执行占位交互。

生成端当前没有 TTS 服务能力表和角色声音绑定，因此只能校验剧本文本合同，不能证明某个 `speech_language` 可播。正式启用多语种配音前还需提供：支持的文字/发音代码、默认轨道、每角色每轨道的 voice/provider/model、服务模型能力表、文本/声音/服务回退策略，以及是否记录实际 provider/model/voice。

## 发布门禁与兼容调整

- 主流程在技术验证、补全后及摄影后使用共享合同；导演最多修复三次，重复同类错误中止。修复不得改对白、事件数量或删动作绕过检查。
- 先写 outputs/.pending/<run>，剧本、镜头、演员及全部幕位置文件校验通过后才移动到 outputs，并发 success；失败保留暂存诊断，不发布成功结果。
- Word 剧本导出复用主合同；编辑器下载先请求 `/api/validate_script`，不再直接下载未经校验的编辑结果。
- 最终主剧本剥离 shot/shot_type/Follow/camera 等摄影中间参数；独立 camera_script.scenes[].shot_index 对应幕索引。多幕位置文件为 `{"scenes":[...]}`，单幕保留旧对象形态。
- 文档示例语法错误仅修正 JSON 语法；state 采用原文动作前状态；无说话人按用户选择允许“无台词”，数字时长；运镜按正文单预设，舍弃矛盾的 motion_sequence 示例。
- 校验能证明结构、取值与引用一致性，不能证明动画素材兼容、Unity 场景可达性、配音质量或故事美学。Unity 对接项见 unity_contract_changes.md。

## 开拍四文件导出

「开拍」的完成条件是四份 UTF-8 JSON 通过剧本、资源、镜头和点位引用校验。`backend/src/standard_delivery.py` 先写入暂存目录，再由管线发布到 `backend/outputs/deliveries/<run_id>/files/`。结果页和历史记录的「下载全部」返回这四份文件组成的 ZIP，也可分别下载。已有标准 ZIP 的历史记录沿用该包。空间解对应一个场景，多幕按 `act_001/`、`act_002/` 等目录交付。

- `script.json` 以语言轨道为键保存原对白，`performance` 合并动作和情绪。`move.destination` 和 `route`、`current position` 均引用本幕空间解的点位。镜头与剧本使用同一幕内的 `event_index`。
- `spatial_solution.json` 引用本幕的 `script_id` 和底层计划。原生坐标、旋转、地面模式、楼层、身体朝向空间和 Unity 验证绑定沿用实际求解结果。兼容链路必须使用 ScenePackage 中已验证可站立的 `nav_position` 生成完整 XYZ，并交付真实的区域和网格 ID；未接入导航数据的历史锚点坐标不再转成新空间解。所有新点位（含预览）必须有 `root_rotation_space="body_facing_world"`、三个有限数值组成的 `rotation`，模型补偿为 0，旋转不得为 `null`。兼容朝向按规划目标、移动方向、人物已有朝向的优先级计算，均无依据时默认 `[0,0,0]`，`rotation_source` 记录来源。兼容预览的 `geometry_validated` 和 `executable` 都为 `false`，坐跪动画接触仍待 Unity 验收。含任一待验收场景时整包标记为预览。
- 新版场景包缺少剧本所需的坐姿或跪姿支撑时，可从同一场景导出的可站立地面网格安排预览点。此时剧本保留原表演，地面点位的几何与执行标记均为 `false`，检查报告记录缺少的支撑。预览不会被历史记录当作已审批点位复用。
- `camera_script.json` 的每个事件用 `shot_sequence` 保存镜头。原文的显式编号镜头与输出事件匹配时，按原文保留景别、时长、固定或跟拍要求。没有指定时长时用台词长度估算，沿用空镜默认时长。
- `actors_profile.json` 使用该幕的实际角色名称和模型映射。摄影阶段在内存中使用旧站位规划与详情，独立规划任务仍可复用保留在 `support/` 下的原生审批数据。
- 普通动作缺失或与当前姿态不兼容时，先尝试动作库中的同类动作，再尝试可用的自然待机动作。动作资源仍待补时保留原画面与表演说明。正式走位审批前完成资源替换，姿态转换和绑定交互仍按原合同校验。
