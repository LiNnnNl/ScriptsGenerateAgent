"""Render character generation prompts from pure prompt files."""

import json

from ..prompt_files.character_generation_system import character_generation_system_prompt
from ..prompt_files.character_generation_user import character_generation_user_prompt
from ..prompt_utils import render_prompt


def build_character_generation_prompt(
    character_count: int,
    scene_desc: str,
    creative_idea: str,
    char_instructions: str,
    model_instruction: str,
    object_output: bool = False,
) -> str:
    example = [
        {
            "name": "天命人",
            "gender": "男",
            "ip": "黑神话：悟空",
            "manufacturer": "游戏科学",
            "background": "重走西游路的小猴子，背负着收集大圣六根、复活齐天大圣的宿命。虽一言不发，却在九九八十一难中磨砺成神。",
            "Faction": "花果山 / 寻根人",
            "personality_traits": "坚毅, 灵动, 沉默寡言",
            "role_position": "棍法宗师 / 法术全才",
            "important_relationships": [
                {"object": "弥勒/小弥勒", "relationship": "引路者 / 幕后观察者"},
                {"object": "二郎神", "relationship": "宿命的对手 / 意志的考验者"},
            ],
            "gameobject_name": "WuKong_Model_01",
        }
    ]
    format_example = json.dumps({'characters': example} if object_output else example, ensure_ascii=False, indent=2)
    return render_prompt(
        character_generation_user_prompt,
        character_count=character_count,
        scene_desc=scene_desc,
        creative_idea_block=f"创作灵感：{creative_idea}\n" if creative_idea else "",
        char_instructions=char_instructions,
        model_instruction=model_instruction,
        format_example=format_example,
        output_instructions='请输出一个完整 JSON 对象，唯一的顶层字段 characters 是角色数组。' if object_output else '请严格按照以下 JSON 数组格式输出。',
        output_reminder='只输出 {"characters": [...]}，characters 恰好包含本批所需的角色，不加前缀后缀' if object_output else '直接输出 JSON 数组，不加任何前缀后缀',
    )
