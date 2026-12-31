"""验证主体的适配器安装、版本锁、离线发版和配置保护。"""

from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import json

import pytest

from scripts import adapter


def package(version: str, *, extra: str = '') -> bytes:
    """构造最小源码包，测试不需要访问 GitHub 或真实配置。"""
    buffer = BytesIO()
    with ZipFile(buffer, 'w') as archive:
        archive.writestr(adapter.PREFIX + 'src/platforms/onebot11/__main__.py', version)
        archive.writestr(adapter.PREFIX + 'pytests/platform/test_example.py', '')
        for plugin in adapter.PLUGINS:
            base = adapter.PREFIX + f'adapters/{plugin}/'
            archive.writestr(base + '_manifest.json', json.dumps({'protocol': 'onebot11', 'version': version}))
            archive.writestr(base + 'plugin.py', version)
            archive.writestr(adapter.PREFIX + f'config.example/adapters/{plugin}.toml', '')
        if extra:
            archive.writestr(adapter.PREFIX + extra, '额外内容')
    return buffer.getvalue()


def test_upgrade_only_changes_managed_files(tmp_path: Path) -> None:
    source = tmp_path / 'adapter.zip'
    retired = 'src/platforms/onebot11/old.py'
    source.write_bytes(package('1.0.0', extra=retired))
    adapter.sync(tmp_path, archive=source, pin='1.0.0')
    config = tmp_path / 'adapters' / adapter.PLUGINS[0] / 'config.toml'
    config.write_text('enabled = false', encoding='utf-8')
    source.write_bytes(package('1.1.0'))
    lock = adapter.sync(tmp_path, archive=source, pin='1.1.0')
    assert not (tmp_path / retired).exists()
    assert config.read_text(encoding='utf-8') == 'enabled = false'
    assert adapter.check_files(tmp_path, lock)
    assert (tmp_path / 'pytests/onebot11/test_example.py').is_file()


def test_invalid_download_or_changed_file_stops_before_install(tmp_path: Path) -> None:
    source = tmp_path / 'adapter.zip'
    source.write_bytes(package('1.0.0'))
    lock = adapter.sync(tmp_path, archive=source, pin='1.0.0')
    source.write_bytes(package('1.1.0'))
    with pytest.raises(ValueError, match='SHA256'):
        adapter.sync(tmp_path, archive=source)
    assert adapter.check_files(tmp_path, lock)
    changed = tmp_path / 'src/platforms/onebot11/__main__.py'
    changed.write_text('local', encoding='utf-8')
    with pytest.raises(ValueError, match='本地修改'):
        adapter.sync(tmp_path, archive=source, pin='1.1.0')
    assert changed.read_text(encoding='utf-8') == 'local'
    assert adapter.Lock.read(tmp_path / adapter.LOCK) == lock
    assert (tmp_path / 'adapters' / adapter.PLUGINS[0] / 'plugin.py').read_bytes() == b'1.0.0'


@pytest.mark.parametrize('name', [
    '../unsafe.py', 'src/platforms/onebot11/../../main.py', 'adapters/yueli-napcat-adapter/config.toml',
    'config/providers.toml', 'pytests/platform/../../secrets',
])
def test_reject_unmanaged_paths(name: str) -> None:
    with pytest.raises(ValueError, match='路径'):
        adapter.inspect_package(package('1.0.0', extra=name), '1.0.0')


def test_reject_wrong_plugin_version() -> None:
    with pytest.raises(ValueError, match='版本'):
        adapter.inspect_package(package('1.0.0'), '1.1.0')


def test_offline_release_contains_only_locked_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / 'adapter.zip'
    source.write_bytes(package('1.0.0'))
    lock = adapter.sync(tmp_path, archive=source, pin='1.0.0')
    config = tmp_path / 'adapters' / adapter.PLUGINS[0] / 'config.toml'
    config.write_text('enabled = false', encoding='utf-8')
    output = tmp_path / 'host.zip'
    with ZipFile(output, 'w') as archive:
        archive.write(tmp_path / adapter.LOCK, 'yueli/' + adapter.LOCK)
    adapter.bundle(tmp_path, output, lock)
    with ZipFile(output) as archive:
        assert set(archive.namelist()) == {'yueli/' + name for name in [adapter.LOCK, *lock.files]}
        archive.extractall(tmp_path / 'offline')
    monkeypatch.setattr(adapter, 'download', lambda version: pytest.fail('离线包不应访问网络'))
    assert adapter.sync(tmp_path / 'offline/yueli') == lock
    with pytest.raises(ValueError, match='重复提交'):
        adapter.bundle(tmp_path, output, lock)


def test_real_distribution_is_ready() -> None:
    lock = adapter.Lock.read(adapter.ROOT / adapter.LOCK)
    assert adapter.check_files(adapter.ROOT, lock)
    for plugin in adapter.PLUGINS:
        path = adapter.ROOT / 'adapters' / plugin / '_manifest.json'
        assert json.loads(path.read_text(encoding='utf-8'))['version'] == lock.version
