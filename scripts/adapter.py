"""从 YueLi-Adapter 正式包同步锁定文件，管理本地副本和主体离线分发。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Dict, Optional
from urllib.error import URLError
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile

import argparse
import json
import os
import re

ROOT = Path(__file__).resolve().parents[1]
LOCK = 'adapter.lock.json'
STATE = '.adapter-installed.json'
RELEASES = 'https://github.com/YueLi-and-Me/YueLi-Adapter/releases/download'
PREFIX = 'YueLi-Adapter/'
PLUGINS = ('yueli-napcat-adapter', 'yueli-snowluma-adapter')
LIMIT = 16 * 1024 * 1024


@dataclass(frozen=True)
class Lock:
    """压缩包摘要用于下载校验，逐文件摘要用于离线启动、升级与发版。"""

    version: str
    sha256: str
    files: Dict[str, str]

    def __post_init__(self) -> None:
        if not re.fullmatch(r'\d+\.\d+\.\d+', self.version):
            raise ValueError('适配器版本应为三段数字')
        if not self.files or not all(re.fullmatch(r'[a-f0-9]{64}', x) for x in [self.sha256, *self.files.values()]):
            raise ValueError('适配器锁文件缺少文件或摘要无效')
        for name in self.files:
            if not allowed(name):
                raise ValueError(f'非适配器文件不受版本锁管理：{name}')

    @classmethod
    def read(cls, path: Path) -> Lock:
        return cls(**json.loads(path.read_text(encoding='utf-8')))

    def save(self, path: Path) -> None:
        write_file(path, (json.dumps(asdict(self), indent=2, sort_keys=True) + '\n').encode())


def allowed(name: str) -> bool:
    """只允许协议源文件、两份插件、模板和测试。实际 config.toml 永不参与。"""
    if re.fullmatch(r'src/platforms/onebot11/[a-z0-9_]+\.py|pytests/onebot11/test_[a-z0-9_]+\.py', name):
        return True
    return any(name in (
        f'adapters/{plugin}/plugin.py', f'adapters/{plugin}/_manifest.json',
        f'config.example/adapters/{plugin}.toml',
    ) for plugin in PLUGINS)


def target(root: Path, name: str) -> Path:
    path = root / name
    if not allowed(name) or path.resolve() != path:
        raise ValueError(f'禁止越界或通过链接安装适配器：{name}')
    return path


def write_file(path: Path, data: bytes) -> None:
    """同目录原子替换，防止异常中断后读到部分文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(data)
    try:
        # 同步内容均为公开源码。部署账户与服务账户可能不同，后者也需要读取。
        if os.name == 'posix':
            Path(temp.name).chmod(0o644)
        Path(temp.name).replace(path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def download(version: str) -> bytes:
    if not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise ValueError('适配器版本应为三段数字')
    url = f'{RELEASES}/v{version}/yueli-adapter-v{version}-source.zip'
    try:
        with urlopen(url, timeout=45) as response:
            data = response.read(LIMIT + 1)
    except (URLError, TimeoutError) as exc:
        raise RuntimeError(
            f'无法下载 {url}，请检查网络，或下载同版本附件后运行 '
            'uv run python scripts/adapter.py --archive 文件路径'
        ) from exc
    if len(data) > LIMIT:
        raise ValueError('适配器源码包超过大小上限')
    return data


def inspect_package(data: bytes, version: str) -> Dict[str, bytes]:
    """解析发布包，测试放到单独的同级子包，防止覆盖主体测试。"""
    files: Dict[str, bytes] = {}
    with ZipFile(BytesIO(data)) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > LIMIT:
            raise ValueError('适配器解压后超过大小上限')
        for entry in archive.infolist():
            if not entry.filename.startswith(PREFIX):
                raise ValueError('适配器压缩包目录错误')
            name = entry.filename[len(PREFIX):]
            if name in ('README.md', 'LICENSE', 'CHANGELOG.md'):
                continue
            if name.startswith('pytests/platform/'):
                name = 'pytests/onebot11/' + name.removeprefix('pytests/platform/')
            if not allowed(name) or name in files:
                raise ValueError(f'不支持或重复的适配器路径：{name}')
            files[name] = archive.read(entry)
    if 'src/platforms/onebot11/__main__.py' not in files or not any(x.startswith('pytests/') for x in files):
        raise ValueError('适配器缺少协议入口或回归用例')
    for plugin in PLUGINS:
        manifest = json.loads(files[f'adapters/{plugin}/_manifest.json'])
        if manifest['version'] != version or manifest['protocol'] != 'onebot11':
            raise ValueError(f'{plugin} 清单版本或协议不匹配')
        if f'adapters/{plugin}/plugin.py' not in files or f'config.example/adapters/{plugin}.toml' not in files:
            raise ValueError(f'{plugin} 缺少入口或模板')
    return files


def check_files(root: Path, lock: Lock) -> bool:
    return all(
        (path := target(root, name)).is_file() and sha256(path.read_bytes()).hexdigest() == digest
        for name, digest in lock.files.items()
    )


def sync(root: Path = ROOT, *, pin: Optional[str] = None, archive: Optional[Path] = None) -> Lock:
    """安装锁定版本。只有显式指定 pin 才信任新发布包并改写版本锁。

    写入前完整校验包、路径和本地修改。升级时只删除上次清单中已停用且内容未改的文件。
    失败时不更新已安装记录，下一次可继续补齐未写完的文件。
    """
    current = Lock.read(root / LOCK) if not pin else None
    if current and not archive and check_files(root, current) and (
        not (root / STATE).exists() or Lock.read(root / STATE) == current
    ):
        return current
    version = current.version if current else pin
    if not version:
        raise ValueError('必须指定适配器版本')
    data = archive.read_bytes() if archive else download(version)
    digest = sha256(data).hexdigest()
    if current and digest != current.sha256:
        raise ValueError('适配器源码包 SHA256 与版本锁不符')
    files = inspect_package(data, version)
    new = Lock(version, digest, {name: sha256(body).hexdigest() for name, body in files.items()})
    if current and current != new:
        raise ValueError('源码包文件清单与版本锁不符')
    previous = Lock.read(root / STATE).files if (root / STATE).exists() else {}
    changes = []
    for name in sorted(previous.keys() | files.keys()):
        path = target(root, name)
        existing = sha256(path.read_bytes()).hexdigest() if path.exists() else None
        if existing == new.files.get(name):
            continue
        if existing and existing != previous.get(name):
            raise ValueError(f'检测到本地修改，已停止同步，请先保存并移开该文件：{name}')
        changes.append(name)
    for name in changes:
        path = target(root, name)
        if name in files:
            write_file(path, files[name])
        else:
            path.unlink()
    if pin:
        new.save(root / LOCK)
    new.save(root / STATE)
    return new


def bundle(root: Path, output: Path, lock: Lock) -> None:
    """仅向主体的 git archive 追加锁内文件，完全排除本地配置和数据。"""
    if not output.is_file():
        raise FileNotFoundError(output)
    with ZipFile(output, 'a', compression=ZIP_DEFLATED) as archive:
        if json.loads(archive.read('yueli/' + LOCK)) != asdict(lock):
            raise ValueError('主体归档与工作区的适配器版本锁不一致')
        for name, expected in lock.files.items():
            body = target(root, name).read_bytes()
            if sha256(body).hexdigest() != expected or 'yueli/' + name in archive.namelist():
                raise ValueError(f'适配器文件被修改或被重复提交：{name}')
            archive.writestr('yueli/' + name, body)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--pin', help='维护者显式升级适配器并更新版本锁，如 0.2.1')
    mode.add_argument('--bundle', type=Path, help='向主体源码压缩包追加锁定的文件')
    mode.add_argument('--check', action='store_true', help='仅离线校验工作区')
    parser.add_argument('--archive', type=Path, help='指定本地发布包供离线同步')
    args = parser.parse_args()
    if args.check:
        lock = Lock.read(ROOT / LOCK)
        if not check_files(ROOT, lock):
            raise SystemExit('适配器缺失或已修改，请运行 uv run python scripts/adapter.py')
    else:
        lock = sync(pin=args.pin, archive=args.archive)
    if args.bundle:
        bundle(ROOT, args.bundle, lock)
    print(f'YueLi-Adapter v{lock.version}，已验证 {len(lock.files)} 个文件，SHA256 {lock.sha256}')


if __name__ == '__main__':
    main()
