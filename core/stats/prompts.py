"""群分析、头衔和说说的内置提示词。

`${名字}` 是占位符，用户自己写的提示词漏掉聊天记录这类必需的内容时，会接在末尾。
"""

from __future__ import annotations

from string import Template

_JSON = '只返回 JSON，不要写代码块标记和任何说明文字。字符串里的双引号写成 \\" 。'
_REFER = (
    "提到群友时写成 `[用户ID]`，例如 `[123456]`，这样才能显示出头像和昵称；"
    "不要只写昵称，也不要写没有方括号的 ID。"
)
_LOG = "聊天记录的格式是 `[HH:MM] [用户ID]: 内容`：\n\n${messages}"

TOPICS = f"""请从下面的群聊记录里提取 1 到 ${{count}} 个主要话题。记录较多时尽量覆盖不同的话题。

每个话题包含：
- topic：话题名称，10 个字以内
- contributors：主要参与者的用户 ID，最多 5 个，按参与程度排序
- detail：话题详情，说清楚谁做了什么、前因后果，有结论或共识的要写出来

要求：
- detail 用你自己的人设和口吻来写。
- {_REFER}
- 优先选讨论深入、参与人数多的话题，忽略刷屏、表情和没有内容的闲聊。
- 没有明确的话题时返回 []。

{_LOG}

{_JSON}格式：
[{{"topic": "话题名称", "contributors": ["123456", "654321"], "detail": "[123456] 分享了……，[654321] 补充了……"}}]"""

TITLES = f"""请根据下面的发言数据，给每位群友起一个称号，并推测 MBTI 类型。

要求：
- 每人只有一个称号，称号不能重复，8 个字以内。
- 称号要贴合数据，例如：发言最多的「龙王」、深夜发言多的「夜猫子」、表情多的「表情包军火库」、单条很长的「评论家」、经常回复别人的「互动达人」，也可以自己发挥。
- reason 用你自己的人设和口吻写一两句理由，不要使用侮辱性的词。

发言数据：

${{users}}

{_JSON}格式：
[{{"user_id": "123456", "title": "称号", "mbti": "ENFP", "reason": "理由"}}]"""

QUOTES = f"""请从下面的群聊记录里挑出最多 ${{count}} 句「金句」：脑洞清奇、逻辑跳脱、反差强烈，或者一本正经地胡说八道，让人看了印象深刻的原话。

每句包含：
- content：原话，一字不改
- sender：说这句话的人的用户 ID，必须和记录里的一致
- reason：为什么选它，用你自己的人设和口吻来写

要求：
- 不选单纯的网络热词和复读。
- 不选涉及隐私、色情或人身攻击的内容。
- {_REFER}
- 没有合适的就少选，或者返回 []。

{_LOG}

{_JSON}格式：
[{{"content": "原话", "sender": "123456", "reason": "理由"}}]"""

_QUALITY = f"""{_JSON}格式：
{{"title": "今日主题", "subtitle": "副标题", "dimensions": [{{"name": "技术讨论", "percentage": 40, "comment": "点评"}}], "summary": "一句话总结"}}"""

QUALITY = f"""请给下面的群聊记录写一份「聊天质量锐评」。

要求：
- 把聊天内容分成 3 到 6 个维度，name 是 2 到 6 个字的概括，例如「技术讨论」「情感树洞」「无意义水群」，不要出现人名、项目名和具体的事件。
- percentage 是这个维度占的比例，总和不超过 100。
- comment 是对这个维度的一句点评，可以具体提到发生了什么，语气犀利、幽默或温情都行，符合你自己的人设。
- title 和 subtitle 是这份报告的主标题和副标题，summary 是一句总结。

{_LOG}

{_QUALITY}"""

SUMMARY = f"""下面是同一个群在不同时段的几份聊天点评，请合并成一份完整的「聊天质量锐评」。

要求：
- 归纳出 3 到 6 个能代表全部时段的维度，name 是 2 到 6 个字的概括，不要出现具体的事件。
- percentage 按各时段的占比和消息数综合估计，总和不超过 100。
- comment 融合各时段里有意思的内容，用你自己的人设和口吻来写。
- title、subtitle 和 summary 概括全部时段。

各时段的点评：

${{reviews}}

{_QUALITY}"""

RANK_TITLES = f"""你擅长给群友起有趣的头衔。请根据下面的发言数据，给每个人起一个头衔，并配一个颜色。

要求：
- 头衔不超过 6 个字，不能重复，风格可以霸气、搞怪或中二，不要使用侮辱性的词。
- 结合发言数、排名和活跃天数来想，前 3 名可以更夸张。
- color 是和头衔气质相配的十六进制颜色，要够深，放在浅色背景上看得清。

发言数据：

${{users}}

{_JSON}格式：
{{"titles": {{"123456": {{"title": "头衔", "color": "#3B82F6"}}}}}}"""

FEED_POST = """## 任务
从下面的群聊记录里找出一个你感兴趣的主题，写一句吐槽或感慨，作为你自己的 QQ 空间说说，注意精简。

- 不要提到具体的人和群，看的人不知道聊天的背景。
- 只输出说说的内容，不要解释、不要加引号。

## 聊天记录
${messages}"""

FEED_COMMENT = """生成一句简短、直接、贴题、犀利的评论，不要解释、不做自我描述、不分选项。

${author} 的说说：
${post}"""

FEED_REPLY = """这条说说收到了一条评论，请回复这条评论，不要解释、不做自我描述、不分选项。

${author} 的说说：
${post}

评论：
${comment}"""

# 内置提示词是插件配置的默认值，用户装上后就存进了配置。以后改动时要认出旧版的文字并
# 换成新的，否则老用户会一直用旧的。
# 设置键的后缀 -> (名称, 内置提示词, 必须出现的占位符, 说明)
PROMPTS: dict[str, tuple[str, str, str, str]] = {
    "topics": ("话题", TOPICS, "messages", "${messages} 聊天记录，${count} 数量上限"),
    "titles": ("群友称号", TITLES, "users", "${users} 群友的发言数据"),
    "quotes": ("金句", QUOTES, "messages", "${messages} 聊天记录，${count} 数量上限"),
    "quality": ("聊天锐评", QUALITY, "messages", "${messages} 聊天记录"),
    "summary": ("汇总锐评", SUMMARY, "reviews", "${reviews} 各时段的点评"),
    "rank_titles": ("发言榜头衔", RANK_TITLES, "users", "${users} 群友的发言数据"),
    "feed_post": ("写说说", FEED_POST, "messages", "${messages} 聊天记录"),
    "feed_comment": (
        "评论说说",
        FEED_COMMENT,
        "post",
        "${post} 说说的内容，${author} 发说说的人",
    ),
    "feed_reply": (
        "回复评论",
        FEED_REPLY,
        "comment",
        "${comment} 收到的评论，${post} 说说的内容，${author} 发说说的人",
    ),
}


def fill(kind: str, custom: str, **values: object) -> str:
    """填好占位符；custom 为空时用内置的。"""
    _, builtin, needed, _ = PROMPTS[kind]
    return substitute(custom.strip() or builtin, needed, values)


def substitute(text: str, needed: str, values: dict[str, object]) -> str:
    template = Template(text)
    result = template.safe_substitute(values)
    if needed not in template.get_identifiers():
        result = f"{result}\n\n{values[needed]}"
    return result
