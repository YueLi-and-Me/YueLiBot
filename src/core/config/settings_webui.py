"""按声明式 schema 读取并保存运行时 TOML 配置文件的 WebUI 工作台。

模块加载 ``settings_schema.json`` 作为字段、类型、中文说明与文件布局的唯一
映射来源；读取时用 Pydantic 模型补齐默认值并隐藏密钥，保存时先写临时目录、
通过完整启动校验后再原子替换原文件。

配置分两类：主体的四个文件都在配置目录内；QQ 适配器的连接配置属于适配器自身，
位于 ``adapters/<当前适配器>/config.toml``，由 ``adapter_selection`` 定位、按该
适配器清单声明的连接段名读写。schema 里它以稳定的逻辑标识 ``adapter.toml``
出现，与磁盘文件名无关。
"""

from __future__ import annotations

from pathlib import Path
from pydantic import BaseModel
from typing import Any, Dict, List

import copy
import json
import os
import tempfile
import tomllib

from .adapter_selection import (
    adapter_config_path,
    adapter_config_section,
    read_active_adapter,
)
from .loader import CONFIG_VERSION, _load_split_config
from .upgrade import EXTERNAL_FEATURE_SECTIONS
from .schema import GenerationConfig, ModelTaskConfig
from .model_webui import (
    _normalize_generation,
    _normalize_models,
    _normalize_providers,
    _normalize_tasks,
    snapshot as model_snapshot,
)
from .schema import BotDocument, FeatureDocument, ModelCatalog, ProviderCatalog
from .toml_io import read_versioned_toml
from src.core.logging.logger import get_logger
from src.platforms.onebot11.config import (
    PROTOCOL_SECTION_FIELD,
    AdapterDocument,
    NAPCAT_CONFIG_VERSION,
    read_section_config,
)

logger = get_logger(__name__)

_SCHEMA_PATH = Path(__file__).with_name('settings_schema.json')
# 读取版本不符的配置时随错误展示给用户的提示语，与 loader 的同名提示一致。
_VERSION_HINT = '正常情况下 Electron 启动时会自动升级，手工改过的话请对照模板补齐'
# 配置目录内的主体文件，保存时在同一目录里原子替换。
_CONFIG_FILES = (
    'bot.toml', 'features.toml', 'providers.toml', 'models.toml',
)
# 适配器连接配置在 schema 与前端载荷里的稳定标识。磁盘文件名随当前适配器变化，
# 不能拿它当标识：前端按标识索引字段值，标识一变原有表单状态全部对不上。
_ADAPTER_FILE = 'adapter.toml'
_schema: Dict[str, Any] | None = None

def load_schema() -> Dict[str, Any]:
    """读取并缓存 WebUI 设置字段映射文件。

    :return: 包含 files 列表的 schema 字典。
    :raises OSError: 映射文件不存在或无法读取。
    :raises json.JSONDecodeError: 映射文件不是合法 JSON。
    副作用：首次调用后缓存解析结果。
    """
    global _schema
    if _schema is None:
        _schema = json.loads(_SCHEMA_PATH.read_text(encoding='utf-8'))
        _require_task_entries_match_config(_schema)
        _require_sections_match_models(_schema)
    return _schema


def _section_model(document: type[BaseModel], key: str) -> type[BaseModel] | None:
    """按 schema 的段名解析出它对应的配置模型。

    段名允许带点（``typing.nudge``），对应模型上的逐层字段。

    :param document: 该配置文件的顶层文档模型。
    :param key: schema 里的段名。
    :return: 对应的模型类；路径走不通或终点不是模型时返回 ``None``。
    """
    current: Any = document
    for part in key.split('.'):
        fields = getattr(current, 'model_fields', None)
        if not fields or part not in fields:
            return None
        current = fields[part].annotation
    return current if isinstance(current, type) and issubclass(current, BaseModel) else None


def _require_sections_match_models(schema: Dict[str, Any]) -> None:
    """校验每个配置段声明的字段与其配置模型完全一致。

    与 :func:`_require_task_entries_match_config` 是同一个故障的两个面：写盘只
    认 schema 里列出的键，schema 漏一个字段，那个字段就会在保存后从文件里消失、
    下次读取时回落到模型默认值。

    - 现象：在设置页保存一次，``group_chat.reactions_enabled`` 从 false 变回
      true——贴表情被重新打开，而使用者并没有动过这个开关。
    - 原因：schema 的 ``group_chat`` 只声明了 10 个字段里的 6 个；原先的校验
      只覆盖 models.toml 的两个段，别的文件直接跳过。
    - 后果：默认值为 false 的字段（如 ``pokes_enabled``）丢了也看不出来，正好
      和默认值相同；只有默认值为 true 的字段会暴露，因此这类缺口能潜伏很久。

    子模型字段不计入父段：它们在 schema 里以带点的段名（``typing.nudge``）单独
    声明，重复计入会把正确的 schema 判成缺字段。

    :param schema: 已解析的 schema 字典。
    :raises ValueError: 任一段的字段清单与模型不一致。
    """
    documents: Dict[str, type[BaseModel]] = {
        'bot.toml': BotDocument,
        'features.toml': FeatureDocument,
        _ADAPTER_FILE: AdapterDocument,
    }
    for file_item in schema.get('files', []):
        document = documents.get(file_item.get('file', ''))
        if document is None:
            continue
        for section in file_item.get('sections', []):
            key = section.get('key', '')
            model = _section_model(document, key)
            if model is None:
                continue
            expected = {
                name
                for name, field in model.model_fields.items()
                if not (isinstance(field.annotation, type)
                        and issubclass(field.annotation, BaseModel))
            }
            declared = {entry.get('key') for entry in section.get('fields', [])}
            if declared != expected:
                missing = sorted(expected - declared)
                extra = sorted(declared - expected)
                raise ValueError(
                    f'settings_schema.json 的 {file_item["file"]} [{key}] 与配置模型不一致：'
                    f'缺少 {missing}，多出 {extra}。'
                    '设置页按这份清单写盘，缺的字段会在保存后被改回默认值。'
                )


def _require_task_entries_match_config(schema: Dict[str, Any]) -> None:
    """校验 schema 里的任务条目与配置模型的字段完全一致。

    设置页的写盘是 schema 驱动的：``_write_documented_toml`` 只写 ``entries``
    里列出的键。

    - 现象：新增模型槽后在设置页保存一次，那个槽在 models.toml 里的整段消失，
      已经配好的模型候选被清空，而且不报错。
    - 原因：schema 的 entries 是另一份硬编码任务清单，没跟上 ``ModelTaskConfig``。
    - 后果：静默丢配置是最难察觉的一类故障——用户以为自己没保存成功，实际是被
      清掉了。因此这里宁可在启动期直接失败，也不接受两份清单不一致。

    :param schema: 已解析的 schema 字典。
    :raises ValueError: 任务条目与配置模型字段不一致。
    """
    expected = {
        'model_tasks': set(ModelTaskConfig.model_fields),
        'generation': set(GenerationConfig.model_fields),
    }
    for file_item in schema.get('files', []):
        if file_item.get('file') != 'models.toml':
            continue
        for section in file_item.get('sections', []):
            wanted = expected.get(section.get('key', ''))
            if wanted is None:
                continue
            declared = {entry.get('key') for entry in section.get('entries', [])}
            if declared != wanted:
                missing = sorted(wanted - declared)
                extra = sorted(declared - wanted)
                raise ValueError(
                    f'settings_schema.json 的 {section["key"]} 条目与配置模型不一致：'
                    f'缺少 {missing}，多出 {extra}。'
                    '设置页按这份清单写盘，不补齐会导致保存时静默丢掉那些配置段。'
                )


def file_schema(filename: str) -> Dict[str, Any]:
    """取得单个配置文件名对应的 schema 节点。

    :param filename: 配置文件名（如 ``bot.toml``），对应 schema 的 ``file`` 字段。
    :return: 该文件的 schema 节点，含 label、description、sections。
    :raises ValueError: settings_schema.json 未声明该配置文件。
    副作用：无。
    """
    for item in load_schema()['files']:
        if item.get('file') == filename:
            return item
    raise ValueError(f'settings_schema.json 未声明配置文件：{filename}')


def _adapter_document_with_section(
    document: Dict[str, Any],
    section: str,
) -> Dict[str, Any]:
    """把模型导出的连接段改名为该适配器在磁盘上使用的段名。

    :param document: ``AdapterDocument.model_dump()`` 的结果。
    :param section: 该适配器清单声明的连接段名。
    :return: 段名替换后的新字典；``section`` 本就是 ``napcat`` 时原样返回。
    """
    if section == PROTOCOL_SECTION_FIELD:
        return document
    renamed = {
        key: value for key, value in document.items()
        if key != PROTOCOL_SECTION_FIELD
    }
    renamed[section] = document[PROTOCOL_SECTION_FIELD]
    return renamed


def _restore(targets: Dict[str, Path], originals: Dict[str, bytes]) -> None:
    """用保存前的字节内容覆盖回全部目标文件，避免停留在半新状态。

    :param targets: 文件标识到绝对路径的映射。
    :param originals: 文件标识到保存前字节内容的映射；空内容表示原本不存在，
        跳过不写，以免凭空造出一个空配置。
    """
    for name, content in originals.items():
        if content:
            targets[name].write_bytes(content)


def _schema_with_adapter_path(adapter_path: Path) -> Dict[str, Any]:
    """返回 schema 副本，并把适配器连接配置的真实路径写进它的说明。

    schema 里的 ``adapter.toml`` 是逻辑标识，磁盘上的文件却随当前适配器变化；
    界面上只显示标识会让人以为在编辑一个叫 adapter.toml 的文件。这里在返回给
    前端之前补一句实际路径，改的是哪份文件当场可见。

    :param adapter_path: 当前适配器连接配置的绝对路径。
    :return: 只改动适配器那一项说明的 schema 深拷贝；不修改模块级缓存。
    """
    schema = copy.deepcopy(load_schema())
    for file_item in schema.get('files', []):
        if file_item.get('file') != _ADAPTER_FILE:
            continue
        description = file_item.get('description', '')
        file_item['description'] = f'{description}实际文件：{adapter_path}。'
    return schema


def _adapter_write_schema(section: str) -> Dict[str, Any]:
    """返回把连接段改名为该适配器实际段名的写入用 schema。

    模型字段与 schema 段名统一用 ``napcat``，磁盘段名由适配器清单决定；带注释的
    TOML 由 schema 段名生成表头，因此只在写入这一步改名。

    :param section: 该适配器清单声明的连接段名。
    :return: 适配器文件的 schema 深拷贝，连接段的 key 已替换为 ``section``。
    """
    schema = copy.deepcopy(file_schema(_ADAPTER_FILE))
    for item in schema.get('sections', []):
        if item.get('key') == PROTOCOL_SECTION_FIELD:
            item['key'] = section
    return schema


def _without_inner(document: Dict[str, Any]) -> Dict[str, Any]:
    """去掉文档中的 inner 版本段，只把业务字段交给前端。

    :param document: Pydantic 模型 ``model_dump`` 出的配置文档。
    :return: 不含 ``inner`` 键的新字典。
    副作用：无。
    """
    return {key: value for key, value in document.items() if key != 'inner'}


def snapshot(directory: Path) -> Dict[str, Any]:
    """读取全部配置文件并组装 schema + values 的 WebUI 快照。

    :param directory: 主体配置目录，同时含当前适配器的声明文件。
    :return: ``schema`` 为字段映射，``values`` 按文件标识保存业务字段；
        含点号的嵌套段同时以完整段键（``typing.nudge``）补一份平铺别名，
        与前端按段键平铺索引的约定对齐。
    :raises OSError/ValueError/ValidationError: 任一文件缺失、版本不符或字段非法。
    副作用：只读配置，密钥以空字符串返回。
    """
    bot = BotDocument.model_validate(
        read_versioned_toml(directory / 'bot.toml', CONFIG_VERSION, _VERSION_HINT)
    )
    features = FeatureDocument.model_validate(
        read_versioned_toml(directory / 'features.toml', CONFIG_VERSION, _VERSION_HINT)
    )
    plugin_dir = read_active_adapter(directory)
    adapter_path = adapter_config_path(plugin_dir)
    adapter = read_section_config(adapter_path, adapter_config_section(plugin_dir))
    models = model_snapshot(directory)
    providers = []
    for item in models['providers']:
        row = dict(item)
        row['api_key'] = ''
        row['apiKeySet'] = bool(str(item.get('api_key', '')).strip())
        providers.append(row)

    values = {
        'bot.toml': _without_inner(bot.model_dump()),
        'features.toml': _without_inner(features.model_dump()),
        _ADAPTER_FILE: _without_inner(adapter.model_dump()),
        'providers.toml': {'api_providers': providers},
        'models.toml': {
            'model_tasks': models['tasks'],
            'generation': models['generation'],
            'models': models['models'],
        },
    }
    # 点号嵌套段在模型导出里是嵌套结构，前端却按段键平铺索引；为每个含点号的
    # schema 段补一份以段键为名的平铺别名。按 schema 遍历而不写死段名，将来
    # 新增嵌套段时不会漏。嵌套那份保留：按嵌套路径读的现有代码不受影响。
    for item in load_schema()['files']:
        file_values = values.get(item.get('file', ''))
        if not isinstance(file_values, dict):
            continue
        for section in item.get('sections', []):
            key = section.get('key', '')
            if '.' in key:
                file_values[key] = copy.deepcopy(_section_values(file_values, key))
    return {'schema': _schema_with_adapter_path(adapter_path), 'values': values}

def _toml_inline(value: Any) -> str:
    """把 Python 标量、列表或字典编码为合法的 TOML 内联值。

    :param value: 待编码的值；支持 str/int/float/bool/list/dict。
    :return: 可直接写入 TOML 文件的值文本。
    :raises TypeError: 遇到不支持的嵌套类型。
    """
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return '[' + ', '.join(_toml_inline(item) for item in value) + ']'
    if isinstance(value, dict):
        if not value:
            return '{}'
        parts = []
        for key, item in value.items():
            encoded_key = key if isinstance(key, str) and key and all(char.isalnum() or char in ('_', '-') for char in key) else json.dumps(str(key), ensure_ascii=False)
            parts.append(f'{encoded_key} = {_toml_inline(item)}')
        return '{ ' + ', '.join(parts) + ' }'
    raise TypeError(f'不支持的 TOML 值类型：{type(value).__name__}')


def _comment_lines(text: str) -> List[str]:
    """把一段中文说明转换为逐行 ``# `` 注释，便于写入 TOML 源文件。

    :param text: 说明文本，按换行拆分。
    :return: 每行以 ``# `` 开头的注释行列表。
    副作用：无。
    """
    return ['# ' + line for line in str(text).splitlines()]


def _write_fields(lines: List[str], fields: List[Dict[str, Any]], values: Dict[str, Any]) -> None:
    """按 schema 顺序把一个配置表内的字段写为带注释的 TOML 行。

    注释采用紧邻配置项的行尾风格 ``key = value # 说明``；说明本身含换行时
    才退回键上方的注释块。

    :param lines: 输出行缓冲，就地追加。
    :param fields: schema 声明的字段列表，顺序即写盘顺序。
    :param values: 该表当前的业务字段值；schema 未声明或值为 ``None`` 的
        字段跳过不写；``table_list`` 类型的字段是子表数组，由
        :func:`_write_nested_tables` 在本表全部键之后另写。
    :return: 无返回值，通过 ``lines`` 带回结果。
    副作用：向 ``lines`` 追加配置行与注释行。
    """
    for field in fields:
        key = field.get('key', '')
        if key not in values or field.get('type') == 'table_list':
            continue
        value = values[key]
        if value is None:
            continue
        help_text = str(field.get('help', '')).strip()
        line = f'{key} = {_toml_inline(value)}'
        if help_text and '\n' not in help_text:
            lines.append(f'{line} # {help_text}')
        else:
            lines.extend(_comment_lines(help_text))
            lines.append(line)


def _write_nested_tables(
    lines: List[str],
    parent: str,
    fields: List[Dict[str, Any]],
    values: Dict[str, Any],
) -> None:
    """把条目或配置段内 ``table_list`` 类型的字段写成 ``[[父表.字段]]`` 子表数组。

    子表必须写在父条目的全部键之后：TOML 一旦出现 ``[[models.price_periods]]``，
    其后的键都属于该子表，再写父条目的键会落进错误的表。空列表不写任何子表，
    读回时由模型默认值补成空列表；普通配置段的空列表另由
    :func:`_write_empty_table_lists` 写成 ``键 = []``。

    :param lines: 输出行缓冲，就地追加。
    :param parent: 父表名，如表数组 ``models`` 或配置段 ``personality``。
    :param fields: 父条目的 schema 字段列表。
    :param values: 父条目当前的业务字段值。
    :return: 无返回值，通过 ``lines`` 带回结果。
    副作用：向 ``lines`` 追加子表表头与字段行。
    """
    for field in fields:
        if field.get('type') != 'table_list':
            continue
        items = values.get(field.get('key', ''))
        if not isinstance(items, list):
            continue
        help_text = str(field.get('help', '')).strip()
        header = f'[[{parent}.{field["key"]}]]'
        for item in items:
            if not isinstance(item, dict):
                continue
            lines.append(f'{header} # {help_text}' if help_text else header)
            _write_fields(lines, field.get('fields', []), item)


def _write_empty_table_lists(
    lines: List[str],
    fields: List[Dict[str, Any]],
    values: Dict[str, Any],
) -> None:
    """把普通配置段里为空的 ``table_list`` 字段写成 ``键 = []``。

    普通配置段的字段由升级器逐个对账（``upgrade._diff_section``）：空列表若一个
    子表也不写，文件里就没有这个键，下次启动会被当成新增字段再补一遍，控制台
    每次都报一次「配置变更」。条目内的子表（如 ``models.price_periods``）不走这里：
    升级器把条目当叶子，不对账条目内的字段。

    必须在任何 ``[[父表.字段]]`` 之前调用：子表一旦出现，其后的键都属于该子表。

    :param lines: 输出行缓冲，就地追加。
    :param fields: 该段的 schema 字段列表。
    :param values: 该段当前的业务字段值。
    :return: 无返回值，通过 ``lines`` 带回结果。
    副作用：向 ``lines`` 追加空数组行。
    """
    for field in fields:
        if field.get('type') != 'table_list' or values.get(field.get('key', '')) != []:
            continue
        help_text = str(field.get('help', '')).strip()
        line = f'{field["key"]} = []'
        lines.append(f'{line} # {help_text}' if help_text else line)


def _section_header(key: str, label: str, description: str) -> List[str]:
    """构造小节头；说明单行时挂在表头行尾，多行时保留上方注释块。

    :param key: 段键，可为点号嵌套段。
    :param label: schema 声明的中文标签，可为空。
    :param description: schema 声明的说明，可为空。
    :return: 该段的表头行列表。
    副作用：无。
    """
    text = '：'.join(part for part in (label, description) if part)
    if not text:
        return [f'[{key}]']
    if '\n' not in text:
        return [f'[{key}] # {text}']
    return [*_comment_lines(text), f'[{key}]']


def _section_values(document: Dict[str, Any], key: str) -> Dict[str, Any]:
    """取出一个配置段的值：先按完整段键直查，查不到再按点号拆嵌套路径。

    段键是前后端之间的唯一标识，前端按它平铺索引与回传（``typing.nudge`` 就是
    一个键，不是两层路径）；模型导出却是嵌套结构。写盘文档里两种形态可能并存
    （见 :func:`_overlay_dotted_sections`），平铺那份才是用户编辑后的值，必须
    优先；只有嵌套形态时（如未叠加的模型导出）走点号拆路径。

    :param document: 已 ``model_dump`` 或按段键平铺的配置文档。
    :param key: schema 中声明的段键，可含点号表示嵌套。
    :return: 该段的字段映射；路径不存在或不是映射时返回空字典。
    """
    if key in document:
        value = document[key]
        return value if isinstance(value, dict) else {}
    current: Any = document
    for part in key.split('.'):
        if not isinstance(current, dict):
            return {}
        current = current.get(part, {})
    return current if isinstance(current, dict) else {}


def _overlay_dotted_sections(
    document: Dict[str, Any],
    raw: Dict[str, Any],
    schema: Dict[str, Any],
) -> Dict[str, Any]:
    """把载荷里按段键平铺提交的点号嵌套段叠加到写盘文档上。

    前端对 ``typing.nudge`` 这类段的编辑只落在平铺键上，而模型校验按嵌套路径
    读取、默认忽略不识别的平铺键；不叠加的话写盘永远拿到嵌套旧值，用户的修改
    被静默丢弃。叠加按字段合并而不是整段替换：以嵌套校验值为底、平铺值覆盖，
    只提交了部分字段的载荷不会把没提交的字段写丢。

    :param document: 校验后的 ``model_dump`` 结果，只含嵌套结构。
    :param raw: 该文件在提交载荷里的原始值，可能含平铺段键。
    :param schema: 该文件的 schema 节点，点号段以它的声明为准，不写死段名。
    :return: 叠加后的新字典；没有点号段或载荷没提交时原样返回内容的浅拷贝。
    """
    overlaid = dict(document)
    for section in schema.get('sections', []):
        key = section.get('key', '')
        if '.' not in key or key not in raw:
            continue
        flat = raw[key]
        if not isinstance(flat, dict):
            continue
        overlaid[key] = {**_section_values(document, key), **flat}
    return overlaid


def _drop_default_optional_sections(
    document: Dict[str, Any],
    schema: Dict[str, Any],
    model: type[BaseModel],
) -> Dict[str, Any]:
    """去掉取值等于默认值的可选段，使保存设置不把它们带进从未手写过该段的配置。

    ``omit_when_missing`` 段只对手写过该段的部署生效，全新安装的模板里没有它们；
    模型校验却会给缺段补上默认值，照写的话任何一次保存都会把它们写进使用者的文件。
    取值为默认值时不写盘与缺段等价，手写过非默认值的照常写回。

    :param document: 校验后的写盘文档。
    :param schema: 该文件的 schema 节点，可选段以它的 ``omit_when_missing`` 声明为准。
    :param model: 该文件的顶层文档模型，用于取各段的默认值。
    :return: 去掉默认值可选段后的新字典；其余段原样保留。
    """
    trimmed = dict(document)
    for section in schema.get('sections', []):
        key = section.get('key', '')
        field = model.model_fields.get(key)
        if not section.get('omit_when_missing') or key not in trimmed or field is None:
            continue
        if field.default_factory is not None and trimmed[key] == field.default_factory().model_dump():
            del trimmed[key]
    return trimmed


def _write_documented_toml(
    path: Path,
    schema: Dict[str, Any],
    document: Dict[str, Any],
    version: str,
) -> None:
    """用 schema 中的标签与字段说明生成一份带完整注释的 TOML 文件。

    :param path: 目标文件路径。
    :param schema: 该文件的 schema 节点，决定段顺序、标签与字段说明。
    :param document: 已通过模型校验的写盘文档。
    :param version: 写入 ``[inner]`` 段的配置版本号。
    :return: 无返回值。
    副作用：覆盖写入 ``path``。
    """
    lines = [
        f'# {schema.get("label", path.name)}：{schema.get("description", "")}',
        '',
        '[inner]',
        f'version = {_toml_inline(version)}',
        '',
    ]
    for section in schema.get('sections', []):
        kind = section.get('kind', 'object')
        key = section.get('key', '')
        # 可选段缺失时连空表头都不写：首次安装由 bootstrap
        # 剔除，保存设置时取值为默认值的由 _drop_default_optional_sections 剔除；
        # 常规配置段仍保持完整模板行为。
        if section.get('omit_when_missing') and not _section_values(document, key):
            continue
        label = section.get('label', key)
        description = section.get('description', '')
        fields = section.get('fields', [])
        if kind == 'object':
            lines.extend(_section_header(key, label, description))
            values = _section_values(document, key)
            _write_fields(lines, fields, values)
            # 段内的子表数组（如 personality.regex_rules）写在本段全部键之后。
            _write_empty_table_lists(lines, fields, values)
            _write_nested_tables(lines, key, fields, values)
            lines.append('')
        elif kind == 'map':
            entries = section.get('entries', [])
            for entry in entries:
                entry_key = entry.get('key', '')
                entry_doc = document.get(key, {})
                values = entry_doc.get(entry_key, {}) if isinstance(entry_doc, dict) else {}
                lines.extend(_section_header(
                    f'{key}.{entry_key}',
                    entry.get('label', entry_key),
                    entry.get('description', ''),
                ))
                entry_fields = [
                    field for field in fields
                    if not field.get('only_for_entries')
                    or entry_key in field.get('only_for_entries', [])
                ]
                _write_fields(lines, entry_fields, values if isinstance(values, dict) else {})
                lines.append('')
        elif kind == 'table_list':
            items = document.get(key, [])
            if not isinstance(items, list):
                items = []
            if not items:
                lines.append(f'{key} = []')
                lines.append('')
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                entry_text = f'一个「{label}」条目'
                if '\n' not in entry_text:
                    lines.append(f'[[{key}]] # {entry_text}')
                else:
                    lines.extend(_comment_lines(f'[[{key}]]：{entry_text}'))
                _write_fields(lines, fields, item)
                _write_nested_tables(lines, key, fields, item)
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _preserve_external_sections(path: Path, original: bytes) -> None:
    """保留由外部扩展维护的功能段，不向设置页返回这些值，也不接受前端覆盖。"""
    old = tomllib.loads(original.decode('utf-8-sig'))
    sections = {
        key: value for key, value in old.items()
        if key in EXTERNAL_FEATURE_SECTIONS and isinstance(value, dict)
    }
    if not sections:
        return
    with path.open('a', encoding='utf-8') as output:
        for section, values in sections.items():
            output.write(f'\n[{section}]\n')
            for key, value in values.items():
                output.write(f'{_toml_inline(key)} = {_toml_inline(value)}\n')


def save(directory: Path, values: Dict[str, Any]) -> Dict[str, Any]:
    """校验 WebUI 提交的全部配置并原子写回磁盘。

    :param directory: 主体配置目录，同时含当前适配器的声明文件。
    :param values: 按文件标识组织的业务字段字典，结构与 ``snapshot`` 的 values
        一致；点号嵌套段的编辑以平铺段键为准——模型校验按嵌套路径读、平铺键
        会被忽略，写盘前由 :func:`_overlay_dotted_sections` 合并回写盘文档。
    :return: 成功返回 ``{'ok': True, 'detail': ...}``；失败返回错误说明。
    副作用：校验通过后原子替换主体四个 TOML 与当前适配器的连接配置。
    """
    try:
        bot = BotDocument.model_validate({
            'inner': {'version': CONFIG_VERSION},
            **values.get('bot.toml', {}),
        })
        features = FeatureDocument.model_validate({
            'inner': {'version': CONFIG_VERSION},
            **values.get('features.toml', {}),
        })
        adapter = AdapterDocument.model_validate({
            'inner': {'version': NAPCAT_CONFIG_VERSION},
            **values.get(_ADAPTER_FILE, {}),
        })
        plugin_dir = read_active_adapter(directory)
        adapter_path = adapter_config_path(plugin_dir)
        adapter_section = adapter_config_section(plugin_dir)

        existing = model_snapshot(directory)
        providers = _normalize_providers(
            values.get('providers.toml', {}).get('api_providers', []),
            existing,
        )
        models = _normalize_models(values.get('models.toml', {}).get('models', []))
        tasks = _normalize_tasks(values.get('models.toml', {}).get('model_tasks', {}))
        generation = _normalize_generation(values.get('models.toml', {}).get('generation', {}))

        providers_doc = {
            'inner': {'version': CONFIG_VERSION},
            'api_providers': providers,
        }
        models_doc = {
            'inner': {'version': CONFIG_VERSION},
            'model_tasks': tasks,
            'generation': generation,
            'models': models,
        }
        ProviderCatalog.model_validate(providers_doc)
        ModelCatalog.model_validate(models_doc)
    except Exception as exc:
        return {'ok': False, 'detail': f'配置校验失败：{exc}'}

    # 目标按绝对路径记录：适配器连接配置不在配置目录内，回滚必须覆盖到它。
    targets: Dict[str, Path] = {name: directory / name for name in _CONFIG_FILES}
    targets[_ADAPTER_FILE] = adapter_path
    originals: Dict[str, bytes] = {
        name: path.read_bytes() if path.exists() else b''
        for name, path in targets.items()
    }

    try:
        # 适配器配置的临时文件放在它自己的目录下：os.replace 不能跨卷，而配置
        # 目录可由用户改到另一块盘，与 adapters/ 不保证同卷。
        with tempfile.TemporaryDirectory(dir=directory) as tmp_name,                 tempfile.TemporaryDirectory(dir=adapter_path.parent) as adapter_tmp_name:
            tmp = Path(tmp_name)
            adapter_tmp = Path(adapter_tmp_name) / adapter_path.name
            _write_documented_toml(
                tmp / 'bot.toml', file_schema('bot.toml'),
                _overlay_dotted_sections(
                    bot.model_dump(), values.get('bot.toml', {}), file_schema('bot.toml'),
                ),
                CONFIG_VERSION,
            )
            _write_documented_toml(
                tmp / 'features.toml', file_schema('features.toml'),
                _drop_default_optional_sections(
                    _overlay_dotted_sections(
                        features.model_dump(), values.get('features.toml', {}),
                        file_schema('features.toml'),
                    ),
                    file_schema('features.toml'),
                    FeatureDocument,
                ),
                CONFIG_VERSION,
            )
            _preserve_external_sections(tmp / 'features.toml', originals['features.toml'])
            _write_documented_toml(
                adapter_tmp, _adapter_write_schema(adapter_section),
                _overlay_dotted_sections(
                    _adapter_document_with_section(adapter.model_dump(), adapter_section),
                    values.get(_ADAPTER_FILE, {}), _adapter_write_schema(adapter_section),
                ),
                NAPCAT_CONFIG_VERSION,
            )
            _write_documented_toml(
                tmp / 'providers.toml', file_schema('providers.toml'),
                providers_doc, CONFIG_VERSION,
            )
            _write_documented_toml(
                tmp / 'models.toml', file_schema('models.toml'),
                models_doc, CONFIG_VERSION,
            )
            # 用与启动阶段完全相同的校验链验证整份新配置，再把验证过的文件换入。
            _load_split_config(tmp)
            read_section_config(adapter_tmp, adapter_section)

            sources: Dict[str, Path] = {name: tmp / name for name in _CONFIG_FILES}
            sources[_ADAPTER_FILE] = adapter_tmp
            replaced: List[str] = []
            try:
                for name, target in targets.items():
                    os.replace(sources[name], target)
                    replaced.append(name)
            except Exception:
                # os.replace 失败时用保存前的字节内容恢复，避免停留在半新状态。
                _restore(targets, originals)
                raise
    except Exception as exc:
        _restore(targets, originals)
        return {'ok': False, 'detail': f'完整配置校验失败：{exc}'}

    logger.info('settings_config_saved', files=replaced)
    return {'ok': True, 'detail': '已保存，支持热重载的设置将在约 2 秒内自动应用；需重启的项目见控制台'}
