"""Personal provenance, admission isolation and legacy rejection contracts."""
import json
from pathlib import Path
import subprocess

import pytest

from backtest.discovery import code_provenance as code
from backtest.discovery.validation import DiscoveryValidationError


def test_code_checkout_dirty_untracked_and_unknown(tmp_path):
    repo=tmp_path/'repo'; package=repo/'backtest'; package.mkdir(parents=True)
    (package/'module.py').write_text('value=1\n')
    def git(*args):
        return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True)
    git('init'); git('add','backtest')
    git('-c','user.name=Test','-c','user.email=test@example.invalid','commit','-m','initial')
    clean=code.acquire_code_version(package)
    assert clean=='GIT_CLEAN:'+git('rev-parse','HEAD').stdout.decode().strip()
    (package/'module.py').write_text('value=2\n')
    dirty=code.acquire_code_version(package)
    assert dirty.startswith(clean.replace('GIT_CLEAN','GIT_DIRTY')+':')
    (package/'helper.py').write_text('value=3\n')
    assert code.acquire_code_version(package)!=dirty
    assert code.acquire_code_version(tmp_path/'absent')=='UNKNOWN'


def test_code_scope_is_per_operation_not_process_cache(monkeypatch):
    versions=iter(['GIT_CLEAN:'+'1'*40,'GIT_CLEAN:'+'2'*40])
    calls=[]
    def acquire():
        value=next(versions); calls.append(value); return value
    monkeypatch.setattr(code,'acquire_code_version',acquire)
    @code.research_operation
    def inner(): return code.runtime_code()
    @code.research_operation
    def outer(): return code.runtime_code(),inner(),code.runtime_code()
    first=outer(); second=outer()
    assert len(set(first))==len(set(second))==1
    assert first[0]!=second[0] and len(calls)==2


def test_package_identity_does_not_borrow_an_enclosing_git_head(tmp_path,monkeypatch):
    package=tmp_path/'site-packages'/'backtest'; package.mkdir(parents=True)
    class Distribution:
        version='2.0.0'
        def locate_file(self,name): return package
    monkeypatch.setattr(code.metadata,'distribution',lambda _:Distribution())
    assert code.acquire_code_version(package)=='PACKAGED_VERSION:microstructure-backtest:2.0.0'
    monkeypatch.setattr(code,'runtime_code',lambda:'UNKNOWN')
    with pytest.raises(DiscoveryValidationError,match='requires Git'): code.git_code_identity()


def test_legacy_factor_record_is_not_reinterpreted(tmp_path):
    from backtest.factors.example import reference_binding
    from backtest.factors.contracts import FactorBinding
    from backtest.replay.example import instrument
    record=reference_binding('price',instrument('BINANCE')).to_record()
    record['schema_version']=1
    record['runtime_sha256']='0'*64; record.pop('runtime_code')
    with pytest.raises(DiscoveryValidationError): FactorBinding.from_record(record)


def test_no_normal_research_call_to_legacy_tree_hash():
    import ast
    import backtest
    root=Path(backtest.__file__).parent
    for directory in ('alpha','factors'):
        for path in (root/directory).rglob('*.py'):
            tree=ast.parse(path.read_text(encoding='utf-8'))
            assert not any(isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='runtime_sha256' for n in ast.walk(tree)),path


def test_verified_loading_reads_each_member_once_and_keeps_binary(tmp_path, monkeypatch):
    from backtest.alpha.evidence import storage
    payloads = {'record.json': b'{"value": 3}', 'model.bin': b'\x00\xff\x01'}
    for name, data in payloads.items(): (tmp_path/name).write_bytes(data)
    storage.write_json(tmp_path/'manifest.json', {})
    files = storage.hashes(tmp_path, payloads)
    reads = []
    original = Path.read_bytes
    def read(path):
        reads.append(path.name)
        return original(path)
    monkeypatch.setattr(Path, 'read_bytes', read)
    verified = storage.load_verified_files(tmp_path, files, complete=True)
    assert verified == payloads and sorted(reads) == sorted(payloads)
    assert json.loads(verified['record.json']) == storage.json_record(tmp_path, 'record.json', files['record.json'])
    assert storage.verify_files(tmp_path, files, complete=True) is None


@pytest.mark.parametrize('loader', ['verify_files', 'load_verified_files'])
@pytest.mark.parametrize('mutation', ['corrupt', 'digest', 'unverified', 'missing', 'extra'])
def test_verified_loading_integrity_and_inventory(tmp_path, loader, mutation):
    from backtest.alpha.evidence import storage
    storage.write_json(tmp_path/'record.json', {'value': 3})
    storage.write_json(tmp_path/'manifest.json', {})
    files = storage.hashes(tmp_path, ['record.json'])
    if mutation == 'corrupt': (tmp_path/'record.json').write_bytes(b'{"value":4}')
    elif mutation == 'digest': files['record.json'] = '0'*64
    elif mutation == 'unverified': files['record.json'] = None
    elif mutation == 'missing': (tmp_path/'record.json').unlink()
    else: (tmp_path/'extra.bin').write_bytes(b'extra')
    with pytest.raises(DiscoveryValidationError): getattr(storage, loader)(tmp_path, files, complete=True)


@pytest.mark.parametrize('reference', ['../outside', '/absolute', 'C:'+'/absolute', 'a\\b', 'a/../b', './b'])
def test_verified_loading_unsafe_paths(tmp_path, reference):
    from backtest.alpha.evidence.storage import load_verified_files
    with pytest.raises(DiscoveryValidationError): load_verified_files(tmp_path, {reference: '0'*64})


@pytest.mark.parametrize('directory', [False, True])
def test_verified_loading_rejects_symlink_inventory(tmp_path, directory):
    from backtest.alpha.evidence import storage
    target = tmp_path/'target'
    if directory:
        target.mkdir(); (target/'record.json').write_bytes(b'{}')
    else: target.write_bytes(b'{}')
    try: (tmp_path/'link').symlink_to(target, target_is_directory=directory)
    except OSError as exc: pytest.skip('symlink creation unavailable: '+str(exc))
    files = storage.hashes(tmp_path, ['target/record.json' if directory else 'target'])
    storage.write_json(tmp_path/'manifest.json', {})
    with pytest.raises(DiscoveryValidationError, match='symlink/junction'):
        storage.load_verified_files(tmp_path, files, complete=True)


@pytest.mark.parametrize('limit', ['MAX_FILE', 'MAX_TOTAL'])
def test_verified_loading_size_limits(tmp_path, monkeypatch, limit):
    from backtest.alpha.evidence import storage
    for name in ('a', 'b'): (tmp_path/name).write_bytes(b'123')
    files = storage.hashes(tmp_path, ['a', 'b'])
    monkeypatch.setattr(storage, limit, 2 if limit == 'MAX_FILE' else 5)
    for loader in (storage.verify_files, storage.load_verified_files):
        with pytest.raises(DiscoveryValidationError, match='size limit'): loader(tmp_path, files)


def test_verified_bytes_are_local_and_later_operation_revalidates(tmp_path, monkeypatch):
    from backtest.alpha.evidence import storage
    (tmp_path/'record.json').write_bytes(b'{"value":3}')
    other = tmp_path/'unrelated.json'; other.write_bytes(b'{}')
    files = storage.hashes(tmp_path, ['record.json'])
    original = Path.read_bytes
    def read_then_mutate(path):
        data = original(path)
        if path == tmp_path/'record.json':
            path.write_bytes(b'{"value":4}')
        return data
    @code.research_operation
    def load(): return storage.load_verified_files(tmp_path, files)
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'read_bytes', read_then_mutate)
        assert other.read_bytes() == b'{}'
        first = load()
    assert other.read_bytes() == b'{}'
    assert json.loads(first['record.json']) == {'value': 3}
    with pytest.raises(DiscoveryValidationError, match='SHA256 mismatch'): load()
    assert json.loads(first['record.json']) == {'value': 3}
