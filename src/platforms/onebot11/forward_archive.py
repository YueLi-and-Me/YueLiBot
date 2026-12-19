"""按外层编号只读获取合并转发原包，在包内沿 XML 文件名展开子记录。"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Tuple
from urllib.parse import parse_qs, urlencode
import zlib

from .xml_cards import parse_xml_card

# 只接受当前转发的下载响应。文件名不是资源编号，不能拿去单独请求。
_COMMAND = 'trpc.group.long_msg_interface.MsgService.SsoRecvLongMsg'
_MAX_BYTES = 8 * 1024 * 1024
_MAX_NODES = 2048
_IMAGE_ENDPOINT = 'https://multimedia.nt.qq.com.cn/download?'
_Fields = Dict[int, List[bytes | int]]


def archive_request(resource: str) -> Dict[str, Any]:
    """动作和请求结构固定，调用方只能指定当前合并转发的外层编号。"""
    raw = resource.encode('utf-8')
    if not 0 < len(raw) <= 1024:
        raise ValueError('外层转发编号长度无效')

    def size(n: int) -> bytes:
        return bytes([n]) if n < 128 else bytes([(n & 127) | 128, n >> 7])

    # 当前登录账号读取自己的记录，使用空的可选 UID。编号按原字节传输。
    info = b'\x0a\x02\x12\x00\x12' + size(len(raw)) + raw + b'\x18\x01'
    body = b'\x0a' + size(len(info)) + info + b'\x7a\x08\x08\x02\x10\x00\x18\x00\x20\x00'
    return {'cmd': _COMMAND, 'data': body.hex(), 'rsp': True}


def _fields(raw: bytes) -> _Fields:
    """逐层读取所需的 protobuf 字段，跳过定长扩展，拒绝截断和非法长度。"""
    pos = 0
    result: _Fields = {}

    def number() -> int:
        nonlocal pos
        value = 0
        for shift in range(0, 64, 7):
            if pos == len(raw):
                break
            byte = raw[pos]
            pos += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError('转发包整数不完整或过长')

    count = 0
    while pos < len(raw):
        key, wire = divmod(number(), 8)
        count += 1
        if not key or count > 16384:
            raise ValueError('转发包字段编号或数量无效')
        if wire == 0:
            result.setdefault(key, []).append(number())
            continue
        if wire not in (1, 2, 5):
            raise ValueError('转发包字段类型无效')
        length = number() if wire == 2 else (8 if wire == 1 else 4)
        if pos + length > len(raw):
            raise ValueError('转发包字段已截断')
        if wire == 2:
            result.setdefault(key, []).append(raw[pos:pos + length])
        pos += length
    return result


def _blob(fields: _Fields, key: int) -> bytes:
    values = fields.get(key, [])
    if len(values) != 1 or not isinstance(values[0], bytes):
        raise ValueError(f'转发包缺少唯一字节字段 {key}')
    return values[0]


def _many(fields: _Fields, key: int) -> List[bytes]:
    values = fields.get(key, [])
    if not all(isinstance(v, bytes) for v in values):
        raise ValueError(f'转发包字段 {key} 不是消息数组')
    return [v for v in values if isinstance(v, bytes)]


def _inflate(raw: bytes, limit: int, *, gzip: bool = False) -> bytes:
    reader = zlib.decompressobj(31 if gzip else 15)
    try:
        data = reader.decompress(raw, limit + 1)
    except zlib.error as exc:
        raise ValueError('转发包解压失败') from exc
    if not reader.eof or reader.unused_data or len(data) > limit:
        raise ValueError('转发包压缩内容不完整或超过上限')
    return data


def _records(resource: str, data: Any) -> Dict[str, bytes]:
    if not isinstance(data, str) or len(data) > 2 * _MAX_BYTES:
        raise ValueError('协议端未返回有效的合并转发原包')
    body = _fields(_blob(_fields(bytes.fromhex(data)), 1))
    if _blob(body, 3) != resource.encode('utf-8'):
        raise ValueError('协议端返回的转发编号与请求不符')
    payload = _inflate(_blob(body, 4), _MAX_BYTES, gzip=True)
    records: Dict[str, bytes] = {}
    for item in _many(_fields(payload), 2):
        entry = _fields(item)
        name = _blob(entry, 1).decode()
        if not name or name in records:
            raise ValueError('转发包内记录名为空或重复')
        records[name] = _blob(entry, 2)
    if 'MultiMsg' not in records:
        raise ValueError('转发包没有主记录')
    del records['MultiMsg']
    return records


def _image_keys(messages: List[Any]) -> Dict[str, str]:
    """仅取本包外层图片的临时访问参数，按图片业务隔离，绝不跨包缓存。"""
    keys: Dict[str, str] = {}
    for node in messages:
        if not isinstance(node, Mapping) or not isinstance(node.get('message'), list):
            continue
        for part in node['message']:
            if not isinstance(part, Mapping) or part.get('type') != 'image':
                continue
            data = part.get('data')
            url = data.get('url') if isinstance(data, Mapping) else None
            if not isinstance(url, str) or not url.startswith(_IMAGE_ENDPOINT):
                continue
            query = parse_qs(url[len(_IMAGE_ENDPOINT):])
            if len(query.get('appid', [])) == len(query.get('rkey', [])) == 1:
                keys[query['appid'][0]] = query['rkey'][0]
    return keys


def _image_data(common: _Fields, keys: Mapping[str, str]) -> Dict[str, str]:
    """包内的图片只带相对路径。固定主机与参数名，不使用嵌入的任意网址。"""
    if not keys or 2 not in common:
        return {}
    media = _fields(_blob(common, 2))
    for item in _many(media, 1):
        record = _fields(item)
        if 2 not in record:
            continue
        paths = _fields(_blob(record, 2))
        if 1 not in paths:
            continue
        path = _blob(paths, 1).decode()
        if not path.startswith('/download?'):
            continue
        query = parse_qs(path.partition('?')[2])
        if len(query.get('appid', [])) != 1 or len(query.get('fileid', [])) != 1:
            continue
        app = query['appid'][0]
        if app in keys:
            params = dict(appid=app, fileid=query['fileid'][0], spec='0', rkey=keys[app])
            return {'url': _IMAGE_ENDPOINT + urlencode(params)}
    return {}


def _segment(element: _Fields, keys: Mapping[str, str]) -> Dict[str, Any] | None:
    """只转换可证实的内容。无可用媒体地址时保留消息类型。"""
    if 1 in element:
        return {'type': 'text', 'data': {'text': _blob(_fields(_blob(element, 1)), 1).decode()}}
    if 12 in element or 51 in element:
        kind = 'xml' if 12 in element else 'json'
        card = _fields(_blob(element, 12 if kind == 'xml' else 51))
        data = _blob(card, 1)
        if data[:1] == b'\x01':
            value = _inflate(data[1:], 256 * 1024)
        elif data[:1] == b'\x00':
            value = data[1:]
        else:
            raise ValueError('转发卡片压缩标志无效')
        return {'type': kind, 'data': {'data': value.decode()}}
    if 2 in element:
        face = _fields(_blob(element, 2))
        return {'type': 'face', 'data': {'id': str(face[1][0]) if 1 in face else ''}}
    for tag, kind in ((4, 'image'), (8, 'image'), (19, 'video'), (45, 'reply')):
        if tag in element:
            return {'type': kind, 'data': {}}
    if 53 in element:
        common = _fields(_blob(element, 53))
        if common.get(1) == [48]:
            business = common.get(3, [0])[0]
            kind = {10: 'image', 20: 'image', 11: 'video', 21: 'video', 12: 'record', 22: 'record'}
            media_type = kind.get(business, '媒体')
            data = _image_data(common, keys) if media_type == 'image' else {}
            return {'type': media_type, 'data': data}
    return None


def _node(raw: bytes, keys: Mapping[str, str]) -> Dict[str, Any]:
    fields = _fields(raw)
    header = _fields(_blob(fields, 1))
    sender: Dict[str, str] = {}
    if header.get(1) and isinstance(header[1][0], int):
        sender['user_id'] = str(header[1][0])
    # 私聊名片和群名片分开编码，无法确认名称时沿用包内的发言人编号。
    for tag, key in ((7, 6), (8, 4)):
        if tag in header:
            card = _fields(_blob(header, tag))
            if key in card and isinstance(card[key][0], bytes):
                nickname = _blob(card, key).decode().strip()
                if nickname:
                    sender['nickname'] = nickname
                    break
    if not sender.get('nickname') and not sender.get('user_id'):
        sender['nickname'] = '未知发送者'
    body = _fields(_blob(fields, 3))
    rich = _fields(_blob(body, 1))
    segments = [part for item in _many(rich, 2) if (part := _segment(_fields(item), keys))]
    if not segments:
        segments.append({'type': 'record' if 4 in rich else '未知内容', 'data': {}})
    return {'sender': sender, 'message': segments}

def _reference(segment: Any) -> str:
    if not isinstance(segment, Mapping) or segment.get('type') != 'xml':
        return ''
    data = segment.get('data')
    if not isinstance(data, Mapping):
        return ''
    _, resource, name = parse_xml_card(data)
    return '' if resource else name


def needs_archive(messages: List[Any]) -> bool:
    """只对独立资源编号缺失且带包内文件名的卡片额外读取一次原包。"""
    return any(
        _reference(segment)
        for node in messages if isinstance(node, Mapping) and isinstance(node.get('message'), list)
        for segment in node['message']
    )


def expand_archive(messages: List[Any], resource: str, data: Any) -> List[Any]:
    """保留协议端已转换好的外层消息，仅按本包的文件名递归补全内层。"""
    records = _records(resource, data)
    keys = _image_keys(messages)
    remaining_nodes = _MAX_NODES
    remaining_bytes = _MAX_BYTES

    def resolve(segment: Any, path: Tuple[str, ...]) -> Any:
        nonlocal remaining_nodes, remaining_bytes
        name = _reference(segment)
        if not name:
            return segment
        if name not in records:
            raise ValueError('原包中缺少 XML 引用的子记录')
        if name in path or len(path) >= 32:
            raise ValueError('转发包内出现循环引用或层数超过上限')
        # 同一子树可被多次引用，预算按实际展开次数累计，防止分支放大。
        raw = records[name]
        remaining_bytes -= len(raw)
        if remaining_bytes < 0:
            raise ValueError('转发子记录展开超过字节上限')
        rows = _many(_fields(raw), 1)
        remaining_nodes -= len(rows)
        if not rows or remaining_nodes < 0:
            raise ValueError('转发子记录为空或节点数量超过上限')
        nodes = []
        for row in rows:
            node = _node(row, keys)
            remaining_bytes -= sum(
                len(part['data']['data']) for part in node['message'] if part['type'] in ('xml', 'json')
            )
            if remaining_bytes < 0:
                raise ValueError('转发卡片展开超过字节上限')
            node['message'] = [resolve(part, (*path, name)) for part in node['message']]
            nodes.append(node)
        return {'type': 'forward', 'data': {'content': nodes}}

    return [
        {**node, 'message': [resolve(part, ()) for part in node['message']]}
        if isinstance(node, Mapping) and isinstance(node.get('message'), list) else node
        for node in messages
    ]
