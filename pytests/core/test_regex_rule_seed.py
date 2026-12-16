"""验证新装预填的人设、临时语调与正则规则。

对应任务书 ★9。渲染出的 ``config.example/`` 与种子逐字一致由
``test_config_example.py`` 把关；这里钉住预填的具体内容、能通过校验，并能对
「男人是这样的」命中、替换出以「男人是这样的，」开头的文本。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import random
import tomllib

from pytests.conftest import render_loadable_config
from src.core.agent.regex_rule import has_matching_regex_rule, match_regex_rules
from src.core.config.bootstrap import render_example_configs
from src.core.config.loader import load_config, reset_config

REPO_ROOT = Path(__file__).resolve().parents[2]
# 新装预填的那一条规则；内容由用户 10-28 过目定稿，改动须同步任务书。
_SEED_PATTERN = r'^(?P<n>\S{1,20})是这样的[。！!]*$'
_SEED_REACTION = (
    '{n}是这样的，〈某类人〉只要〈做一件简单的事〉就可以，'
    '可是{n}要考虑的事情就很多了，比如什么时候〈…〉，什么时候〈…〉'
)


@pytest.fixture(autouse=True)
def _reset_config_singleton():
    reset_config()
    yield
    reset_config()


def test_rendered_example_carries_seed(tmp_path: Path) -> None:
    render_example_configs(tmp_path)
    personality = tomllib.loads((tmp_path / 'bot.toml').read_text(encoding='utf-8'))['personality']

    # 日常语调注明适用场景，第三条保留与正则规则同时加入的繁体文言。
    assert personality['tone_probability'] == 0.1
    assert personality['tone_variants'] == [
        '只是打招呼或确认一件小事时，可以答得简短些。',
        '熟人在开玩笑时，可以顺着对方的话轻轻打趣。',
        '这次回复里夹一句繁体文言，像随口引一句古书。',
    ]
    assert len(personality['regex_rules']) == 2
    assert personality['regex_rules'][:1] == [
        {'pattern': _SEED_PATTERN, 'reaction': _SEED_REACTION, 'streams': [],
         'mode': 'priority', 'probability': 1.0, 'cooldown_hours': 6.0},
    ]


def test_new_install_keeps_public_personality_and_no_owner_binding(tmp_path: Path) -> None:
    """公开人设与私人关系分开，聊天习惯和群聊决策分别配置。"""
    config = load_config(render_loadable_config(tmp_path / 'config'))

    assert config.bot.name == '月璃'
    assert config.bot.user_nickname == config.bot.relationship == ''
    assert config.personality.birthday == '2007-09-06'
    assert '计算机系大二' in config.personality.personality
    assert '温柔大方' in config.personality.personality
    assert '术语、代码和必要的细节' in config.personality.reply_style
    assert '分清谁在问谁' in config.personality.engage_style


def test_committed_example_bot_toml_carries_seed() -> None:
    raw = tomllib.loads((REPO_ROOT / 'config.example' / 'bot.toml').read_text(encoding='utf-8'))

    rules = raw['personality']['regex_rules']
    assert len(rules) == 2
    assert rules[1]['streams'] == []
    assert rules[1]['mode'] == 'priority'
    assert rules[:1] == [
        {'pattern': _SEED_PATTERN, 'reaction': _SEED_REACTION, 'streams': [],
         'mode': 'priority', 'probability': 1.0, 'cooldown_hours': 6.0},
    ]


def test_seed_rule_validates_and_matches(tmp_path: Path) -> None:
    config = load_config(render_loadable_config(tmp_path / 'config'))

    result = match_regex_rules(
        config.personality.regex_rules,
        '男人是这样的',
        stream_external_id='10001',
        stream_id=1,
        now=1_800_000_000_000,
        cooldowns={},
        rng=random.Random(1),
    )

    assert result.reaction is not None
    assert result.reaction.startswith('男人是这样的，')
    assert '可是男人要考虑的事情就很多了' in result.reaction


@pytest.mark.parametrize(('text', 'action'), [
    ('我没要求你写代码', '写代码'),
    ('等等，我也沒要求你 每天更新三次啊！', '每天更新三次啊'),
    ('我也没要求你写 Python 代码。', '写 Python 代码'),
    ('我没要求你', None),
    ('我没要求你！', None),
    ('他以为我没要求你做饭', None),
    ('我没要求你做饭，别当真', None),
    ('我没要求你做饭\n再去洗碗', None),
    ('我没要求你' + '跑' * 81, None),
])
def test_exaggeration_targets_only_the_action(tmp_path: Path, text: str, action: str | None) -> None:
    """候选入口和正文应匹配同一句话，注入时保留认真澄清的处理要求。"""
    config = load_config(render_loadable_config(tmp_path / 'config'))
    rules = config.personality.regex_rules
    assert has_matching_regex_rule(rules, text, '10001') == (action is not None)
    result = match_regex_rules(
        rules, text, stream_external_id='10001', stream_id=1,
        now=1_800_000_000_000, cooldowns={}, rng=random.Random(1),
    )
    if action is None:
        assert result.reaction is None
        return

    assert result.reaction is not None
    assert f'「{action}」' in result.reaction and '{action}' not in result.reaction
    assert '认真澄清或表达不满' in result.reaction
    assert [(item.rule, item.result) for item in result.outcomes] == [(2, 'injected')]
