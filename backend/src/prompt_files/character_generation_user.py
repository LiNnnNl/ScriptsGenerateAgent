character_generation_user_prompt = """请为以下场景创作 {character_count} 位角色的完整档案。

场景：{scene_desc}
{creative_idea_block}{char_instructions}{model_instruction}

{output_instructions}每位角色必须包含下列全部字段，不知道的字段留空字符串 ""，important_relationships 不知道的留空数组 []。不要有代码块包裹或任何说明文字：

{format_example}

要求：
- 输出恰好 {character_count} 位角色
- 每个角色对象必须且只能包含以上 10 个字段，字段名大小写完全一致
- gameobject_name 必须从「可用角色模型列表」中选取；列表非空时不得留空，不得抄示例模型名
- 姓名与资源库角色同名时，必须使用该姓名对应的 gameobject_name；自由创作的新姓名才从模型列表中选择合适的模型
- important_relationships 中每条必须包含 object 和 relationship 两个字段
- 不知道的字段填空字符串，不要省略字段
- background 要有故事性，控制在 30–120 字；其余文字字段简洁，每项不超过 60 字
- important_relationships 最多 3 条，避免逐一展开所有人物生平
- personality_traits 使用逗号分隔的词语
- {output_reminder}

资源来源：backend/resources/characters_resource.json，由程序注入可用模型列表。列表非空时必须选择真实 gameobject_name，不能因无合适项留空；空库才允许留空并交由程序警告。此处输出角色生成中间档案，不是 actors_profile 最终结构，最终映射由程序完成。
"""
