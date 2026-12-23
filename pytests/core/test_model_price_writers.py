"""验证设置页写入的分时段单价能读回，并兼容旧配置。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import tomllib

from src.core.config.model_webui import (
    _normalize_generation,
    _normalize_models,
    _normalize_tasks,
)
from src.core.config.schema import CONFIG_VERSION, ModelCatalog, ModelDefinitionConfig
from src.core.config.settings_webui import _write_documented_toml, file_schema

# 覆盖：基础单价、缓存命中价（非零与 0）、留空缓存价、跨午夜时段、Python 与 JavaScript
# 在指数写法阈值上分歧的极小单价，以及不含两个新字段的老写法。
_BASE: Dict[str, Any] = {
    'model_identifier': 'fixture', 'api_provider': 'dashscope', 'extra_body': {},
    'api_format': 'openai', 'reasoning_parse_mode': 'field', 'visual': False, 'omni': False,
    'temperature': None, 'max_tokens': None, 'embedding_dim': 0,
}
MODELS: List[Dict[str, Any]] = [
    {
        **_BASE, 'name': '峰谷模型', 'price_in': 2.0, 'price_out': 8.0, 'cache_price_in': 0.5,
        'price_periods': [
            {'start': '00:30', 'end': '08:30', 'price_in': 1.0, 'price_out': 4.0, 'cache_price_in': 0.25},
            {'start': '23:00', 'end': '00:30', 'price_in': 0.00005, 'price_out': 1.5, 'cache_price_in': None},
        ],
    },
    {**_BASE, 'name': '缓存免费', 'price_in': 3.0, 'price_out': 12.0, 'cache_price_in': 0.0, 'price_periods': []},
    {**_BASE, 'name': '未填单价', 'price_in': 0.0, 'price_out': 0.0, 'cache_price_in': None, 'price_periods': []},
]


def _price_fields(model: ModelDefinitionConfig) -> Dict[str, Any]:
    return model.model_dump(include={'price_in', 'price_out', 'cache_price_in', 'price_periods'})


def _expected(name: str) -> Dict[str, Any]:
    source = next(model for model in MODELS if model['name'] == name)
    return ModelDefinitionConfig.model_validate(source).model_dump(
        include={'price_in', 'price_out', 'cache_price_in', 'price_periods'},
    )


def test_settings_writer_emits_price_period_tables(tmp_path: Path) -> None:
    """设置页写入器同样把分时段单价写成子表数组，读回与写入前等价。"""
    models = _normalize_models(MODELS)
    document = {
        'inner': {'version': CONFIG_VERSION},
        'model_tasks': _normalize_tasks({}),
        'generation': _normalize_generation({}),
        'models': models,
    }
    path = tmp_path / 'models.toml'
    _write_documented_toml(path, file_schema('models.toml'), document, CONFIG_VERSION)
    text = path.read_text(encoding='utf-8')
    assert text.count('[[models.price_periods]]') == 2
    catalog = ModelCatalog.model_validate(tomllib.loads(text))
    for model in catalog.models:
        assert _price_fields(model) == _expected(model.name)


def test_legacy_models_without_new_fields_still_load() -> None:
    """不含 cache_price_in 与 price_periods 的老配置不需要改写就能加载。"""
    raw = tomllib.loads(
        f'[inner]\nversion = "{CONFIG_VERSION}"\n\n[model_tasks.chat]\nmodel_list = []\n\n'
        '[[models]]\nname = "old"\napi_provider = "p"\nprice_in = 1.5\nprice_out = 3.0\n'
    )
    model = ModelCatalog.model_validate(raw).models[0]
    assert model.cache_price_in is None
    assert model.price_periods == []
    assert (model.price_in, model.price_out) == (1.5, 3.0)
