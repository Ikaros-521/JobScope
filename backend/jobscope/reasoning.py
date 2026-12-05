"""推理档位：把「低 / 中 / 高」这类档位翻译成各家的请求体参数。

各家的推理开关长得都不一样——OpenAI 是 reasoning_effort，智谱与不少兼容网关是
thinking.type，Anthropic 是 thinking.budget_tokens——同一渠道换一代模型还可能变。
所以这里不替用户猜：渠道上存一张「档位 → 请求体片段」的映射（内置预设一键填入、JSON
可改），传输层只负责把当前档位的片段并入请求体。没配映射的渠道，请求体一字不变。

本模块不依赖项目内其他模块：传输层要导入它，反向不能有依赖。
"""
import json
import re

# 档位键的中文速记；预设之外的键原样显示。
LEVEL_LABELS = dict(off='关', on='开', none='无', minimal='极低', low='低', medium='中', high='高', xhigh='极高', auto='自动')
MAX_LEVELS = 8
MAX_PARAMS_CHARS = 2000
KEY_PATTERN = re.compile(r'[a-z0-9_-]{1,32}')

# 预设只是起点：按所配模型的实际支持删改，保存前不做任何「上游是否认得」的假设。
PRESETS = {
    'openai_effort': dict(
        name='OpenAI reasoning_effort', hint='OpenAI 系推理模型（o 系列、GPT-5 系）。模型不支持极低档时删掉它。',
        levels={'minimal': {'reasoning_effort': 'minimal'}, 'low': {'reasoning_effort': 'low'},
                'medium': {'reasoning_effort': 'medium'}, 'high': {'reasoning_effort': 'high'}}),
    'thinking_toggle': dict(
        name='思考开关 thinking.type', hint='智谱 GLM 与不少兼容网关：只有开 / 关两档，没有程度之分。',
        levels={'off': {'thinking': {'type': 'disabled'}}, 'on': {'thinking': {'type': 'enabled'}}}),
    'anthropic_budget': dict(
        name='Anthropic 思考预算', hint='Claude 扩展思考。预算必须小于单次输出上限，传输层会按需抬高输出上限。',
        levels={'off': {'thinking': {'type': 'disabled'}},
                'low': {'thinking': {'type': 'enabled', 'budget_tokens': 1024}},
                'medium': {'thinking': {'type': 'enabled', 'budget_tokens': 4096}},
                'high': {'thinking': {'type': 'enabled', 'budget_tokens': 6144}}}),
    'openrouter_reasoning': dict(
        name='OpenRouter reasoning.effort', hint='经 OpenRouter 路由的推理模型。',
        levels={'low': {'reasoning': {'effort': 'low'}}, 'medium': {'reasoning': {'effort': 'medium'}},
                'high': {'reasoning': {'effort': 'high'}}}),
}


def validate_mapping(value):
    """校验渠道上的档位映射：空返回 None，其余返回仅含 JSON 类型的干净副本。

    抛 ValueError，文案直接给表单看。存储顺序即滑块上的档位顺序。
    """
    if value is None or value == {}:
        return None
    if not isinstance(value, dict):
        raise ValueError('推理档位映射必须是 JSON 对象')
    if not value:
        return None
    if len(value) > MAX_LEVELS:
        raise ValueError(f'推理档位最多 {MAX_LEVELS} 档')
    result = {}
    for key, params in value.items():
        if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
            raise ValueError('档位键只能用小写字母、数字、- 和 _')
        if not isinstance(params, dict) or not params:
            raise ValueError(f'档位「{key}」的参数必须是非空 JSON 对象')
        encoded = json.dumps(params, ensure_ascii=False)
        if len(encoded) > MAX_PARAMS_CHARS:
            raise ValueError(f'档位「{key}」的参数过长（上限 {MAX_PARAMS_CHARS} 字符）')
        result[key] = json.loads(encoded)
    return result


def levels(mapping):
    """映射 → [(key, 中文标签, 参数)]，保持存储顺序；没配返回空表。"""
    return [(key, LEVEL_LABELS.get(key, key), params) for key, params in (mapping or {}).items()]


def default_level(mapping, preferred=''):
    """渠道默认档位：填的值在映射里就用它，否则落到第一档。"""
    keys = list((mapping or {}).keys())
    if not keys:
        return ''
    return preferred if preferred in keys else keys[0]


def body_for(mapping, level, default=''):
    """当前档位并入请求体的参数片段。

    档位键不在映射里（渠道映射后来被删改过）时落回渠道默认；两者都没有则请求体不变。
    """
    for key in (level, default):
        if key and key in (mapping or {}):
            return dict(mapping[key])
    return {}


def options(config):
    """给会话滑块的选项包：档位表、渠道默认、当前生效档位，以及本次实际所用的渠道与模型。

    channel_id / model 一并带回：配额浮窗据此标出「当前渠道」，滑块据模型名决定画星辰还是切工水晶，
    前端不必自己复刻一遍「会话覆盖 → 全局绑定」的解析。
    """
    mapping = config.get('reasoning') or {}
    default = default_level(mapping, config.get('reasoning_default') or '')
    return dict(channel_id=config.get('saved_channel_id') or '', model=config.get('model') or '',
                levels=[dict(key=key, label=label) for key, label, _ in levels(mapping)],
                default_level=default,
                level=config.get('reasoning_level') if config.get('reasoning_level') in mapping else default)
